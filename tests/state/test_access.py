"""인계 도중의 운영 쓰기/조회 차단과 실제 Windows DB 식별 보호."""

from contextlib import closing
from dataclasses import replace
import os
import shutil
import sqlite3
import unittest

from oneploom.errors import Problem
from oneploom.projects.store import read_settings
from oneploom.state.access import check_operating_state, validate_location
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.handoff_records import handoff_transaction
from tests.state import test_handoff_records as fixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 운영 DB 접근 경계")
class HandoffAccessTests(unittest.TestCase):
    setUp = fixture.HandoffRecordTests.setUp
    tx = fixture.HandoffRecordTests.tx
    references = fixture.HandoffRecordTests.references
    make_backup = fixture.HandoffRecordTests.make_backup
    inputs = fixture.HandoffRecordTests.inputs
    prepare = fixture.HandoffRecordTests.prepare
    target_tx = fixture.HandoffRecordTests.target_tx
    record_tx = fixture.HandoffRecordTests.record_tx
    observed = fixture.HandoffRecordTests.observed
    receive = fixture.HandoffRecordTests.receive
    release = fixture.HandoffRecordTests.release
    activate = fixture.HandoffRecordTests.activate

    def assert_blocked(self, path, reason="handoff_pending"):
        before = path.read_bytes()
        with self.assertRaises(Problem) as caught:
            with transaction(path, db_id="db-a", schema_version=SCHEMA_VERSION, write=True):
                self.fail("ordinary write body must not run")
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(path.read_bytes(), before)
        with transaction(path, db_id="db-a", schema_version=SCHEMA_VERSION) as db:
            with self.assertRaises(Problem) as caught:
                read_settings(db, project_id="project-a", root=self.state)
            self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(path.read_bytes(), before)

    def test_prepared_received_and_released_block_ordinary_use_but_allow_transition(self):
        self.prepare()
        self.assert_blocked(self.db_path)
        self.assert_blocked(self.target_path)
        received = self.receive()
        self.assert_blocked(self.target_path)
        released = self.release(received)
        self.assert_blocked(self.db_path)
        self.assert_blocked(self.target_path)
        self.activate(released)
        with self.target_tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('next','task-a','maintenance','fixture','{}','{}','now')")
        self.assert_blocked(self.db_path)

    def test_no_handoff_allows_existing_operating_writes(self):
        with self.tx(write=True) as db:
            check_operating_state(db)
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('next','task-a','maintenance','fixture','{}','{}','now')")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM plans WHERE id='next'").fetchone(), ("next",))

    def test_activated_copy_in_another_directory_is_not_an_operating_database(self):
        self.prepare()
        self.activate(self.release(self.receive()))
        copy = self.target_root.with_name("별도 사본")
        shutil.copytree(self.target_root, copy)
        self.assert_blocked(copy / "state.db", "handoff_location_changed")
        with self.target_tx(write=True):
            pass

    def test_replacement_file_at_same_path_is_rejected(self):
        self.prepare()
        self.activate(self.release(self.receive()))
        original = self.target_path.with_name("preserved.db")
        self.target_path.rename(original)
        shutil.copyfile(original, self.target_path)
        self.assert_blocked(self.target_path, "handoff_location_changed")
        self.assertEqual(original.read_bytes(), self.target_path.read_bytes())

    def test_wrong_handoff_cannot_use_specialized_transaction(self):
        self.prepare()
        with self.assertRaises(Problem) as caught:
            with handoff_transaction(self.db_path, db_id="db-a", handoff_id="other"):
                self.fail("wrong handoff body must not run")
        self.assertEqual(caught.exception.reason, "handoff_record_conflict")

    def test_unprepared_attempt_cannot_use_specialized_transaction(self):
        with self.assertRaises(Problem) as caught:
            with handoff_transaction(self.db_path, db_id="db-a", handoff_id="other"):
                self.fail("missing handoff must not run")
        self.assertEqual(caught.exception.reason, "handoff_not_prepared")

    def test_copied_pending_database_cannot_resume_from_foreign_location(self):
        self.prepare()
        copy = self.target_root.with_name("다른 사본")
        shutil.copytree(self.target_root, copy)
        with self.assertRaises(Problem) as caught:
            with handoff_transaction(copy / "state.db", db_id="db-a", handoff_id="handoff-a"):
                self.fail("copied location must not resume")
        self.assertEqual(caught.exception.reason, "handoff_location_changed")

    def test_missing_gate_table_is_not_treated_as_no_handoff(self):
        with closing(sqlite3.connect(self.db_path, autocommit=True)) as db:
            db.execute("DROP TABLE handoffs")
        before = self.db_path.read_bytes()
        with self.assertRaises(Problem) as caught, self.tx(write=True):
            self.fail("missing table must not pass")
        self.assertEqual(caught.exception.reason, "state_database_failed")
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_connection_keeps_file_and_parent_names_protected(self):
        with self.tx(write=True) as db:
            with self.assertRaises(OSError):
                self.db_path.rename(self.db_path.with_suffix(".moved"))
            with self.assertRaises(OSError):
                self.state.rename(self.state.with_name("moved"))
            db.execute("SELECT 1")
        with self.tx() as db:
            with self.assertRaises(OSError):
                self.db_path.rename(self.db_path.with_suffix(".moved"))
            db.execute("SELECT 1")

    def test_gate_requires_a_transaction(self):
        with closing(sqlite3.connect(self.db_path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                check_operating_state(db)
        self.assertEqual(caught.exception.reason, "state_transaction_required")

    def test_case_alias_of_same_actual_location_remains_usable(self):
        self.prepare()
        from oneploom.state.handoff_records import receive_handoff
        with self.record_tx(target=True) as db:
            received = receive_handoff(db, self.prepared, location=replace(self.target, path=self.target.path.upper()),
                                       files=self.copied, receipt_id="receipt-a")
        self.activate(self.release(received))
        with transaction(type(self.target_path)(str(self.target_path).upper()), db_id="db-a",
                         schema_version=SCHEMA_VERSION, write=True):
            pass

    def test_location_text_preserves_utf8_validation(self):
        self.prepare()
        with self.assertRaises(Problem) as caught:
            validate_location(replace(self.target, root_identity="\ud800"))
        self.assertEqual(caught.exception.reason, "invalid_handoff_location")


if __name__ == "__main__":
    unittest.main()
