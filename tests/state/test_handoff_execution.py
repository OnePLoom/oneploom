"""실제 Windows에서 최초 기록의 인계/사용/중단 재개를 한 흐름으로 검사한다."""

import os
from pathlib import Path
import subprocess
import sys
import stat
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff_execution as execution, handoff_records as records
from oneploom.state.database import SCHEMA_VERSION, transaction
from tests.state import test_handoff_backups as backup_fixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 인계 실행")
class HandoffExecutionTests(unittest.TestCase):
    setUp = backup_fixture.BackupHandoffTests.setUp
    tx = backup_fixture.BackupHandoffTests.tx
    make_backup = backup_fixture.BackupHandoffTests.make_backup

    @property
    def target(self):
        return self.state.parent / "새 상태 # 한글" / "state.db"

    def run_handoff(self):
        return execution.handoff_state(self.db_path, self.target, db_id="db-a", handoff_id="handoff-a")

    def read_record(self, path):
        with transaction(path, db_id="db-a", schema_version=SCHEMA_VERSION) as db:
            return records.read_handoff_record(db, "handoff-a")

    def test_copy_all_history_files_activate_write_and_reopen(self):
        folder, _ = self.make_backup()
        (self.state / "active.md").write_text("진행 중\n", encoding="utf8")
        before = {p.relative_to(self.state): p.read_bytes() for p in self.state.rglob("*")
                  if p.is_file() and p != self.db_path}
        result = self.run_handoff()
        self.assertEqual(result.phase, records.HandoffPhase.ACTIVE)
        self.assertEqual(self.read_record(self.db_path).phase, records.HandoffPhase.RELEASED)
        for relative, body in before.items():
            self.assertEqual((self.state / relative).read_bytes(), body)
            self.assertEqual((self.target.parent / relative).read_bytes(), body)
        with transaction(self.target, db_id="db-a", schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("UPDATE tasks SET revision=revision+1 WHERE id='task-a'")
        with transaction(self.target, db_id="db-a", schema_version=SCHEMA_VERSION) as db:
            self.assertEqual(db.execute("SELECT revision FROM tasks WHERE id='task-a'").fetchone(), (1,))
        (self.target.parent / "active.md").write_text("다음 진도\n", encoding="utf8")
        after = self.target.read_bytes()
        self.assertEqual(self.run_handoff(), result)
        self.assertEqual(self.target.read_bytes(), after)
        self.assertEqual((self.target.parent / "active.md").read_text(encoding="utf8"), "다음 진도\n")
        with self.assertRaises(Problem) as caught, self.tx(write=True):
            self.fail("old source must stay frozen")
        self.assertEqual(caught.exception.reason, "handoff_pending")

    def test_database_only_handoff_is_usable(self):
        self.assertEqual(self.run_handoff().phase, records.HandoffPhase.ACTIVE)
        self.assertEqual([p.name for p in self.target.parent.iterdir()], ["state.db"])

    def test_unowned_existing_target_is_preserved(self):
        self.target.parent.mkdir()
        keep = self.target.parent / "user.txt"
        keep.write_bytes(b"keep")
        before = self.db_path.read_bytes()
        with self.assertRaises(Problem):
            self.run_handoff()
        self.assertEqual(keep.read_bytes(), b"keep")
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertFalse(self.target.exists())

    def test_extra_source_file_stops_before_target_creation(self):
        (self.state / "unexpected.txt").write_bytes(b"keep")
        before = self.db_path.read_bytes()
        with self.assertRaises(Problem):
            self.run_handoff()
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_named_stream_stops_before_target_creation(self):
        note = self.state / "active.md"
        note.write_bytes(b"body")
        Path(str(note) + ":extra").write_bytes(b"hidden data")
        with self.assertRaises(Problem) as caught:
            self.run_handoff()
        self.assertEqual(caught.exception.reason, "unsupported_state_metadata")
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(Path(str(note) + ":extra").read_bytes(), b"hidden data")

    def test_readonly_source_is_preserved_without_creating_target(self):
        note = self.state / "active.md"
        note.write_bytes(b"keep")
        note.chmod(stat.S_IREAD)
        self.addCleanup(note.chmod, stat.S_IWRITE)
        with self.assertRaises(Problem) as caught:
            self.run_handoff()
        self.assertEqual(caught.exception.reason, "unsupported_state_metadata")
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(note.read_bytes(), b"keep")

    def test_pending_other_attempt_does_not_create_target(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('other-plan','task-a','maintenance','fixture','{}','{}','now')")
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('other','task-a','other-plan','backup',2,'{}','prepared','fixture','now')")
        with self.assertRaises(Problem) as caught:
            self.run_handoff()
        self.assertEqual(caught.exception.reason, "handoff_attempts_pending")
        self.assertFalse(self.target.parent.exists())

    def test_expanded_child_permissions_prevent_activation(self):
        (self.state / "active.md").write_bytes(b"keep")
        with patch.object(execution, "_finish", side_effect=RuntimeError("before receive")), self.assertRaises(RuntimeError):
            self.run_handoff()
        note = self.target.parent / "active.md"
        grant = subprocess.run(["icacls.exe", str(note), "/grant", "*S-1-1-0:R"], capture_output=True)
        self.assertEqual(grant.returncode, 0, grant.stderr)
        with self.assertRaises(Problem) as caught:
            self.run_handoff()
        self.assertEqual(caught.exception.reason, "state_protection_changed")
        self.assertEqual(note.read_bytes(), b"keep")
        self.assertEqual(self.read_record(self.db_path).phase, records.HandoffPhase.PREPARED)

    def test_parent_child_locations_and_wrong_names_do_not_create_targets(self):
        for target in (self.db_path, self.state / "child/state.db", self.state.parent / "state.db",
                       self.state.parent / "new/not-state.db"):
            with self.subTest(target=target), self.assertRaises(Problem) as caught:
                execution.handoff_state(self.db_path, target, db_id="db-a", handoff_id="handoff-a")
            self.assertEqual(caught.exception.reason, "handoff_location_conflict")

    def test_error_after_completed_database_copy_reuses_candidate(self):
        original = execution.copy_to_reserved_database
        def fail_after(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("interrupted after copy")
        with patch.object(execution, "copy_to_reserved_database", side_effect=fail_after), self.assertRaises(RuntimeError):
            self.run_handoff()
        identity = files.observe_file(self.target).identity
        self.assertEqual(self.run_handoff().phase, records.HandoffPhase.ACTIVE)
        self.assertEqual(files.observe_file(self.target).identity, identity)

    def test_recorded_empty_candidate_is_completed(self):
        with patch.object(execution, "copy_to_reserved_database", side_effect=RuntimeError("before copy")), self.assertRaises(RuntimeError):
            self.run_handoff()
        self.assertEqual(self.target.stat().st_size, 0)
        self.assertEqual(self.run_handoff().phase, records.HandoffPhase.ACTIVE)

    def test_partial_database_candidate_is_preserved(self):
        with patch.object(execution, "copy_to_reserved_database", side_effect=RuntimeError("before copy")), self.assertRaises(RuntimeError):
            self.run_handoff()
        self.target.write_bytes(b"partial database")
        with self.assertRaises(Problem):
            self.run_handoff()
        self.assertEqual(self.target.read_bytes(), b"partial database")
        self.assertEqual(self.read_record(self.db_path).phase, records.HandoffPhase.PREPARED)

    def test_metadata_query_failure_is_not_treated_as_ordinary(self):
        with patch.object(execution, "check_transfer_metadata", side_effect=Problem("state_metadata_unavailable", "fixture", 3)):
            with self.assertRaises(Problem) as caught:
                self.run_handoff()
        self.assertEqual(caught.exception.reason, "state_metadata_unavailable")
        self.assertFalse(self.target.parent.exists())

    def test_changed_completed_copy_is_not_overwritten(self):
        with patch.object(execution, "_finish", side_effect=RuntimeError("before receive")), self.assertRaises(RuntimeError):
            self.run_handoff()
        note = self.target.parent / "user.txt"
        note.write_bytes(b"keep")
        with self.assertRaises(Problem):
            self.run_handoff()
        self.assertEqual(note.read_bytes(), b"keep")
        self.assertEqual(self.read_record(self.db_path).phase, records.HandoffPhase.PREPARED)

    def test_moved_target_or_different_request_is_not_adopted(self):
        with patch.object(execution, "_finish", side_effect=RuntimeError("before receive")), self.assertRaises(RuntimeError):
            self.run_handoff()
        with self.assertRaises(Problem) as caught:
            execution.handoff_state(self.db_path, self.state.parent / "other/state.db", db_id="db-a", handoff_id="handoff-a")
        self.assertEqual(caught.exception.reason, "handoff_location_changed")
        before = self.target.read_bytes()
        with self.assertRaises(Problem):
            execution.handoff_state(self.db_path, self.target, db_id="db-a", handoff_id="other")
        self.assertEqual(self.target.read_bytes(), before)

    def test_process_exit_after_each_committed_transition_resumes(self):
        # 종료 위치마다 별도 사례를 사용하며 같은 실행 이력을 되돌리지 않는다.
        for function in ("receive_handoff", "release_handoff", "activate_handoff"):
            with self.subTest(transition=function):
                fixture = HandoffExecutionTests("test_database_only_handoff_is_usable")
                fixture.setUp()
                try:
                    (fixture.state / "active.md").write_bytes(b"before")
                    script = '''
import os,sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from oneploom.state import handoff_execution as m
original=m.handoff_transaction
stop=sys.argv[3]
pending=False
transition=getattr(m,stop)
def changed(*args,**kwargs):
 global pending
 result=transition(*args,**kwargs);pending=True;return result
@contextmanager
def tx(*args,**kwargs):
 with original(*args,**kwargs) as db: yield db
 if pending: os._exit(73)
with patch.object(m,stop,side_effect=changed),patch.object(m,'handoff_transaction',side_effect=tx):
 m.handoff_state(Path(sys.argv[1]),Path(sys.argv[2]),db_id='db-a',handoff_id='handoff-a')
'''
                    result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                                             str(fixture.db_path), str(fixture.target), function],
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
                    self.assertEqual(fixture.run_handoff().phase, records.HandoffPhase.ACTIVE)
                    self.assertEqual((fixture.target.parent / "active.md").read_bytes(), b"before")
                finally:
                    fixture.doCleanups()
