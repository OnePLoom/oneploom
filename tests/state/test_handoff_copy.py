"""실제 준비 기록과 Windows 후보를 사용해 DB 복사 중단/재개를 확인한다."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff_copy
from oneploom.state.database import transaction, SCHEMA_VERSION
from tests.state import test_handoff_records as fixture
from tests.state.test_handoff_file import change_creation_time


@unittest.skipUnless(os.name == "nt", "실제 Windows 후보 재개")
class HandoffCopyTests(unittest.TestCase):
    setUp = fixture.HandoffRecordTests.setUp
    tx = fixture.HandoffRecordTests.tx
    references = fixture.HandoffRecordTests.references
    inputs = fixture.HandoffRecordTests.inputs
    prepare = fixture.HandoffRecordTests.prepare
    receive = fixture.HandoffRecordTests.receive
    release = fixture.HandoffRecordTests.release
    activate = fixture.HandoffRecordTests.activate
    observed = fixture.HandoffRecordTests.observed
    record_tx = fixture.HandoffRecordTests.record_tx

    def prepare_empty(self):
        with patch.object(fixture, "copy_to_reserved_database"):
            self.prepare()
        self.assertEqual(self.target_path.stat().st_size, 0)

    def resume(self):
        return handoff_copy.resume_handoff_copy(self.db_path, db_id="db-a", handoff_id="handoff-a")

    def rejected(self, reason=None, action=None):
        paths = (self.db_path, self.target_path)
        before = {p: p.read_bytes() if p.is_file() else None for p in paths}
        with self.assertRaises(Problem) as caught:
            (action or self.resume)()
        if reason:
            self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(before, {p: p.read_bytes() if p.is_file() else None for p in paths})

    def test_same_empty_candidate_resumes_without_changing_source_or_identity(self):
        self.prepare_empty()
        before = self.db_path.read_bytes()
        self.assertEqual(self.resume(), self.prepared)
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertGreater(self.target_path.stat().st_size, 0)
        self.assertEqual(files.observe_file(self.target_path).identity, self.target.database_identity)
        with self.assertRaises(Problem) as caught:
            with transaction(self.target_path, db_id="db-a", schema_version=SCHEMA_VERSION, write=True):
                self.fail("copy must not activate")
        self.assertEqual(caught.exception.reason, "handoff_pending")

    def test_completed_copy_is_read_without_copying_or_writing_again(self):
        self.prepare()
        before = self.target_path.read_bytes()
        with patch.object(handoff_copy, "copy_to_reserved_database", side_effect=AssertionError("must not copy")):
            self.assertEqual(self.resume(), self.prepared)
        self.assertEqual(self.target_path.read_bytes(), before)

    def test_received_copy_keeps_its_existing_receipt(self):
        self.prepare()
        received = self.receive()
        before = self.target_path.read_bytes()
        self.assertEqual(self.resume(), received)
        self.assertEqual(self.target_path.read_bytes(), before)

    def test_released_source_does_not_restart_copy(self):
        self.prepare()
        self.release(self.receive())
        self.rejected("handoff_copy_not_pending")

    def test_target_database_cannot_be_used_as_source(self):
        self.prepare()
        self.rejected("handoff_location_changed", lambda: handoff_copy.resume_handoff_copy(
            self.target_path, db_id="db-a", handoff_id="handoff-a"))

    def test_unregistered_empty_file_does_not_authorize_copy(self):
        self.target_path = self.state.parent / "empty.db"
        self.target_path.touch()
        self.rejected("handoff_not_prepared")

    def test_wrong_id_or_invalid_path_preserves_existing_files(self):
        self.prepare_empty()
        for source, db_id, handoff_id in ((str(self.db_path), "db-a", "handoff-a"),
                                        (self.db_path, "other", "handoff-a"),
                                        (self.db_path, "db-a", "other")):
            with self.subTest(source=source, db_id=db_id, handoff_id=handoff_id):
                self.rejected(action=lambda: handoff_copy.resume_handoff_copy(source, db_id=db_id, handoff_id=handoff_id))

    def test_missing_candidate_is_not_created(self):
        self.prepare_empty()
        self.target_path.rename(self.target_root / "saved.db")
        self.rejected()
        self.assertFalse(self.target_path.exists())

    def test_replaced_empty_candidate_is_not_adopted(self):
        self.prepare_empty()
        self.target_path.rename(self.target_root / "saved.db")
        self.target_path.touch()
        self.rejected("handoff_location_changed")

    def test_nonempty_corrupt_candidate_is_not_overwritten(self):
        self.prepare_empty()
        self.target_path.write_bytes(b"user data, not a database")
        self.rejected("state_database_failed")

    def test_complete_copy_with_changed_data_is_not_overwritten(self):
        self.prepare()
        with closing(sqlite3.connect(self.target_path, autocommit=True)) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('unexpected','task-a','maintenance','fixture','{}','{}','now')")
        self.rejected("handoff_input_changed")

    def test_changed_source_stops_before_writing_empty_target(self):
        self.prepare_empty()
        with closing(sqlite3.connect(self.db_path, autocommit=True)) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('unexpected','task-a','maintenance','fixture','{}','{}','now')")
        self.rejected("handoff_input_changed")

    def test_replaced_root_does_not_adopt_same_file_at_same_text_path(self):
        self.prepare_empty()
        saved = self.target_root.with_name("saved root")
        self.target_root.rename(saved)
        self.target_root.mkdir()
        (saved / "state.db").rename(self.target_path)
        self.rejected("handoff_location_changed")

    def test_hard_link_candidate_and_its_other_name_are_preserved(self):
        self.prepare_empty()
        alias = self.target_root / "alias.db"
        os.link(self.target_path, alias)
        self.rejected()
        self.assertEqual(alias.read_bytes(), b"")

    def test_creation_time_change_is_not_accepted_as_same_candidate(self):
        self.prepare_empty()
        change_creation_time(self.target_path)
        self.rejected("handoff_location_changed")

    def test_remaining_database_companions_are_preserved_before_copy_or_reuse(self):
        self.prepare_empty()
        for path in (self.db_path, self.target_path):
            for suffix in ("-journal", "-wal", "-shm", "-other"):
                with self.subTest(path=path, suffix=suffix):
                    extra = path.with_name(path.name + suffix)
                    extra.write_bytes(b"pending companion")
                    self.rejected("handoff_database_companions")
                    self.assertEqual(extra.read_bytes(), b"pending companion")
                    extra.unlink()

    def test_closed_low_level_reservation_still_cannot_be_used(self):
        self.prepare_empty()
        with files.reopen_empty_database(self.target_path, expected_identity=self.target.database_identity) as reserved:
            pass
        with self.assertRaises(Problem) as caught:
            reserved.claim_empty()
        self.assertEqual(caught.exception.reason, "invalid_database_reservation")

    def test_low_level_reopen_requires_identity_and_empty_state(self):
        self.prepare_empty()
        for identity in (None, "", "another file"):
            with self.subTest(identity=identity), self.assertRaises(Problem):
                with files.reopen_empty_database(self.target_path, expected_identity=identity):
                    self.fail("must reject")
        self.target_path.write_bytes(b"existing")
        self.rejected(action=lambda: self.open_nonempty())

    def open_nonempty(self):
        with files.reopen_empty_database(self.target_path, expected_identity=self.target.database_identity):
            self.fail("must reject")

    def test_interruption_before_backup_keeps_empty_candidate_for_record_backed_retry(self):
        self.prepare_empty()
        before = self.db_path.read_bytes()
        with patch.object(handoff_copy, "copy_to_reserved_database", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.resume()
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.target_path.read_bytes(), b"")
        self.assertEqual(self.resume(), self.prepared)

    def test_failure_after_backup_is_reconciled_without_another_copy(self):
        self.prepare_empty()
        copy = handoff_copy.copy_to_reserved_database
        def fail_after_copy(*args, **kwargs):
            copy(*args, **kwargs)
            raise KeyboardInterrupt
        with patch.object(handoff_copy, "copy_to_reserved_database", side_effect=fail_after_copy):
            with self.assertRaises(KeyboardInterrupt):
                self.resume()
        before = self.target_path.read_bytes()
        self.assertEqual(self.resume(), self.prepared)
        self.assertEqual(self.target_path.read_bytes(), before)

    def test_source_query_blocks_sql_writes_and_both_database_names_stay_protected(self):
        self.prepare_empty()
        copy = handoff_copy.copy_to_reserved_database
        def inspect_then_copy(*args, **kwargs):
            for path in (self.db_path, self.target_path):
                with self.assertRaises(OSError):
                    path.rename(path.with_suffix(".moved"))
            with closing(sqlite3.connect(self.db_path, autocommit=True, timeout=0)) as db:
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                               "VALUES('concurrent','task-a','maintenance','fixture','{}','{}','now')")
            copy(*args, **kwargs)
        with patch.object(handoff_copy, "copy_to_reserved_database", side_effect=inspect_then_copy):
            self.assertEqual(self.resume(), self.prepared)

    def test_late_contents_in_empty_candidate_are_preserved(self):
        self.prepare_empty()
        reopen = handoff_copy.reopen_empty_database
        def write_before_reopen(*args, **kwargs):
            self.target_path.write_bytes(b"late user contents")
            return reopen(*args, **kwargs)
        before = self.db_path.read_bytes()
        with patch.object(handoff_copy, "reopen_empty_database", side_effect=write_before_reopen):
            with self.assertRaises(Problem) as caught:
                self.resume()
        self.assertEqual(caught.exception.reason, "database_reservation_changed")
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.target_path.read_bytes(), b"late user contents")

    def test_other_process_ownership_stops_source_or_target_resume(self):
        self.prepare_empty()
        code = """
