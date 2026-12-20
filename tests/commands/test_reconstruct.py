"""터미널은 대화 시작만 맡는다. 실제 의미 판단은 설치한 스킬로 별도 검증한다."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from oneploom import cli
from oneploom.codex.discovery import CodexInstallation, InstallationKind
from tests.projects.fixtures import ConnectionFixture
from tests.test_cli import Terminal


class ReconstructionParsingTests(unittest.TestCase):
    def test_old_operations_do_not_start_a_chat_or_echo_the_input(self):
        for obsolete in (["--input", "PRIVATE_VALUE"], ["--review", "1", "--source", "1"],
                         ["--draft", "1", "--apply"], ["--scope", "PRIVATE_VALUE"], ["--json"]):
            with self.subTest(options=obsolete), patch("oneploom.cli.resolve_project") as resolve, \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
                self.assertEqual(cli.main(["reconstruct", *obsolete]), 2)
                resolve.assert_not_called()
                self.assertNotIn("PRIVATE_VALUE", out.getvalue())


@unittest.skipUnless(os.name == "nt", "Windows에서 등록된 프로젝트의 Codex 대화 인계")
class ReconstructionCommandTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n")
        (self.root / "PRIVATE_FILE").write_text("PRIVATE_VALUE")
        self.connect_wiki(self.wiki, clear_codex=True)
        self.args = ["reconstruct", "--project", str(self.root)]
        installation = CodexInstallation(InstallationKind.NATIVE, Path(sys.executable), (sys.executable,))
        discovery = patch("oneploom.codex.runtime.discover_codex", return_value=installation)
        discovery.start()
        self.addCleanup(discovery.stop)

    def test_preview_and_handoff_never_read_recovery_material_or_change_state(self):
        before = self.files()
        with patch("oneploom.codex.runtime.run_console", return_value=12) as child, \
                patch("oneploom.cli.initialize.ensure_harness") as setup, \
                patch("sys.stdin", Terminal()), contextlib.redirect_stdout(Terminal()) as output:
            self.assertEqual(cli.main([*self.args, "--preview", "--json"]), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "ready")
            child.assert_not_called()
            self.assertEqual(cli.main([*self.args, "--", "--model=selected"]), 12)
            setup.assert_not_called()
            child.assert_called_once()
            command, root = child.call_args.args
            self.assertEqual(root, self.root)
            self.assertIn("--model=selected", command)
            self.assertIn(str(self.wiki), command)
            self.assertTrue(command[-1].startswith("$oneploom-reconstruct "))
            self.assertNotIn(str(self.root), command[-1])
            self.assertNotIn(str(self.wiki), command[-1])
            self.assertNotIn("PRIVATE", " ".join(command) + output.getvalue())
        self.assertEqual(self.files(), before)

    def test_unconnected_wiki_keeps_actionable_error(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main([*self.args, "--preview", "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(output.getvalue())["reason"], "wiki_not_connected")
