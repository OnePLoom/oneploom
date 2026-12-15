from dataclasses import replace
import io
import json
import os
import unittest
from unittest.mock import patch

from oneploom.commands import management, update
from oneploom.errors import Problem
from oneploom.updates import execution
from .fixtures import DOCS, EVIDENCE, UpdateFixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


@unittest.skipUnless(os.name == "nt", "Windows 관리 명령")
class ManagementTests(UpdateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.install()
        self.release = replace(self.release, root=self.base / "manager")
        self.enterContext(self.distribution({DOCS: self.original[DOCS] + b"\nUpdate\n"}))
        self.enterContext(patch.object(update, "load_release", return_value=self.release))
        self.host = self.enterContext(patch.object(execution, "verify_host"))

    def invoke(self, *options, answer=""):
        args = management.parse_args(["update", "--project", str(self.root), *options])
        output = Terminal()
        result, code = update.run(args, self.release, Terminal(answer), output)
        return code, result, output.getvalue()

    def test_enter_cancels_without_running_codex_then_explicit_yes_applies(self):
        original = self.files()
        code, _, prompt = self.invoke(answer="\n")
        self.assertEqual(code, 4)
        self.assertIn("Enter=취소", prompt)
        self.assertIn("+Update", prompt)
        self.assertEqual(original, self.files())
        self.host.assert_not_called()
        code, result, _ = self.invoke(answer="Y\n")
        self.assertEqual((code, result["status"]), (0, "applied"))
        self.assertEqual(self.invoke("--check")[1]["status"], "current")

    def test_json_requires_exact_choice_and_closed_sessions_before_apply(self):
        original = self.files()
        _, plan, _ = self.invoke("--json", "--check")
        value = {"plan_ref": plan["plan_refs"]["apply"], "decision": "approved", "sessions_closed": True,
                 "evidence": EVIDENCE}
        for invalid in ({"sessions_closed": False}, {"plan_ref": "other"}, {"evidence": EVIDENCE | {"response": "n"}}):
            with self.assertRaises(Problem):
                self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(value | invalid))
        self.assertEqual(original, self.files())
        self.host.assert_not_called()
        self.assertEqual(self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(value))[0], 0)

    def test_untrusted_or_wrong_host_source_prevents_start(self):
        self.host.side_effect = Problem("update_hook_review", "검토 필요", 3)
        before = self.files()
        with self.assertRaises(Problem):
            self.invoke(answer="y\n")
        self.assertEqual(self.files(), before)
