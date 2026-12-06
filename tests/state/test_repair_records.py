"""복구 준비와 후보 관측의 DB 계약. 관측 값의 실제 파일 검증은 별도 실행 계층이다."""

from dataclasses import replace
import hashlib
import os
import sqlite3
import unittest

from oneploom.errors import Problem
from oneploom.platforms.windows.files import FileObservation
from oneploom.state import handoff, repair_records as records
from tests.state import test_repair as fixture


@unittest.skipUnless(os.name == "nt", "Windows 제품 DB 복구 기록")
class BackupRepairRecordTests(unittest.TestCase):
    setUp = fixture.BackupRecoveryTests.setUp
    tx = fixture.BackupRecoveryTests.tx
    references = fixture.BackupRecoveryTests.references
    make_backup = fixture.BackupRecoveryTests.make_backup
    missing_with_source = fixture.BackupRecoveryTests.missing_with_source
    assess = fixture.BackupRecoveryTests.assess

    def prepare(self):
        self.missing_with_source()
        self.assessment = self.assess()
        self.replacement = self.assessment.replacements[0]
        with self.tx(write=True) as db:
            records.prepare_backup_repair(db, self.assessment, self.replacement,
                                          task_id="task-a", plan_id="repair-plan", attempt_id="repair-attempt")

    def candidate(self, db, *, ident="candidate-a", path="backups/backup-a/files/recovery.candidate"):
        records.prepare_repair_candidate(db, attempt_id="repair-attempt", candidate_id=ident, path=path)

    def observe(self, db, phase, *, identifier=None, candidate="candidate-a", body=None, identity="file-a", file_id=None):
        if body is None:
            body = b"" if phase == "created" else b"copy"
        observed = FileObservation(identity, hashlib.sha256(body).hexdigest(), len(body), file_id or identity)
        records.record_repair_observation(db, observation_id=identifier or phase, candidate_id=candidate,
                                          phase=phase, observed=observed)
        return observed

    def test_prepare_keeps_history_and_registers_two_usage_holds(self):
        self.prepare()
        with self.tx() as db:
            request = records.read_repair_request(db, "repair-attempt")
            self.assertEqual(request["target_path"], "backups/backup-a/files/log")
            self.assertEqual(request["source_path"], "backups/backup-b/files/log")
            self.assertEqual(db.execute("SELECT kind,state FROM attempts WHERE id='repair-attempt'").fetchone(), ("repair", "prepared"))
            self.assertEqual(db.execute("SELECT backup_id,released_at FROM resource_holds ORDER BY backup_id").fetchall(), [("backup-a", None), ("backup-b", None)])
            self.assertEqual(db.execute("SELECT count(*) FROM backups").fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(len(handoff.read_handoff_references(db, handoff_id="handoff-a").records["backup_repairs"]), 1)

    def test_same_preparation_is_idempotent_but_different_owner_is_conflict(self):
        self.prepare()
        with self.tx(write=True) as db:
            before = db.total_changes
            records.prepare_backup_repair(db, self.assessment, self.replacement,
                                          task_id="task-a", plan_id="repair-plan", attempt_id="repair-attempt")
            self.assertEqual(db.total_changes, before)
            with self.assertRaises(Problem) as caught:
                records.prepare_backup_repair(db, self.assessment, self.replacement,
                                              task_id="other", plan_id="repair-plan", attempt_id="repair-attempt")
            self.assertEqual(caught.exception.reason, "repair_attempt_conflict")

    def test_changed_database_rejects_old_assessment_without_preparation(self):
        self.missing_with_source()
        assessment = self.assess()
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('other','task-a','maintenance','fixture','{}','{}','now')")
        with self.tx(write=True) as db, self.assertRaises(Problem) as caught:
            records.prepare_backup_repair(db, assessment, assessment.replacements[0],
                                          task_id="task-a", plan_id="repair-plan", attempt_id="repair-attempt")
        self.assertEqual(caught.exception.reason, "repair_input_changed")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM backup_repairs").fetchone()[0], 0)

    def test_transaction_failure_does_not_leave_partial_preparation(self):
        self.missing_with_source()
        assessment = self.assess()
        with self.assertRaises(RuntimeError), self.tx(write=True) as db:
            records.prepare_backup_repair(db, assessment, assessment.replacements[0],
                                          task_id="task-a", plan_id="repair-plan", attempt_id="repair-attempt")
            raise RuntimeError("simulated caller failure")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM backup_repairs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM resource_holds").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM plans WHERE id='repair-plan'").fetchone()[0], 0)

    def test_candidate_is_prepared_before_observations_and_without_file_creation(self):
        self.prepare()
        paths = set(self.state.rglob("*"))
        with self.tx(write=True) as db:
            self.candidate(db)
            self.candidate(db)
            candidate, = records.read_repair_candidates(db, "repair-attempt")
            self.assertEqual(candidate.sequence, 1)
            self.assertIsNone(candidate.phase)
        self.assertEqual(set(self.state.rglob("*")), paths)

    def test_invalid_candidate_paths_are_rejected(self):
        self.prepare()
        for path in ("../escape", "state.db", "backups/backup-a/files/log", "backups/backup-b/files/log",
                     "backups/backup-a/other/candidate", "C:/outside/candidate"):
            with self.subTest(path=path), self.tx(write=True) as db, self.assertRaises(Problem):
                self.candidate(db, path=path)
        with self.tx() as db:
            self.assertFalse(records.read_repair_candidates(db, "repair-attempt"))

    def test_new_candidate_requires_retaining_previous_candidate(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            with self.assertRaises(sqlite3.IntegrityError):
                self.candidate(db, ident="candidate-b", path="backups/backup-a/files/second")
            self.observe(db, "created")
            self.observe(db, "retained", body=b"partial")
            self.candidate(db, ident="candidate-b", path="backups/backup-a/files/second")
            old, new = records.read_repair_candidates(db, "repair-attempt")
            self.assertEqual((old.phase, old.observation.size), (records.RepairPhase.RETAINED, 7))
            self.assertIsNone(new.phase)
            self.assertEqual(new.sequence, 2)

    def test_created_verified_placed_and_completion_release_holds(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            self.observe(db, "created")
            self.observe(db, "verified")
            self.observe(db, "placed")
            records.finish_backup_repair(db, "repair-attempt")
            records.finish_backup_repair(db, "repair-attempt")
            self.assertEqual(db.execute("SELECT state,unresolved_reason FROM attempts WHERE id='repair-attempt'").fetchone(), ("ended", None))
            self.assertEqual(db.execute("SELECT count(*) FROM resource_holds WHERE released_at IS NULL").fetchone()[0], 0)
        with self.tx() as db:
            refs = handoff.read_handoff_references(db, handoff_id="handoff-a")
            self.assertEqual(len(refs.records["repair_candidates"]), 1)
            self.assertEqual(len(refs.records["repair_observations"]), 3)

    def test_completion_without_placement_is_not_allowed(self):
        self.prepare()
        with self.tx(write=True) as db:
            with self.assertRaises(Problem):
                records.finish_backup_repair(db, "repair-attempt")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE attempts SET state='ended',ended_at='now',revision=revision+1 WHERE id='repair-attempt'")
            self.assertEqual(db.execute("SELECT count(*) FROM resource_holds WHERE released_at IS NULL").fetchone()[0], 2)

    def test_recorded_candidate_identity_and_expected_content_cannot_change(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            with self.assertRaises(Problem):
                self.observe(db, "created", body=b"not empty")
            self.observe(db, "created")
            for changes in ({"identity": "other"}, {"body": b"wrong"}):
                with self.subTest(changes=changes), self.assertRaises(Problem):
                    self.observe(db, "verified", **changes)
            self.observe(db, "verified")
            with self.assertRaises(Problem):
                self.observe(db, "placed", identity="other")

    def test_placement_records_changed_creation_observation_for_the_same_file(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            self.observe(db, "created")
            self.observe(db, "verified")
            placed = self.observe(db, "placed", identity="new-created-time", file_id="file-a")
            self.assertEqual(records.read_repair_candidates(db, "repair-attempt")[0].observation, placed)
            records.finish_backup_repair(db, "repair-attempt")

    def test_duplicate_observation_is_idempotent_and_conflict_is_reported(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            self.observe(db, "created")
            before = db.total_changes
            self.observe(db, "created")
            self.assertEqual(db.total_changes, before)
            with self.assertRaises(Problem) as caught:
                self.observe(db, "created", identity="other")
            self.assertEqual(caught.exception.reason, "repair_observation_conflict")

    def test_phase_skips_and_branches_are_rejected(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            with self.assertRaises(Problem):
                self.observe(db, "placed")
            self.observe(db, "created")
            with self.assertRaises(sqlite3.IntegrityError):
                self.observe(db, "placed")
            self.observe(db, "retained")
            with self.assertRaises(sqlite3.IntegrityError):
                self.observe(db, "verified")

    def test_cancelled_attempt_cannot_add_observations_or_complete(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            self.observe(db, "created")
            self.observe(db, "verified")
            self.observe(db, "placed")
            db.execute("UPDATE attempts SET cancel_requested_at='now',revision=revision+1 WHERE id='repair-attempt'")
            with self.assertRaises(Problem):
                records.finish_backup_repair(db, "repair-attempt")
            self.assertEqual(db.execute("SELECT count(*) FROM resource_holds WHERE released_at IS NULL").fetchone()[0], 2)

    def test_new_records_cannot_be_updated_or_deleted(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            self.observe(db, "created")
            for table, column in (("backup_repairs", "created_at"), ("repair_candidates", "path"), ("repair_observations", "observed_at")):
                for statement in (f"UPDATE {table} SET {column}='changed'", f"DELETE FROM {table}"):
                    with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                        db.execute(statement)

    def test_invalid_phase_or_observation_is_rejected_before_insert(self):
        self.prepare()
        with self.tx(write=True) as db:
            self.candidate(db)
            for phase, value in (("invented", FileObservation("id", "a" * 64, 1, "file-a")),
                                 ("created", FileObservation("", "a" * 64, 0, "file-a")),
                                 ("created", FileObservation("id", "bad", 0, "file-a")),
                                 ("created", FileObservation("id", "a" * 64, True, "file-a")),
                                 ("created", FileObservation("id", "a" * 64, 0, ""))):
                with self.subTest(phase=phase, value=value), self.assertRaises(Problem):
                    records.record_repair_observation(db, observation_id="bad", candidate_id="candidate-a", phase=phase, observed=value)
            self.assertEqual(db.execute("SELECT count(*) FROM repair_observations").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
