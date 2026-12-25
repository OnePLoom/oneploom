from contextlib import chdir, redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from oneploom import cli
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.updates import execution
from .fixtures import DOCS, EVIDENCE, UpdateFixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


class DetachInputTests(unittest.TestCase):
    def test_reject_conflicting_options_and_unpaired_approval(self):
        for args in (["--project", "  "], ["--project", "a", "--project", "b"],
                     ["--apply"], ["--input", "-"], ["--retry", "--restore"],
                     ["--check", "--apply", "--input", "-"], ["--apply", "--input", "-", "--input", "-"]):
            with self.subTest(options=args), self.assertRaises(Problem):
                parse_args(["detach", *args])


@unittest.skipUnless(os.name == "nt", "Windows 프로젝트 명령")
class DetachCommandTests(UpdateFixture, unittest.TestCase):
    estimated_test_ms = 9_000

    def setUp(self):
        super().setUp()
        self.install()
        self.host = self.enterContext(patch.object(execution, "verify_host"))

    def invoke(self, *args, answer=""):
        output = Terminal()
        with chdir(self.root), patch("sys.stdin", Terminal(answer)), redirect_stdout(output):
            code = cli.main(["detach", *args])
        return code, output.getvalue()

    def test_pending_wiki_connection_keeps_detach_as_the_next_action(self):
        self.prepare()
        before = self.files()
        code, text = self.invoke("--check", "--json")
        result = json.loads(text)
        self.assertEqual((code, result["reason"]), (3, "connection_plan_pending"))
        self.assertIn("해제", result["message"])
        self.assertNotIn("갱신", result["message"])
        self.assertEqual(self.files(), before)
        self.host.assert_not_called()

    def test_enter_cancels_and_yes_only_affects_this_project(self):
        before = self.files()
        code, text = self.invoke(answer="\n")
        self.assertEqual(code, 4)
        self.assertIn("[y/n, Enter=취소]", text)
        self.assertIn(DOCS, text)
        self.assertIn("WIKI", text)
        self.assertEqual(self.files(), before)
        self.host.assert_not_called()
        self.host.side_effect = Problem("host", "호스트 확인 필요", 3)
        self.assertEqual(self.invoke(answer="y\n")[0], 3)
        self.assertEqual(self.files(), before)
        self.host.side_effect = None
        self.assertEqual(self.invoke(answer="YES\n")[0], 0)
        self.assertEqual(self.invoke("--json", "--check")[0], 0)
        with chdir(self.root), redirect_stdout(Terminal()) as output:
            self.assertEqual(cli.main(["start"]), 3)
        self.assertIn("oneploom init", output.getvalue())
        self.assertFalse((self.root / DOCS).exists())

    def test_json_is_preview_only_without_matching_approval_and_session_confirmation(self):
        before = self.files()
        code, text = self.invoke("--json", "--check")
        self.assertEqual(code, 0)
        result = json.loads(text)
        self.assertEqual(self.invoke("--json")[0], 3)
        self.assertEqual(self.invoke("--project", ".agents", "--json")[0], 3)
        consent = {"plan_ref": result["plan_refs"]["apply"], "decision": "approved",
                   "sessions_closed": True, "evidence": EVIDENCE}
        for invalid in ({"sessions_closed": False}, {"plan_ref": "another-plan"}, {"evidence": {}}):
            code, _ = self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(consent | invalid))
            self.assertEqual(code, 2)
        self.assertEqual(before, self.files())
        self.host.assert_not_called()
        code, text = self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(consent))
        self.assertEqual((code, json.loads(text)["status"]), (0, "applied"))
