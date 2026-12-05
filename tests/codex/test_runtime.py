import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.codex.discovery import CodexInstallation, InstallationKind
from oneploom.codex.runtime import prepare_launch, run_launch
from oneploom.errors import Problem
from oneploom.projects.connection import Connection


@unittest.skipUnless(os.name == "nt", "Windows 대화 실행 인계")
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-runtime-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"; self.root.mkdir()
        self.wiki = self.base / "wiki"; self.wiki.mkdir()
        self.mapping = self.wiki / "map.json"; self.mapping.write_text("{}")
        self.connection = Connection(self.wiki, self.mapping, None, None)
        self.installation = CodexInstallation(InstallationKind.NATIVE, Path(sys.executable), (sys.executable,))
        self.discovery = patch("oneploom.codex.runtime.discover_codex", return_value=self.installation)
        self.discover = self.discovery.start(); self.addCleanup(self.discovery.stop)

    def prepare(self, **kwargs):
        return prepare_launch(self.root, self.connection, operation=kwargs.pop("operation", "start"),
                              cwd=self.base, **kwargs)

    def test_new_start_never_queries_or_resumes_a_session(self):
        with patch("oneploom.codex.runtime.resolve_session") as resolve:
            launch = self.prepare(arguments=["--model", "selected"])
        resolve.assert_not_called()
        self.assertNotIn("resume", launch.command)
        self.assertIn("selected", launch.command)
        self.assertEqual(launch.permission_status, "inherited_unverified")
        self.assertIsNone(launch.session)

    def test_resume_picker_has_no_forced_last_or_session_query(self):
        with patch("oneploom.codex.runtime.resolve_session") as resolve:
            launch = self.prepare(operation="resume")
        resolve.assert_not_called()
        self.assertEqual(launch.command[1], "resume")
        self.assertNotIn("--last", launch.command)
        self.assertNotIn("--all", launch.command)

    def test_explicit_resume_resolves_name_to_verified_id(self):
        with patch("oneploom.codex.runtime.resolve_session", return_value="confirmed-id") as resolve:
            launch = self.prepare(operation="resume", session="chosen")
        self.assertEqual(launch.command[1:3], ("resume", "confirmed-id"))
        self.assertEqual(resolve.call_args.args[2], "chosen")

    def test_failed_metadata_never_starts_or_selects_new_conversation(self):
        with patch("oneploom.codex.runtime.resolve_session", side_effect=Problem("refuse", "stop")), patch("subprocess.Popen") as start:
            with self.assertRaises(Problem):
                self.prepare(operation="resume", session="other")
        start.assert_not_called()

    def test_unverified_saved_permissions_are_not_automatically_reused(self):
        self.connection.launch = {"args": ["--sandbox", "workspace-write"], "context": "a" * 64}
        with self.assertRaises(Problem) as error:
            self.prepare()
        self.assertEqual(error.exception.reason, "saved_permissions_unverified")
        launch = self.prepare(arguments=["--sandbox", "read-only"])
        self.assertEqual(launch.permission_status, "explicit_unverified")
        self.assertNotIn("workspace-write", launch.command)
        self.assertEqual(self.connection.launch["args"], ["--sandbox", "workspace-write"])

    def test_invalid_start_with_session_never_queries(self):
        with self.assertRaises(Problem) as error:
            self.prepare(session="unwanted")
        self.assertEqual(error.exception.reason, "invalid_runtime_request")

    def test_replaced_wiki_and_changed_connection_prevent_execution(self):
        launch = self.prepare()
        self.wiki.rename(self.base / "old-wiki"); self.wiki.mkdir()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch("subprocess.Popen") as start:
            with self.assertRaises(Problem) as error:
                run_launch(launch)
        self.assertEqual(error.exception.reason, "connection_changed")
        start.assert_not_called()

    def test_installation_change_prevents_execution(self):
        launch = self.prepare()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch("oneploom.codex.runtime._installation_files", return_value=()), patch("subprocess.Popen") as start:
            with self.assertRaises(Problem) as error:
                run_launch(launch)
        self.assertEqual(error.exception.reason, "codex_changed")
        start.assert_not_called()

    def test_actual_child_receives_arguments_environment_cwd_and_exit_code(self):
        from dataclasses import replace
        output = self.base / "observed.json"
        script = self.base / "child.py"
        script.write_text("import json,os,sys\nfrom pathlib import Path\n"
                          "Path(sys.argv[1]).write_text(json.dumps({'args':sys.argv[2:], 'cwd':os.getcwd(), 'env':os.environ['ONEPLOOM_TEST_VALUE']}))\n"
                          "sys.exit(17)\n", encoding="utf-8")
        literal = ['한글 공백', '%PATH% & !x!', 'a"b', 'end\\']
        launch = replace(self.prepare(), command=(sys.executable, "-B", str(script), str(output), *literal))
        previous = signal.getsignal(signal.SIGINT)
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch.dict(os.environ, {"ONEPLOOM_TEST_VALUE": "retained"}):
            self.assertEqual(run_launch(launch), 17)
        observed = json.loads(output.read_text())
        self.assertEqual(observed, {"args": literal, "cwd": str(self.root), "env": "retained"})
        self.assertEqual(signal.getsignal(signal.SIGINT), previous)

    def test_interactive_child_does_not_get_timeout_pipes_or_retries(self):
        launch = self.prepare()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch("subprocess.Popen") as start:
            start.return_value.wait.return_value = 0
            self.assertEqual(run_launch(launch), 0)
        start.assert_called_once_with(launch.command, cwd=self.root)
        start.return_value.wait.assert_called_once_with()

    def test_start_failure_is_sanitized(self):
        launch = self.prepare()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch("subprocess.Popen", side_effect=OSError("secret")):
            with self.assertRaises(Problem) as error:
                run_launch(launch)
        self.assertEqual(error.exception.reason, "codex_start_failed")
        self.assertNotIn("secret", str(error.exception))