import sys
from pathlib import Path
from oneploom.platforms.windows.ownership import directory_ownership
with directory_ownership(Path(sys.argv[1])):
    print('ready',flush=True)
    sys.stdin.readline()
"""
        for root in (self.state, self.target_root):
            with self.subTest(root=root):
                with subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", code, str(root)],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    try:
                        self.assertEqual(child.stdout.readline().strip(), b"ready")
                        self.rejected("state_busy")
                    finally:
                        child.communicate(b"done\n", timeout=10)
                    self.assertEqual(child.returncode, 0)

    def test_process_exit_before_and_after_copy_is_reconciled(self):
        self.prepare_empty()
        code = """
import os,sys
from pathlib import Path
from unittest.mock import patch
from oneploom.state import handoff_copy
copy=handoff_copy.copy_to_reserved_database
def interrupted(*args,**kwargs):
    if sys.argv[2]=='after':copy(*args,**kwargs)
    os._exit(74)
with patch.object(handoff_copy,'copy_to_reserved_database',side_effect=interrupted):
    handoff_copy.resume_handoff_copy(Path(sys.argv[1]),db_id='db-a',handoff_id='handoff-a')
"""
        before = self.db_path.read_bytes()
        for stage in ("before", "after"):
            result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, str(self.db_path), stage],
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 74, result.stderr.decode("utf8"))
            self.assertEqual(self.db_path.read_bytes(), before)
            self.assertEqual(self.target_path.stat().st_size == 0, stage == "before")
        target = self.target_path.read_bytes()
        self.assertEqual(self.resume(), self.prepared)
        self.assertEqual(self.target_path.read_bytes(), target)
