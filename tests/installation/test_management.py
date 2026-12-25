"""외부 묶음과 같은 명령 입력으로 확인/적용/재사용/제거를 실행한다."""

from contextlib import redirect_stdout, redirect_stderr
import csv
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile

from oneploom.commands import management
from oneploom.errors import Problem
from oneploom.harness import bundle
from oneploom.installation.release import load_release
from oneploom.platforms.windows.environment import UserPath, read_user_path, with_command_path, write_user_path
from oneploom.platforms.windows.files import protected_file
from tests.installation.fixtures import RegistrationFixture
from tools.build_release import build_release


class Terminal(io.StringIO):
    def isatty(self):
        return True


class ManagementTests(RegistrationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        source = Path(__file__).resolve().parents[2]
        archive = build_release(source, self.wheel, self.area / "output")
        self.release = self.area / "release"
        with zipfile.ZipFile(archive) as bundle:
            names = bundle.namelist()
            self.assertFalse(any(name.startswith(("tests/", ".harness/", ".agents/", ".codex/")) for name in names))
            self.assertFalse(any(name.endswith((".pyc", ".db", ".log")) for name in names))
            bundle.extractall(self.release)

    def call(self, tokens, value=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        incoming = io.StringIO(json.dumps(value)) if value is not None else io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("sys.stdin", incoming), patch.object(management, "notify_environment", return_value=True):
            code = management.main(tokens, release_root=self.release)
        return code, json.loads(stdout.getvalue()) if "--json" in tokens else stdout.getvalue()

    def test_preview_shows_the_same_targets_as_confirmation_without_registering(self):
        original = self._actual_path()
        entry = str(self.root / "bin")
        code, empty = self.call(["command", "remove", "--preview", "--json"])
        self.assertEqual((code, empty["change_required"], empty["reason"]), (0, False, "command_not_installed"))
        existing, _ = with_command_path(original, entry)
        for current, action in ((original, "추가"), (existing, "유지")):
            with self.subTest(action=action):
                if current != original:
                    write_user_path(original, current)
                code, screen = self.call(["command", "install", "--preview"])
                self.assertEqual(code, 0, screen)
                self.assertIn(f"설치 위치: {self.root}", screen)
                self.assertIn(str(self.root / "bin" / "oneploom.exe"), screen)
                self.assertIn(f"사용자 PATH: {entry} ({action})", screen)
                self.assertNotIn("OtherTools", screen)
                self.assertNotIn("y/n", screen)
                self.assertFalse(self.root.exists())
                self.assertEqual(list(self.data.iterdir()), [])
                self.assertEqual(self._actual_path(), current)

    def test_json_prepare_apply_reuse_remove_and_repeated_remove(self):
        code, preview = self.call(["command", "install", "--preview", "--json"])
        self.assertEqual(code, 0, preview)
        self.assertFalse(self.root.exists())
        self.assertFalse((self.data / "OnepLoom").exists())
        code, prepared = self.call(["command", "install", "--prepare", "--json"])
        self.assertEqual(code, 3, prepared)
        self.assertNotIn("plan_ref", preview)
        self.assertNotIn("OtherTools", str(preview))
        self.assertEqual(preview["changes"], prepared["changes"])
        code, saved = self.call(["command", "install", "--preview", "--json"])
        self.assertEqual(code, 0, saved)
        self.assertEqual(saved["changes"], prepared["changes"])
        self.assertNotIn("plan_ref", saved)
        code, blocked = self.call(["command", "remove", "--preview", "--json"])
        self.assertEqual((code, blocked["reason"]), (3, "registration_pending"))
        self.assertEqual(prepared["changes"]["path_action"], "add")
        self.assertEqual(prepared["changes"]["environments_to_remove"], [])
        # 온라인으로 다시 받거나 같은 ZIP을 다른 위치에 풀어도 계획과 실제 내용은 같아야 한다.
        self.release = self.release.rename(self.area / "next")
        value = {"plan_ref": prepared["plan_ref"], "decision": "approved", "evidence": {"channel": "terminal", "response": "y"}}
        with (protected_file(self.release / self.wheel.name, read_shared=True),
              patch("oneploom.installation.maintenance._remove_before", side_effect=PermissionError())):
            code, applied = self.call(["command", "install", "--apply", "--input", "-", "--json"], value)
        self.assertEqual(code, 0, applied)
        self.assertEqual(applied["operation"], "command.install")
        self.assertEqual(applied["cleanup"]["status"], "pending")
        self.assertTrue(Path(applied["command"]).is_file())
        with patch.object(management, "cleanup_registration", side_effect=AssertionError("preview must not clean")):
            code, ready = self.call(["command", "install", "--preview", "--json"])
            self.assertEqual((code, ready["change_required"], ready["reason"]), (0, False, "command_ready"))
            self.assertNotIn("changes", ready)
            self.assertEqual(self.call(["command", "install", "--prepare", "--json"])[0], 0)
        code, unchanged = self.call(["command", "install", "--json"])
        self.assertEqual((code, unchanged["reason"]), (0, "command_ready"))
        self.assertEqual(unchanged["cleanup"]["status"], "complete")
        _, preview = self.call(["command", "remove", "--preview", "--json"])
        _, prepared = self.call(["command", "remove", "--prepare", "--json"])
        self.assertEqual(preview["changes"], prepared["changes"])
        self.assertEqual(prepared["changes"]["path_action"], "remove")
        self.assertEqual(len(prepared["changes"]["environments_to_remove"]), 1)
        value["plan_ref"] = prepared["plan_ref"]
        # 이 요청에서 이미 항목을 제거했다. 재개할 때는 다른 프로그램이 추가한 항목을 남겨야 한다.
        tokens = ["command", "remove", "--apply", "--input", "-", "--json"]
        with patch("oneploom.installation.execution._cleanup", side_effect=KeyboardInterrupt()):
            self.assertEqual(self.call(tokens, value)[0], 4)
        current = read_user_path()
        self.assertNotIn(str(self.root / "bin"), current.value)
        edited = UserPath(current.value + r";C:\OtherApp", current.kind)
        write_user_path(current, edited)
        # 제거 시점에 사용 중이던 환경도 마지막 정리에서 제거가 확인되면 보존 수에 넣지 않는다.
        with patch("oneploom.installation.execution.remove_environment",
                   return_value={"removed": False, "reason": "environment_in_use"}):
            code, removed = self.call(tokens, value)
        self.assertFalse(Path(prepared["changes"]["environments_to_remove"][0]).exists())
        self.assertEqual(read_user_path(), edited)
        self.assertEqual(code, 0, removed)
        self.assertEqual(removed["operation"], "command.remove")
        self.assertEqual(removed["retained_environments"], [])
        self.assertIn("전용 실행 환경: 1개 제거, 0개 보존", removed["message"])
        self.assertIn("사용자 PATH: OnepLoom 항목만 제거", removed["message"])
        self.assertNotIn("OtherTools", str(removed))
        code, removed_again = self.call(["command", "remove", "--json"])
        self.assertEqual((code, removed_again["reason"]), (0, "command_not_installed"))

    def test_environment_failure_identifies_step_without_exposing_child_output(self):
        before = self._actual_path()
        code, plan = self.call(["command", "install", "--prepare", "--json"])
        self.assertEqual(code, 3)
        value = {"plan_ref": plan["plan_ref"], "decision": "approved",
                 "evidence": {"channel": "terminal", "response": "y"}}
        failure = subprocess.CalledProcessError(1, ["private-command"], output=b"private-output")
        with patch("venv.EnvBuilder.create", side_effect=failure):
            first = self.call(["command", "install", "--apply", "--input", "-", "--json"], value)
        # 중단된 환경에 일부만 기록된 패키지는 보존하고 새 후보에서 설치를 이어 간다.
        incomplete, = (self.root / "envs").iterdir()
        info = incomplete / "Lib/site-packages" / f"oneploom-{self.options['version']}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_bytes(b"Name: oneploom\n")
        (info / "RECORD").write_bytes(b"")
        with patch("venv.EnvBuilder.create"), patch("subprocess.run", side_effect=failure):
            retry = self.call(["command", "install", "--json"])
        self.assertEqual((info / "METADATA").read_bytes(), b"Name: oneploom\n")
        for (code, result), step in ((first, "Python 실행 환경 생성"), (retry, "OnepLoom 패키지 설치")):
            with self.subTest(step=step):
                self.assertEqual((code, result["reason"]), (3, "environment_install_failed"))
                self.assertIn(step, result["message"])
                self.assertIn("경로 길이", result["message"])
                self.assertIn("같은 관리 명령", result["message"])
                self.assertNotIn("private-", str(result))
        self.assertEqual(self._actual_path(), before)
        self.assertFalse((self.root / "bin" / "oneploom.exe").exists())

    def test_release_change_and_invalid_confirmation_never_start_install(self):
        code, result = self.call(["command", "install", "--apply", "--input", "-", "--json"], {"decision": "approved"})
        self.assertEqual(code, 2, result)
        (self.release / "lib/oneploom/_version.py").write_text("changed", encoding="utf-8")
        with self.assertRaises(Problem):
            load_release(self.release)
        self.assertFalse(self.root.exists())

    def test_project_copy_checks_the_actual_notice_against_its_distribution(self):
        site = self.area / "site-packages"
        with zipfile.ZipFile(self.wheel) as archive:
            archive.extractall(site)
        info = site / f"oneploom-{self.options['version']}.dist-info"
        original = bundle.notice(None)
        for source, record, path in (
            (self.release / "lib", self.release / "release.json", self.release / "LICENSE"),
            (site, info / "RECORD", info / "licenses/LICENSE"),
        ):
            with self.subTest(source=source.name), patch("oneploom.installation.release.__file__",
                                                      str(source / "oneploom/installation/release.py")):
                # 서로 다른 프로젝트에서 같은 설치본의 고지와 대조 자료를 동시에 읽을 수 있다.
                with protected_file(record, read_shared=True), protected_file(path, read_shared=True):
                    self.assertEqual(bundle.notice(None), original)
                with protected_file(path, write=True), self.assertRaises(Problem) as locked:
                    bundle.notice(None)
                self.assertEqual(locked.exception.reason, "file_busy")
                path.write_bytes(b"local replacement")
                with self.assertRaises(Problem) as caught:
                    bundle.notice(None)
                self.assertEqual(caught.exception.reason, "harness_notice_missing")
                self.assertNotIn("local replacement", str(caught.exception))

    def test_individually_valid_files_cannot_give_installer_and_command_different_notices(self):
        manifest = self.release / "release.json"
        data = json.loads(manifest.read_bytes())
        other = b"terms for a different release"
        (self.release / "LICENSE").write_bytes(other)
        data["files"]["LICENSE"] = hashlib.sha256(other).hexdigest()
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code, result = self.call(["command", "install", "--json"])
        self.assertEqual((code, result["reason"]), (3, "invalid_release"))
        self.assertFalse(self.root.exists())

    def test_invalid_asset_names_return_release_error_without_installing(self):
        manifest = self.release / "release.json"
        original = json.loads(manifest.read_text(encoding="utf-8"))
        for field, value in (("wheel", None), ("project", []), ("wheel", "../outside.whl")):
            with self.subTest(field=field, value=value):
                manifest.write_text(json.dumps(original | {field: value}), encoding="utf-8")
                code, result = self.call(["command", "install", "--json"])
                self.assertEqual((code, result["reason"]), (3, "invalid_release"), result)
        self.assertFalse(self.root.exists())

    def test_external_script_help_and_unknown_option_do_not_install(self):
        for args, code in (([], 0), (["--help"], 0), (["command", "--help"], 0), (["--unknown-secret=value"], 2)):
            result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(self.release / "oneploom.py"), *args],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn("unknown-secret", result.stdout + result.stderr)
        self.assertFalse(self.root.exists())

    def test_remove_confirmation_default_no_case_insensitive_and_eof(self):
        for operation in ("install", "repair", "remove"):
            default = operation == "install"
            for answer, agreed in (("\n", default), ("Y\n", True), ("N\n", False), ("YES\n", True), ("no\n", False), ("q\n", False)):
                with self.subTest(operation=operation, answer=answer):
                    output = Terminal()
                    self.assertEqual(management.confirm(Terminal(answer), output, "확인", default=operation == "install")[1], agreed)
                    self.assertIn("[y/n, Enter=진행]" if default else "[y/n, Enter=취소]", output.getvalue())
                    self.assertIn("확인 [y/n, Enter=", output.getvalue())
                    self.assertEqual(output.getvalue().splitlines(), ["", f"확인 [y/n, Enter={'진행' if default else '취소'}]", "> "])
            with self.assertRaises(Problem) as caught:
                management.confirm(Terminal(), Terminal(), "확인", default=operation == "install")
            self.assertEqual(caught.exception.reason, "input_ended")

    def test_terminal_enter_installs_but_cannot_remove(self):
        code, preview = self.call(["command", "install", "--preview"])
        self.assertEqual(code, 0, preview)
        stdout = Terminal()
        with patch("sys.stdin", Terminal("\n")), redirect_stdout(stdout), patch.object(management, "notify_environment", return_value=True):
            self.assertEqual(management.main(["command", "install"], release_root=self.release), 0)
        command = self.root / "bin" / "oneploom.exe"
        self.assertTrue(command.is_file())
        rendered = stdout.getvalue()
        for line in preview.splitlines():
            if line.startswith("  "):
                self.assertIn(line, rendered)
        self.assertIn("\n\n설치를 진행할까요? [y/n, Enter=진행]\n> ", rendered)
        self.assertTrue(rendered.startswith("\n[OnepLoom 설치]\n\n"))
        self.assertTrue(rendered.endswith("\n\n"))
        self.assertLess(rendered.index("중단되면 같은 관리 명령"), rendered.index("설치를 진행할까요?"))
        self.assertIn("Python 실행 환경 생성: 완료", rendered)
        self.assertIn("OnepLoom 패키지 설치: 완료", rendered)
        record, = (self.root / "envs").glob("*/Lib/site-packages/oneploom-*.dist-info/RECORD")
        with record.open(encoding="utf-8", newline="") as stream:
            count = len(list(csv.reader(stream)))
        self.assertIn(f"설치 파일 확인: {count}/{count}개 완료", rendered)
        self.assertIn("명령 실행 확인: 3/3개 완료", rendered)
        self.assertIn("100% 등록 결과 확인: 완료", rendered)
        self.assertEqual(rendered.count("100%"), 10)
        self.assertLess(rendered.index("100% 등록 결과 확인"), rendered.index("용도가 끝난 내부 자료 정리"))
        with patch("sys.stdin", Terminal("\n\n\n")), redirect_stdout(Terminal()):
            self.assertEqual(management.main(["command", "remove"], release_root=self.release), 4)
        self.assertTrue(command.is_file())
        environment, = (self.root / "envs").iterdir()
        note = environment / "my-note.txt"
        note.write_text("keep", encoding="utf-8")
        output = Terminal()
        with patch("sys.stdin", Terminal("Y\n")), redirect_stdout(output), patch.object(management, "notify_environment", return_value=True):
            self.assertEqual(management.main(["command", "remove"], release_root=self.release), 0)
        self.assertIn(f"보존 위치: {self.root}", output.getvalue())
        self.assertIn("전용 실행 환경: 0개 제거, 1개 보존", output.getvalue())
        self.assertIn(f"envs/{environment.name}: environment_changed", output.getvalue())
        self.assertIn("승인한 실행 환경 정리: 미완료", output.getvalue())
        self.assertNotIn("100% 승인한 실행 환경 정리", output.getvalue())
        self.assertIn("100% 등록 결과 확인: 완료", output.getvalue())
        self.assertEqual(note.read_text(encoding="utf-8"), "keep")
