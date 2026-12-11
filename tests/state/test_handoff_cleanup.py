"""인계 뒤 외부 중복 사본만 정리하며 현재 기록과 사용자 추가 파일을 보존한다."""

from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from oneploom.state import handoff_cleanup as cleanup
from oneploom.state.database import inspect_database
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.errors import Problem
from tests.state import test_handoff_execution as fixture


class HandoffCleanupTests(unittest.TestCase):
    setUp = fixture.HandoffExecutionTests.setUp
    tx = fixture.HandoffExecutionTests.tx
    make_backup = fixture.HandoffExecutionTests.make_backup
    target = fixture.HandoffExecutionTests.target
    run_handoff = fixture.HandoffExecutionTests.run_handoff

    def test_copies_are_removed_only_after_target_works_and_repeat_preserves_new_files(self):
        self.make_backup()
        (self.state / "active.md").write_text("active", encoding="utf-8")
        self.run_handoff()
        copies = {p.relative_to(self.target.parent): p.read_bytes() for p in self.target.parent.rglob("*")
                  if p.is_file() and p != self.target}
        result = cleanup.cleanup_handoff(self.target)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(self.state.exists())
        for name, body in copies.items():
            self.assertEqual((self.target.parent / name).read_bytes(), body)
        with inspect_database(self.target) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.state.mkdir()
        marker = self.state / "user.txt"
        marker.write_text("new", encoding="utf-8")
        before = self.target.read_bytes()
        self.assertEqual(cleanup.cleanup_handoff(self.target), {"status": "complete", "removed": 0, "retained": []})
        self.assertEqual(marker.read_text(), "new")
        self.assertEqual(self.target.read_bytes(), before)

    def test_changed_target_and_unknown_source_file_are_preserved(self):
        (self.state / "active.md").write_text("active", encoding="utf-8")
        self.run_handoff()
        target_note = self.target.parent / "active.md"
        target_note.write_text("changed", encoding="utf-8")
        self.assertEqual(cleanup.cleanup_handoff(self.target)["status"], "pending")
        self.assertTrue(self.db_path.exists())
        self.assertEqual((self.state / "active.md").read_text(), "active")
        target_note.write_text("active", encoding="utf-8")
        marker = self.state / "keep.txt"
        marker.write_text("user", encoding="utf-8")
        result = cleanup.cleanup_handoff(self.target)
        self.assertEqual(result["status"], "pending", result)
        self.assertEqual(marker.read_text(), "user")
        self.assertFalse(self.db_path.exists())
        marker.unlink()  # 시험 사용자가 직접 자기 파일을 정리한 뒤의 재시도.
        self.assertEqual(cleanup.cleanup_handoff(self.target)["status"], "complete")

    def test_delete_then_interrupt_retries_without_source_database(self):
        self.run_handoff()
        remove = cleanup._remove
        def interrupt(source, name, entry):
            remove(source, name, entry)
            if name == "state.db":
                raise KeyboardInterrupt()
        with patch.object(cleanup, "_remove", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            cleanup.cleanup_handoff(self.target)
        self.assertFalse(self.db_path.exists())
        self.assertEqual(cleanup.cleanup_handoff(self.target)["status"], "complete")
        self.assertFalse(self.state.exists())

    def test_modified_source_after_failed_removal_is_not_deleted(self):
        self.run_handoff()
        with patch.object(cleanup, "_remove", side_effect=PermissionError()):
            result = cleanup.cleanup_handoff(self.target)
        self.assertEqual(result["status"], "pending")
        # 내용이 같아도 새로 생성된 다른 파일은 이전 원본으로 취급하지 않는다.
        old = self.db_path.with_name("user-saved.db")
        self.db_path.rename(old)
        self.db_path.write_bytes(old.read_bytes())
        result = cleanup.cleanup_handoff(self.target)
        self.assertEqual(result["status"], "pending", result)
        self.assertTrue(self.db_path.exists())
        self.assertTrue(old.exists())

    def test_unactivated_target_cannot_delete_source(self):
        with patch("oneploom.state.handoff_execution.activate_handoff", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.run_handoff()
        result = cleanup.cleanup_handoff(self.target)
        self.assertEqual(result["status"], "pending")
        self.assertTrue(self.db_path.exists())
        self.run_handoff()
        self.assertEqual(cleanup.cleanup_handoff(self.target)["status"], "complete")

    def test_cleanup_scope_and_sql_completion_cannot_be_forged(self):
        with self.tx(write=True) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO handoff_cleanup(handoff_id,manifest_json) VALUES('handoff-a','{\"entries\":{}}')")
        record = self.run_handoff()
        with patch.object(cleanup, "_remove", side_effect=PermissionError()):
            cleanup.cleanup_handoff(self.target)
        with inspect_database(self.target) as db:
            manifest = json.loads(db.execute("SELECT manifest_json FROM handoff_cleanup").fetchone()[0])
        for name in ("../outside", "C:/outside"):
            invalid = {"entries": dict(manifest["entries"])}
            invalid["entries"][name] = invalid["entries"].pop("state.db")
            with self.assertRaises(Problem):
                cleanup._entries(invalid, record)
        statements = ("UPDATE handoff_cleanup SET completed_at='false success'",
                      "UPDATE handoff_cleanup SET manifest_json='{\"entries\":{}}'",
                      "DELETE FROM handoff_cleanup")
        for statement in statements:
            with transaction(self.target, db_id="db-a", schema_version=SCHEMA_VERSION, write=True) as db:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement)
        self.assertTrue(self.db_path.exists())
        self.assertEqual(cleanup.cleanup_handoff(self.target)["status"], "complete")

    def test_actual_process_termination_after_database_removal_can_finish_cleanup(self):
        self.run_handoff()
        marker = self.state.parent / "cleanup-ready"
        child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-m", "tests.state.handoff_cleanup_worker",
                                  str(self.target), str(marker)], cwd=Path(__file__).resolve().parents[2],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 30
            while not marker.exists():
                if child.poll() is not None:
                    self.fail(child.communicate()[1].decode("utf-8"))
                if time.monotonic() > deadline:
                    self.fail("cleanup boundary not reached")
                time.sleep(0.05)
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=30)
        self.assertNotEqual(child.returncode, 0)
        self.assertFalse(self.db_path.exists())
        self.assertEqual(cleanup.cleanup_handoff(self.target)["status"], "complete")
