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
from oneploom.platforms.windows.process import run_console


@unittest.skipUnless(os.name == "nt", "Windows 대화 실행 인계")
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-runtime-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"; self.root.mkdir()
        self.wiki = self.base / "wiki"; self.wiki.mkdir()
        self.mapping = self.wiki / "map.json"; self.mapping.write_text("{}")
        self.connection = Connection(self.wiki, None)
        self.installation = CodexInstallation(InstallationKind.NATIVE, Path(sys.executable), (sys.executable,))
        self.discovery = patch("oneploom.codex.runtime.discover_codex", return_value=self.installation)
        self.discover = self.discovery.start(); self.addCleanup(self.discovery.stop)

    def prepare(self, **kwargs):
        return prepare_launch(self.root, self.connection, operation=kwargs.pop("operation", "start"),
                              cwd=self.base, **kwargs)

    def test_new_start_never_queries_or_resumes_a_session(self):
        with patch("oneploom.codex.runtime.resolve_session") as resolve:
            launch = self.prepare(arguments=["--model=selected"])
        resolve.assert_not_called()
        self.assertNotIn("resume", launch.command)
        self.assertIn("--model=selected", launch.command)
        self.assertIsNone(launch.session)

    def test_internal_state_is_forwarded_once_without_changing_user_policy(self):
        paths = [self.root / ".oneploom" / name for name in ("state", "followup")]
        for path in paths:
            path.mkdir(parents=True)
        launch = self.prepare(arguments=["--sandbox=read-only", "--add-dir=" + str(paths[0])])
        self.assertIn("--sandbox=read-only", launch.command)
        self.assertNotIn("--sandbox=workspace-write", launch.command)
        for path in paths:
            self.assertEqual(launch.command.count(str(path)), 1)
        self.assertEqual([path for path, _ in launch.state_directories], paths)

    def test_internal_folder_replacement_stops_before_launch(self):
        path = self.root / ".oneploom/followup"
        path.mkdir(parents=True)
        launch = self.prepare()
        path.rename(path.with_name("preserved"))
        path.mkdir()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), \
                patch("oneploom.codex.runtime.run_console") as run, self.assertRaises(Problem) as caught:
            run_launch(launch)
        self.assertEqual(caught.exception.reason, "connection_changed")
        run.assert_not_called()

    def test_resume_picker_has_no_forced_last_or_session_query(self):
        with patch("oneploom.codex.runtime.resolve_session") as resolve:
            launch = self.prepare(operation="resume")
        resolve.assert_not_called()
        self.assertEqual(launch.command[1], "resume")
        self.assertNotIn("--last", launch.command)
        self.assertNotIn("--all", launch.command)
        self.assertNotIn("--add-dir", launch.command)

    def test_resume_leaves_saved_roots_to_codex_and_keeps_explicit_options(self):
        state = self.root / ".oneploom/state"
        state.mkdir(parents=True)
        with patch("oneploom.codex.runtime.resolve_session", return_value="confirmed-id"):
            launch = self.prepare(operation="resume", session="chosen", arguments=["--sandbox=read-only"])
            explicit = self.prepare(operation="resume", session="chosen",
                                    arguments=["--add-dir=" + str(self.wiki), "--add-dir=wiki"])
        self.assertEqual(launch.command[1:], ("resume", "confirmed-id", "--sandbox=read-only", "--cd", str(self.root)))
        self.assertEqual([path for path, _ in launch.state_directories], [state])
        self.assertEqual(explicit.command[1:], ("resume", "confirmed-id", "--cd", str(self.root),
                                                "--add-dir", str(self.wiki)))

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

    def test_each_launch_uses_only_its_explicit_options_without_saving_policy(self):
        first = self.prepare(arguments=["--sandbox=workspace-write", "--model=chosen"])
        later = self.prepare(arguments=["--sandbox=read-only"])
        default = self.prepare()
        self.assertIn("--sandbox=workspace-write", first.command)
        self.assertEqual(later.command[1], "--sandbox=read-only")
        self.assertNotIn("--sandbox=workspace-write", later.command)
        self.assertNotIn("--model=chosen", later.command)
        self.assertEqual(default.command, (sys.executable, "--cd", str(self.root),
                                           "--add-dir", str(self.wiki)))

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

    def test_host_reads_changed_settings_at_execution_without_product_reapproval(self):
        from dataclasses import replace
        home = self.base / "host-settings"; home.mkdir()
        config = home / "config.toml"
        config.write_text('sandbox_mode="workspace-write"\n', encoding="utf8")
        output = self.base / "settings-observed.json"
        script = self.base / "host.py"
        script.write_text("import json,os,sys,tomllib\nfrom pathlib import Path\n"
                          "config=Path(os.environ['CODEX_HOME'])/'config.toml'\n"
                          "Path(sys.argv[1]).write_text(json.dumps(tomllib.loads(config.read_text(encoding='utf8'))))\n",
                          encoding="utf8")
        # 제품 실행 인계를 검사하는 실제 자식이다. 실제 Codex 권한 적용 증거는 별도다.
        launch = replace(self.prepare(), command=(sys.executable, "-B", str(script), str(output)))
        config.write_text('sandbox_mode="read-only"\nmodel="user-changed"\n', encoding="utf8")
        expected = config.read_bytes()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            self.assertEqual(run_launch(launch), 0)
        self.assertEqual(json.loads(output.read_text()), {"sandbox_mode": "read-only", "model": "user-changed"})
        self.assertEqual(config.read_bytes(), expected)

    def test_interactive_child_does_not_get_timeout_pipes_or_retries(self):
        launch = self.prepare()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch("subprocess.Popen") as start:
            start.return_value.wait.return_value = 0
            self.assertEqual(run_launch(launch), 0)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(start.call_args.args, (launch.command,))
        self.assertEqual(start.call_args.kwargs["cwd"], self.root)
        for name in ("env", "stdin", "stdout", "stderr"):
            self.assertIsNone(start.call_args.kwargs.get(name))
        start.return_value.wait.assert_called_once_with()

    def test_analysis_child_receives_large_utf8_input_and_keeps_exit_status(self):
        target = self.root / "received.txt"
        body = "한글 입력 보존\n" * 5000
        command = (sys.executable, "-B", "-X", "utf8", "-c",
                   "import sys; from pathlib import Path; Path(sys.argv[1]).write_text(sys.stdin.read(),encoding='utf-8'); sys.exit(17)", str(target))
        self.assertEqual(run_console(command, self.root, input_text=body, stdout=subprocess.DEVNULL), 17)
        self.assertEqual(target.read_text(encoding="utf-8"), body)

    def test_start_failure_is_sanitized(self):
        launch = self.prepare()
        with patch("oneploom.codex.runtime.load_connection", return_value=self.connection), patch("subprocess.Popen", side_effect=OSError("secret")):
            with self.assertRaises(Problem) as error:
                run_launch(launch)
        self.assertEqual(error.exception.reason, "codex_start_failed")
        self.assertNotIn("secret", str(error.exception))
