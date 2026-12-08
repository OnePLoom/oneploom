import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from oneploom.errors import Problem
from oneploom.launcher.cli import main, project_arguments, run_project
from oneploom.projects.entry import verify_project_entry
from oneploom.projects.loading import load_connection
from tests.projects.fixtures import ConnectRequestFixture
from tools.build_project import build_project


SOURCE = Path(__file__).resolve().parents[2]


class LauncherInputTests(unittest.TestCase):
    def test_only_project_selection_is_replaced(self):
        for selection in (["--project", "relative path"], ["--project=relative path"], ["--select"]):
            own = ["resume", "session", *selection, "--codex=C:/Programs/codex.exe", "--preview"]
            tail = ["--model=sample", "--image=relative path.png", "", 'a"b', "%VALUE%", "&", "--project=codex-option"]
            expected = ["resume", "session", "--codex=C:/Programs/codex.exe", "--preview", "--project", "C:/B", "--", *tail]
            self.assertEqual(project_arguments([*own, "--", *tail], "C:/B"), expected)
        self.assertEqual(project_arguments([], "C:/B"), ["start", "--project", "C:/B"])

    def test_connect_input_path_and_mode_are_not_consumed(self):
        self.assertEqual(project_arguments(["connect", "--input", "./input.json", "--apply", "--json"], "C:/B"),
                         ["connect", "--input", "./input.json", "--apply", "--json", "--project", "C:/B"])

    def test_help_and_version_do_not_resolve_or_start_a_project(self):
        for argv in (["--help"], ["--version"], ["connect", "--help"]):
            with patch("oneploom.launcher.cli.resolve_project") as resolve, patch("oneploom.launcher.cli.run_project") as run, contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    main(argv)
                self.assertEqual(caught.exception.code, 0)
                resolve.assert_not_called()
                run.assert_not_called()

    def test_invalid_input_does_not_echo_values(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.assertEqual(main(["start", "--unknown=PRIVATE_VALUE"]), 2)
        self.assertNotIn("PRIVATE_VALUE", output.getvalue())


@unittest.skipUnless(os.name == "nt", "실제 Windows 프로젝트 실행")
class ProjectEntryTests(ConnectRequestFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package_temp = tempfile.TemporaryDirectory(prefix="oneploom-package-")
        cls.addClassCleanup(cls.package_temp.cleanup)
        cls.archive = build_project(SOURCE, Path(cls.package_temp.name))

    def setUp(self):
        super().setUp()
        with zipfile.ZipFile(self.archive) as package:
            package.extractall(self.module)
        self.nested = self.root / "하위 경로 # 10%"
        self.nested.mkdir()

    def invoke(self, *args, data=None, cwd=None, direct=False):
        if direct:
            command = [sys.executable, "-I", "-B", "-X", "utf8", str(self.module / "cli.py")]
        else:
            # launcher만 개발 원본에서 찾는다. 자식 프로젝트는 -I로 이 경로를 이어받지 않는다.
            command = [sys.executable, "-I", "-B", "-X", "utf8", "-c",
                       "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('oneploom.launcher.cli',run_name='__main__')", str(SOURCE)]
        return subprocess.run([*command, *args], cwd=cwd or self.nested,
                              input=json.dumps(data or {}, ensure_ascii=False),
                              capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_real_project_connect_prepare_apply_and_replay(self):
        before = self.files()
        result = self.invoke("connect", "--prepare", "--input", "-", "--json", data={"wiki_root": str(self.wiki)})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        plan = json.loads(result.stdout)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        data = {"plan_ref": plan["plan_ref"], "decision": "approved",
                "evidence": {"channel": "agent", "response": "이 경로로 연결"}}
        result = self.invoke("connect", "--apply", "--input", "-", "--json", data=data)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["wiki_root"], str(self.wiki))
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        applied = self.files()
        self.assertEqual(self.invoke("connect", "--apply", "--input", "-", "--json", data=data).returncode, 0)
        self.assertEqual(self.files(), applied)
        for name, digest in before.items():
            if ".oneploom" not in Path(name).parts:
                self.assertEqual(applied[name], digest, name)

    def test_direct_entry_has_same_behavior_and_preserves_relative_input_cwd(self):
        request = self.nested / "request.json"
        self.write_json(request, {"wiki_root": str(self.wiki)})
        results = [self.invoke("connect", "--preview", "--input", "request.json", "--json", direct=direct)
                   for direct in (False, True)]
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(results[0].stdout), json.loads(results[1].stdout))

    def test_other_project_is_rejected_before_reading_or_changing_its_database(self):
        other = self.base / "다른 프로젝트"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True, capture_output=True)
        shutil.copytree(self.module, other / "oneploom")
        before = self.files()
        result = self.invoke("connect", "--project", str(other), "--preview", "--input", "-", "--json",
                             data={"wiki_root": str(self.wiki)}, direct=True)
        self.assertEqual(result.returncode, 3, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["reason"], "project_mismatch")
        self.assertEqual(self.files(), before)

    def test_custom_module_uses_registered_location(self):
        custom = self.root / "tools/내 설치본"
        custom.parent.mkdir()
        self.module.rename(custom)
        self.module = custom
        self.write_json(self.root / ".oneploom/local.json", {"project_id": "project-a", "project_root": str(self.root),
                                                             "module_path": "tools/내 설치본"})
        result = self.invoke("connect", "--preview", "--input", "-", "--json", data={"wiki_root": str(self.wiki)})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["wiki_root"], str(self.wiki))

    def test_new_custom_clone_connects_from_its_entry_then_uses_normal_command(self):
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        (self.root / ".gitignore").unlink()
        custom = self.root / "tools/내 설치본"
        custom.parent.mkdir()
        self.module.rename(custom)
        self.module = custom
        # 실제 배포 cli.py를 실행하되 이 시험의 최초 보존 폴더만 격리한다.
        script = '''
import runpy,sys
from pathlib import Path
from unittest.mock import patch
entry, data = sys.argv[1:3]
sys.path.insert(0, str(Path(entry).parent / "lib"))
sys.argv = [entry, *sys.argv[3:]]
with patch("oneploom.state.setup.local_app_data", return_value=Path(data)):
    runpy.run_path(entry, run_name="__main__")
'''
        command = [sys.executable, "-I", "-B", "-X", "utf8", "-c", script,
                   str(custom / "cli.py"), str(self.local_data), "connect", "--input", "-", "--json"]
        before = self.files()
        prepared = subprocess.run([*command, "--prepare"], cwd=self.nested, capture_output=True,
                                  input=json.dumps({"wiki_root": str(self.wiki), "initialize_local": True}),
                                  text=True, encoding="utf8", timeout=30)
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        plan = json.loads(prepared.stdout)
        applied = subprocess.run([*command, "--apply"], cwd=self.nested, capture_output=True,
                                 input=json.dumps({"plan_ref": plan["plan_ref"], "decision": "approved", "evidence": self.evidence}),
                                 text=True, encoding="utf8", timeout=30)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        normal = self.invoke("connect", "--input", "-", "--json")
        self.assertEqual(normal.returncode, 0, normal.stdout + normal.stderr)
        self.assertEqual(json.loads(normal.stdout)["wiki_root"], str(self.wiki))
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        visible = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=self.root)
        self.assertNotIn(b".oneploom", visible)
        for name, digest in before.items():
            self.assertEqual(self.files()[name], digest)

    def test_missing_or_changed_entry_never_runs(self):
        original = (self.module / "cli.py").read_bytes()
        for body in (b"raise RuntimeError('PRIVATE_VALUE')", b""):
            (self.module / "cli.py").write_bytes(body)
            before = self.files()
            result = self.invoke("start", "--preview", "--json")
            self.assertEqual(result.returncode, 3)
            self.assertEqual(json.loads(result.stdout)["reason"], "project_entry_changed")
            self.assertNotIn("PRIVATE_VALUE", result.stdout + result.stderr)
            self.assertEqual(self.files(), before)
        (self.module / "cli.py").write_bytes(original)
        (self.module / "install.json").unlink()
        self.assertEqual(self.invoke("start", "--preview", "--json").returncode, 3)

    def test_explicit_runtime_does_not_require_update_baseline(self):
        (self.module / "install.json").unlink()
        before = self.files()
        result = self.invoke("connect", "--preview", "--input", "-", "--json",
                             data={"wiki_root": str(self.wiki)}, direct=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.files(), before)

    def test_project_code_edit_is_kept_and_used_without_changing_installed_command(self):
        runtime = self.module / "lib/oneploom/commands/connect.py"
        text = runtime.read_text(encoding="utf-8")
        text = text.replace('return {"operation": "connect", "stage": stage',
                            'return {"project_edit": "local", "operation": "connect", "stage": stage')
        runtime.write_text(text, encoding="utf-8")
        result = self.invoke("connect", "--preview", "--input", "-", "--json", data={"wiki_root": str(self.wiki)})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["project_edit"], "local")

    def test_missing_library_does_not_fall_back_to_other_installed_package(self):
        (self.module / "lib/oneploom/cli.py").unlink()
        result = self.invoke("connect", "--preview", "--json", direct=True)
        self.assertEqual(result.returncode, 3)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(str(self.root), result.stderr)

    def test_malformed_baseline_does_not_execute_entry_or_reveal_input(self):
        for text in ('{"release":"PRIVATE_VALUE","release":"other","files":{}}',
                     '{"release":1,"files":{}}', '{"release":"1.0.0","files":{"cli.py":null}}'):
            (self.module / "install.json").write_text(text, encoding="utf-8")
            before = self.files()
            result = self.invoke("connect", "--preview", "--json")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("PRIVATE_VALUE", result.stdout + result.stderr)
            self.assertEqual(self.files(), before)

    def test_recheck_rejects_changed_entry_before_process_creation(self):
        entry = verify_project_entry(self.root)
        (self.module / "cli.py").write_bytes(b"# changed")
        with patch("oneploom.platforms.windows.process.subprocess.Popen", wraps=subprocess.Popen) as launch, self.assertRaises(Problem):
            run_project(self.root, entry, ["start"], self.nested)
        self.assertFalse(any(str(entry.script) in call.args[0] for call in launch.call_args_list))

    def test_stdin_arguments_cwd_and_child_exit_are_preserved(self):
        # 합성 자식으로 전송 계약을 확인한다. Codex의 실제 작업 성공과 구분한다.
        body = b"import json,os,sys\nprint(json.dumps({'args':sys.argv[1:], 'cwd':os.getcwd(), 'input':sys.stdin.read()}))\nraise SystemExit(7)\n"
        (self.module / "cli.py").write_bytes(body)
        manifest = json.loads((self.module / "install.json").read_text())
        manifest["files"]["cli.py"] = hashlib.sha256(body).hexdigest()
        self.write_json(self.module / "install.json", manifest)
        tail = ["--model=sample", "--image=relative file.png", "", 'a"b', "%VALUE%", "&"]
        result = self.invoke("resume", "session", "--", *tail, data={"sample": "입력"})
        self.assertEqual(result.returncode, 7)
        value = json.loads(result.stdout)
        self.assertEqual(value["args"], ["resume", "session", "--project", str(self.root), "--", *tail])
        self.assertEqual(Path(value["cwd"]), self.nested)
        self.assertEqual(json.loads(value["input"]), {"sample": "입력"})

    def test_module_import_does_not_load_database_or_codex(self):
        code = "import sys;sys.path.insert(0,sys.argv[1]);import oneploom.launcher.cli;assert not any(n.startswith(('oneploom.state','oneploom.codex')) for n in sys.modules)"
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(SOURCE)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
