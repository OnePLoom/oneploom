"""실제 Windows의 명령 설치/재사용/복구/제거 및 중단 뒤 재개를 검사한다."""

from dataclasses import asdict
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch
import winreg

from oneploom.errors import Problem
from oneploom.commands.progress import Progress
from oneploom.installation import execution
from oneploom.installation.planning import confirm_request, inspect_request, pending_plan, prepare_request
from oneploom.installation.registration import parse_registration, read_registration
from oneploom.platforms.windows.environment import UserPath, read_user_path, with_command_path, write_user_path
from oneploom.platforms.windows.files import protected_file
from tests.installation.fixtures import RegistrationFixture


@unittest.skipUnless(os.name == "nt", "Windows 사용자 명령 설치")
class RegistrationTests(RegistrationFixture, unittest.TestCase):
    def prepared(self, operation="install"):
        return prepare_request(operation, self.wheel, **self.options)

    def approved(self, plan, operation="install"):
        result, _ = confirm_request(plan.reference(), operation=operation, decision="approved",
                                    evidence={"channel": "terminal", "response": "y"})
        return result

    def test_preview_and_cancel_do_not_create_program_or_change_path(self):
        original = read_user_path()
        self.assertEqual(inspect_request("install", self.wheel, **self.options)["status"], "plan")
        self.assertFalse(self.root.exists())
        self.assertEqual(list(self.data.iterdir()), [])
        plan = self.prepared()
        self.assertFalse(self.root.exists())
        self.assertEqual(plan.reference(), self.prepared().reference())
        confirm_request(plan.reference(), operation="install", decision="cancelled",
                        evidence={"channel": "terminal", "response": "n"})
        self.assertIsNone(pending_plan(self.root))
        self.assertEqual(read_user_path(), original)
        self.assertFalse(self.root.exists())

    def test_unapproved_plan_cannot_write_and_unrelated_path_changes_are_preserved(self):
        plan = self.prepared()
        with self.assertRaises(Problem) as caught:
            execution.execute_registration(plan)
        self.assertEqual(caught.exception.reason, "registration_not_approved")
        self.assertFalse(self.root.exists())
        plan = self.approved(plan)
        before = read_user_path()
        write_user_path(before, UserPath(before.value + ";C:\\NewTool", before.kind))
        execution.execute_registration(plan)
        self.assertIn("C:\\NewTool", read_user_path().value)
        self.assertTrue((self.root / "bin" / "oneploom.exe").is_file())

    def test_install_reuse_repair_and_remove_preserve_other_files_and_path(self):
        original = read_user_path()
        plan = self.approved(self.prepared())
        output = io.StringIO()
        with Progress(output) as progress:
            self.assertEqual(execution.execute_registration(plan, progress=progress.update)["status"], "completed")
        self.assertIn("100% 등록 결과 확인: 완료", output.getvalue())
        registered, _ = read_registration(self.root)
        self.assertNotIn("pending", registered)
        first_environment = registered["current"]["environment"]
        command = self.root / "bin" / "oneploom.exe"
        result = subprocess.run([str(command), "--version"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn(self.options["version"], result.stdout)
        self.assertEqual(read_user_path().value, original.value + ";" + str(self.root / "bin"))
        info, = (self.root / first_environment).rglob("oneploom-*.dist-info")
        with (protected_file(info / "METADATA", read_shared=True),
              protected_file(info / "RECORD", read_shared=True),
              protected_file(info / "licenses/LICENSE", read_shared=True)):
            self.assertEqual(self.prepared()["reason"], "command_ready")
        with protected_file(info / "RECORD", write=True), self.assertRaises(Problem) as busy:
            self.prepared()
        self.assertEqual(busy.exception.reason, "file_busy")
        self.assertIsNone(pending_plan(self.root))
        # 잠긴 파일과 달리 실제 목록 누락은 복구할 수 있어야 한다.
        record = info / "RECORD"
        original_record = record.read_bytes()
        missing = b"".join(line for line in original_record.splitlines(True) if b"/licenses/LICENSE," not in line)
        for content in (missing, b"\xff"):
            record.write_bytes(content)
            with self.assertRaises(Problem) as damaged:
                self.prepared()
            self.assertEqual(damaged.exception.reason, "command_repair_required")
            self.assertEqual(inspect_request("repair", self.wheel, **self.options)["status"], "plan")
        record.write_bytes(original_record)
        # 실제 사용자 수정은 덮어 없애지 않고 별도 환경/명령으로 복구한다.
        command.write_bytes(b"broken command")
        marker = self.root / first_environment / "user-note.txt"
        marker.write_text("preserve", encoding="utf-8")
        with self.assertRaises(Problem) as caught:
            self.prepared()
        self.assertEqual(caught.exception.reason, "command_repair_required")
        repair = self.approved(self.prepared("repair"), "repair")
        output = io.StringIO()
        with Progress(output) as progress:
            execution.execute_registration(repair, progress=progress.update)
        self.assertIn("100% 등록 결과 확인: 완료", output.getvalue())
        repaired, _ = read_registration(self.root)
        repaired_environment = self.root / repaired["current"]["environment"]
        self.assertNotEqual(first_environment, repaired["current"]["environment"])
        self.assertEqual(marker.read_text(), "preserve")
        self.assertEqual(read_user_path().value.count(str(self.root / "bin")), 1)
        removal = self.approved(self.prepared("remove"), "remove")
        output = io.StringIO()
        with Progress(output) as progress:
            removed = execution.execute_registration(removal, progress=progress.update)
        self.assertIn("승인한 실행 환경 정리: 미완료", output.getvalue())
        self.assertNotIn("100% 승인한 실행 환경 정리", output.getvalue())
        self.assertIn("100% 등록 결과 확인: 완료", output.getvalue())
        self.assertFalse(command.exists())
        self.assertIsNone(read_registration(self.root)[0])
        self.assertEqual(read_user_path(), original)
        self.assertEqual(marker.read_text(), "preserve")
        self.assertFalse(repaired_environment.exists(), removed)
        self.assertEqual(len(removed["retained_environments"]), 1)
        # 이미 완료한 요청 재전달이 후속 제거를 취소하거나 옛 명령을 되살리지 않는다.
        output = io.StringIO()
        with Progress(output) as progress:
            self.assertTrue(execution.execute_registration(plan, progress=progress.update)["previously_completed"])
        self.assertNotIn("%", output.getvalue())
        self.assertFalse(command.exists())
        # 기록으로 확인한 제거 위치는 재설치할 수 있다. 남겨 둔 사용자 자료는 보존한다.
        reinstalled = self.approved(self.prepared())
        execution.execute_registration(reinstalled)
        self.assertTrue(command.exists())
        self.assertEqual(marker.read_text(), "preserve")

    def test_interrupted_installation_reuses_one_environment_across_retries(self):
        plan = self.approved(self.prepared())
        with patch.object(execution, "environment_inventory", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                execution.execute_registration(plan)
        environment, = (self.root / "envs").iterdir()
        info, = environment.rglob("oneploom-*.dist-info")
        with protected_file(info / "RECORD", write=True), self.assertRaises(Problem) as busy:
            execution.execute_registration(plan)
        self.assertEqual(busy.exception.reason, "file_busy")
        self.assertEqual(list((self.root / "envs").iterdir()), [environment])

        original = execution.write_user_path
        def interrupted(before, after):
            original(before, after)
            raise KeyboardInterrupt()
        interrupted_output = io.StringIO()
        with patch.object(execution, "write_user_path", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                with Progress(interrupted_output) as progress:
                    execution.execute_registration(plan, progress=progress.update)
        self.assertIn("사용자 PATH 적용: 중단", interrupted_output.getvalue())
        self.assertNotIn("100% 사용자 PATH 적용", interrupted_output.getvalue())
        self.assertNotIn("등록 결과 확인: 완료", interrupted_output.getvalue())
        self.assertIsNotNone(pending_plan(self.root))
        with self.assertRaises(Problem) as interrupted_preview:
            inspect_request("install", self.wheel, **self.options)
        self.assertEqual(interrupted_preview.exception.reason, "registration_pending")
        resumed_output = io.StringIO()
        with Progress(resumed_output) as progress:
            self.assertEqual(execution.execute_registration(plan, progress=progress.update)["status"], "completed")
        self.assertIn("100% 기존 실행 환경 확인: 완료", resumed_output.getvalue())
        self.assertIn("100% 등록 결과 확인: 완료", resumed_output.getvalue())
        self.assertNotIn("Python 실행 환경 생성", resumed_output.getvalue())
        self.assertEqual(list((self.root / "envs").iterdir()), [environment])
        self.assertNotIn("pending", read_registration(self.root)[0])
        with plan.journal.transaction() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_existing_foreign_folder_is_not_claimed(self):
        self.root.mkdir()
        marker = self.root / "keep.txt"
        marker.write_text("foreign", encoding="utf-8")
        with self.assertRaises(Problem) as caught:
            self.prepared()
        self.assertEqual(caught.exception.reason, "registration_owner_unknown")
        self.assertEqual(marker.read_text(), "foreign")

    def test_registry_types_empty_and_original_entry_are_preserved(self):
        before = read_user_path()
        entry = str(self.root / "bin")
        value, added = with_command_path(UserPath("", winreg.REG_SZ), entry)
        self.assertEqual(value, UserPath(entry, winreg.REG_SZ))
        value, added = with_command_path(UserPath(entry, winreg.REG_SZ), entry)
        self.assertFalse(added)
        self.assertEqual(with_command_path(value, entry, remove=True, added=added)[0], value)
        with self.assertRaises(Problem):
            UserPath("a", winreg.REG_MULTI_SZ)
        self.assertEqual(read_user_path(), before)

    def test_registration_rejects_duplicate_keys_escape_and_null_pending(self):
        invalid = [b'{"current":null,"current":null}', b'{"current":null,"pending":null}',
                   json.dumps({"current": {"environment": "envs/../../other", "command_sha256": "a"*64,
                                          "path": {"entry": str(self.root / "bin"), "added": True}}}).encode()]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(Problem):
                parse_registration(value, self.root)
