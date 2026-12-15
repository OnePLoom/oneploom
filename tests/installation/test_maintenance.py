"""완료 후 정리의 실제 파일 보존, 재시도와 불변 관측을 Windows에서 확인한다."""

import io
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from oneploom.commands.progress import Progress
from oneploom.installation.execution import execute_registration
from oneploom.installation.maintenance import cleanup_registration
from oneploom.installation.planning import confirm_request, prepare_request
from oneploom.installation.registration import read_registration
from oneploom.installation.store import CleanupPart, CleanupState
from tests.installation.fixtures import RegistrationFixture


class MaintenanceTests(RegistrationFixture, unittest.TestCase):
    def approve(self, operation="install"):
        plan = prepare_request(operation, self.wheel, **self.options)
        return confirm_request(plan.reference(), operation=operation, decision="approved",
                               evidence={"channel": "terminal", "response": "y"})[0]

    def test_install_repair_and_repetition_remove_only_obsolete_owned_files(self):
        plan = self.approve()
        result = execute_registration(plan)
        self.assertEqual(result["cleanup"]["status"], "complete", result)
        self.assertGreater(result["cleanup"]["removed"], 0)
        self.assertEqual(list(self.root.rglob("*.before")), [])
        with plan.journal.transaction() as db:
            effect_id = db.execute("SELECT effect_id FROM command_cleanup_observations WHERE part='before' LIMIT 1").fetchone()[0]
        # 정리가 끝난 이름에 생긴 새 사용자 파일은 반복 실행으로 지우지 않는다.
        new_user_file = self.root / f".oneploom-{effect_id}.before"
        new_user_file.write_text("new user file", encoding="utf-8")
        registered, _ = read_registration(self.root)
        old_environment = self.root / registered["current"]["environment"]
        command = self.root / "bin/oneploom.exe"
        command.write_bytes(b"user-modified launcher")
        repair = self.approve("repair")
        repaired = execute_registration(repair)
        self.assertEqual(repaired["cleanup"]["status"], "complete", repaired)
        self.assertFalse(old_environment.exists())
        self.assertTrue(any(p.read_bytes() == b"user-modified launcher" for p in (self.root / "bin").glob("*.before")))
        self.assertEqual(new_user_file.read_text(), "new user file")
        installed, _ = read_registration(self.root)
        active = self.root / installed["current"]["environment"]
        def counts():
            with repair.journal.transaction() as db:
                return db.execute("SELECT count(*) FROM command_cleanup_observations").fetchone()
        count = counts()
        for _ in range(2):
            self.assertEqual(cleanup_registration(self.root), {"status": "complete", "removed": 0, "retained": []})
        self.assertEqual(counts(), count)
        self.assertTrue(active.is_dir())
        self.assertEqual(subprocess.run([str(command), "--version"], capture_output=True).returncode, 0)

    def test_cleanup_failure_keeps_success_and_retry_does_not_reapply(self):
        plan = self.approve()
        output = io.StringIO()
        with patch("oneploom.installation.maintenance._remove_before", side_effect=PermissionError()), Progress(output) as progress:
            result = execute_registration(plan, progress=progress.update)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["cleanup"]["status"], "pending")
        self.assertIn("100% 등록 결과 확인: 완료", output.getvalue())
        self.assertIn("용도가 끝난 내부 자료 정리: 미완료", output.getvalue())
        self.assertNotIn("100% 용도가 끝난 내부 자료 정리", output.getvalue())
        before = plan.journal.effects()
        environments = list((self.root / "envs").iterdir())
        with plan.journal.transaction() as db:
            count = db.execute("SELECT count(*) FROM command_cleanup_observations").fetchone()
        self.assertGreater(count[0], 0)
        with patch("oneploom.installation.maintenance._remove_before", side_effect=PermissionError()):
            cleanup_registration(self.root)
        with plan.journal.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM command_cleanup_observations").fetchone(), count)
        self.assertEqual(cleanup_registration(self.root)["status"], "complete")
        self.assertEqual(plan.journal.effects(), before)
        self.assertEqual(list((self.root / "envs").iterdir()), environments)
        self.assertEqual(list(self.root.glob("*.before")), [])

    def test_changed_internal_copy_and_unregistered_files_are_retained(self):
        plan = self.approve()
        with patch("oneploom.installation.maintenance._remove_before", side_effect=PermissionError()):
            execute_registration(plan)
        before = next(self.root.glob("*.before"))
        before.write_text("user modification", encoding="utf-8")
        unknown = self.root / ".oneploom-unknown.new"
        unknown.write_text("unknown", encoding="utf-8")
        result = cleanup_registration(self.root)
        self.assertEqual(result["status"], "pending", result)
        self.assertEqual(before.read_text(), "user modification")
        self.assertEqual(unknown.read_text(), "unknown")
        # 현재 등록이 바뀌었으면 과거 완료 기록만으로 정리하지 않는다.
        command = self.root / "bin/oneploom.exe"
        command.write_bytes(b"changed")
        self.assertEqual(cleanup_registration(self.root)["retained"][0]["reason"], "command_verification_failed")
        self.assertEqual(before.read_text(), "user modification")

    def test_running_old_environment_is_retained_then_removed_after_exit(self):
        execute_registration(self.approve())
        registered, _ = read_registration(self.root)
        old = self.root / registered["current"]["environment"]
        # 설치 뒤 처음 사용하는 모듈도 기록되지 않은 캐시를 남기지 않아야 한다.
        subprocess.run([str(old / "Scripts/python.exe"), "-I", "-c", "import oneploom.commands.self_update"], check=True)
        child = subprocess.Popen([str(old / "Scripts/python.exe"), "-I", "-B", "-c",
                                  "import sys; print('ready', flush=True); sys.stdin.read()"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            (self.root / "bin/oneploom.exe").write_bytes(b"repair required")
            result = execute_registration(self.approve("repair"))
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["cleanup"]["status"], "pending", result)
            self.assertTrue(old.exists())
        finally:
            child.communicate("", timeout=30)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(cleanup_registration(self.root, pending_only=True)["status"], "complete")
        self.assertFalse(old.exists())
        with patch("oneploom.installation.maintenance._sweep", side_effect=AssertionError("already clean")):
            self.assertEqual(cleanup_registration(self.root, pending_only=True)["removed"], 0)

    def test_observations_require_completed_effects_and_cannot_reopen_removed_paths(self):
        plan = self.approve()
        with plan.journal.transaction(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO command_cleanup_observations(effect_id,part,state,recorded_at) VALUES('missing','before','removed','now')")
        execute_registration(plan)
        with plan.journal.transaction() as db:
            effect_id = db.execute("SELECT effect_id FROM command_cleanup_observations LIMIT 1").fetchone()[0]
        self.assertEqual(plan.journal.cleanup_result(effect_id, CleanupPart.BEFORE), ("removed", None))
        for statement, values in (
            ("UPDATE command_cleanup_observations SET reason='changed'", ()),
            ("DELETE FROM command_cleanup_observations", ()),
            ("INSERT INTO command_cleanup_observations(effect_id,part,state,reason,recorded_at) VALUES(?,?,?,?,?)",
             (effect_id, "before", "retained", "changed", "now")),
            ("INSERT INTO command_cleanup_observations(effect_id,part,state,reason,recorded_at) VALUES(?,?,?,?,?)",
             (effect_id, "environment", "retained", None, "now")),
        ):
            with plan.journal.transaction(write=True) as db, self.assertRaises(sqlite3.IntegrityError):
                db.execute(statement, values)
        with self.assertRaises(ValueError):
            plan.journal.record_cleanup(effect_id, "foreign", CleanupState.REMOVED)
