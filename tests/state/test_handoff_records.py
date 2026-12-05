"""실제 Windows DB 사본 두 개에서 인계 기록의 위치/순서/내용을 대조한다."""

from contextlib import closing
from dataclasses import replace
import os
import sqlite3
from pathlib import Path
import unittest

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff, handoff_records as records, inventory
from oneploom.state.backup import copy_to_reserved_database
from oneploom.state.database import transaction, SCHEMA_VERSION
from tests.state import test_handoff_backups as fixture


@unittest.skipUnless(os.name == "nt", "Windows 실제 두 DB 인계 기록")
class HandoffRecordTests(unittest.TestCase):
    setUp = fixture.BackupHandoffTests.setUp
    tx = fixture.BackupHandoffTests.tx
    references = fixture.BackupHandoffTests.references
    make_backup = fixture.BackupHandoffTests.make_backup

    def inputs(self):
        refs = self.references()
        return inventory.observe_handoff_inventory(self.state,
            handoff.observe_registered_handoff_files(self.state, refs), handoff.observe_handoff_backups(self.state, refs))

    def target_tx(self, *, write=False):
        return transaction(self.target_path, db_id="db-a", schema_version=SCHEMA_VERSION, write=write)

    def record_tx(self, *, target=False):
        return records.handoff_transaction(self.target_path if target else self.db_path,
                                           db_id="db-a", handoff_id="handoff-a")

    def prepare(self, *, include_backup=False, include_active=True):
        if include_active:
            (self.state / "active.md").write_text("진행 중 기록\n", encoding="utf8")
        if include_backup:
            self.make_backup()
        self.inventory = self.inputs()
        self.source = records.HandoffLocation(str(self.db_path), files.directory_identity(self.state),
                                              files.observe_file(self.db_path).identity)
        self.target_root = self.state.parent / "대상 # 새 위치"
        self.target_root.mkdir()
        self.target_path = self.target_root / "state.db"
        with files.reserve_database(self.target_path) as reserved:
            self.target = records.HandoffLocation(str(self.target_path), files.directory_identity(self.target_root), reserved.identity)
            with self.tx(write=True) as db:
                self.prepared = records.prepare_handoff_record(db, handoff_id="handoff-a", source=self.source,
                                                               target=self.target, inventory=self.inventory)
            copy_to_reserved_database(self.db_path, reserved, db_id="db-a")
        for directory in self.inventory.directories:
            (self.target_root / directory).mkdir(parents=True, exist_ok=True)
        for observed in self.inventory.files:
            files.copy_verified_file(self.state / observed.path, self.target_root / observed.path, expected=observed.file)
        self.copied = tuple(handoff.observe_handoff_file(self.target_root, item.path) for item in self.inventory.files)

    def receive(self, *, receipt="receipt-a", copied=None):
        with self.record_tx(target=True) as db:
            return records.receive_handoff(db, self.prepared, location=self.target,
                                           files=self.copied if copied is None else copied, receipt_id=receipt)

    def observed(self, root):
        return tuple(handoff.observe_handoff_file(root, item.path) for item in self.inventory.files)

    def release(self, received):
        with self.record_tx() as db:
            return records.release_handoff(db, received, location=self.source,
                                           source_files=self.observed(self.state), target_files=self.observed(self.target_root))

    def activate(self, released):
        with self.record_tx(target=True) as db:
            return records.activate_handoff(db, released, location=self.target, files=self.observed(self.target_root))

    def test_full_record_sequence_preserves_source_and_activates_only_target(self):
        self.prepare(include_backup=True)
        received = self.receive()
        released = self.release(received)
        active = self.activate(released)
        self.assertEqual([r.phase for r in (self.prepared, received, released, active)],
                         list(records.HandoffPhase))
        with self.tx() as db:
            self.assertEqual(records.read_handoff_record(db, "handoff-a"), released)
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE id='handoff-a'").fetchone(), ("prepared",))
        with self.target_tx() as db:
            self.assertEqual(records.read_handoff_record(db, "handoff-a"), active)
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE id='handoff-a'").fetchone(), ("ended",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual((self.state / "active.md").read_bytes(), (self.target_root / "active.md").read_bytes())

    def test_duplicate_preparation_preserves_the_original(self):
        self.prepare()
        with self.record_tx() as db:
            before = db.total_changes
            actual = records.prepare_handoff_record(db, handoff_id="handoff-a", source=self.source,
                                                    target=self.target, inventory=self.inventory)
            self.assertEqual(actual, self.prepared)
            self.assertEqual(db.total_changes, before)

    def test_each_transition_is_idempotent_with_same_receipt(self):
        self.prepare()
        received = self.receive()
        self.assertEqual(self.receive(), received)
        released = self.release(received)
        self.assertEqual(self.release(received), released)
        active = self.activate(released)
        before = self.target_path.read_bytes()
        self.assertEqual(self.activate(released), active)
        self.assertEqual(self.target_path.read_bytes(), before)

    def test_source_connection_cannot_register_target_receipt_even_with_target_observation(self):
        self.prepare()
        with self.assertRaises(Problem) as caught, self.record_tx() as db:
            records.receive_handoff(db, self.prepared, location=self.target, files=self.copied, receipt_id="receipt-a")
        self.assertEqual(caught.exception.reason, "handoff_wrong_database")

    def test_target_connection_cannot_release_source(self):
        self.prepare()
        received = self.receive()
        with self.assertRaises(Problem) as caught, self.record_tx(target=True) as db:
            records.release_handoff(db, received, location=self.source,
                                    source_files=self.observed(self.state), target_files=self.observed(self.target_root))
        self.assertEqual(caught.exception.reason, "handoff_wrong_database")

    def test_changed_location_identity_is_not_accepted(self):
        self.prepare()
        for location in (replace(self.target, root_identity="other"), replace(self.target, database_identity="other")):
            with self.subTest(location=location), self.assertRaises(Problem) as caught, self.record_tx(target=True) as db:
                records.receive_handoff(db, self.prepared, location=location, files=self.copied, receipt_id="receipt-a")
            self.assertEqual(caught.exception.reason, "handoff_location_changed")

    def test_missing_extra_duplicate_or_changed_copy_is_not_received(self):
        self.prepare()
        original, = self.copied
        cases = ((), (original, original), (replace(original, path="extra.md"),),
                 (replace(original, root_identity="other"),),
                 (replace(original, file=replace(original.file, sha256="0" * 64)),))
        for copied in cases:
            with self.subTest(copied=copied), self.assertRaises(Problem) as caught:
                self.receive(copied=copied)
            self.assertEqual(caught.exception.reason, "handoff_copy_mismatch")
        with self.target_tx() as db:
            self.assertIsNone(records.read_handoff_record(db, "handoff-a").receipt_id)

    def test_receipt_cannot_be_replaced(self):
        self.prepare()
        self.receive()
        with self.assertRaises(Problem) as caught:
            self.receive(receipt="another")
        self.assertEqual(caught.exception.reason, "handoff_receipt_conflict")

    def test_release_needs_received_target_and_activation_needs_released_source(self):
        self.prepare()
        with self.assertRaises(Problem):
            self.release(self.prepared)
        received = self.receive()
        with self.assertRaises(Problem) as caught:
            self.activate(received)
        self.assertEqual(caught.exception.reason, "handoff_not_released")

    def test_other_transfer_record_cannot_confirm_current_target(self):
        self.prepare()
        received = self.receive()
        with self.assertRaises(Problem) as caught:
            self.release(replace(received, payload_sha256="0" * 64))
        self.assertEqual(caught.exception.reason, "handoff_record_conflict")

    def test_changed_database_after_copy_is_not_received(self):
        self.prepare()
        with closing(sqlite3.connect(self.target_path, autocommit=True)) as db:
            # 외부 작성자의 잘못된 쓰기를 주입한다. 정상 인계 흐름은 이 쓰기를 하면 안 된다.
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('unexpected','task-a','maintenance','fixture','{}','{}','now')")
        with self.assertRaises(Problem) as caught:
            self.receive()
        self.assertEqual(caught.exception.reason, "handoff_input_changed")

    def test_activation_failure_rolls_back_attempt_and_handoff_together(self):
        self.prepare()
        released = self.release(self.receive())
        with self.assertRaises(KeyboardInterrupt), self.record_tx(target=True) as db:
            records.activate_handoff(db, released, location=self.target, files=self.observed(self.target_root))
            raise KeyboardInterrupt
        with self.target_tx() as db:
            self.assertEqual(records.read_handoff_record(db, "handoff-a").phase, records.HandoffPhase.RECEIVED)
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE id='handoff-a'").fetchone(), ("prepared",))
        self.activate(released)

    def test_stale_inventory_does_not_prepare_handoff(self):
        observed = self.inputs()
        source = records.HandoffLocation(str(self.db_path), observed.registered.root_identity, files.observe_file(self.db_path).identity)
        target = records.HandoffLocation(str(self.state.parent / "other/state.db"), "other-root", "other-file")
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('unexpected','task-a','maintenance','fixture','{}','{}','now')")
        with self.assertRaises(Problem) as caught, self.tx(write=True) as db:
            records.prepare_handoff_record(db, handoff_id="handoff-a", source=source, target=target, inventory=observed)
        self.assertEqual(caught.exception.reason, "handoff_input_changed")

    def test_sidecar_or_foreign_inventory_root_is_not_prepared(self):
        observed = self.inputs()
        source = records.HandoffLocation(str(self.db_path), observed.registered.root_identity, files.observe_file(self.db_path).identity)
        target = records.HandoffLocation(str(self.state.parent / "other/state.db"), "other-root", "other-file")
        cases = (replace(observed, database_entries=("state.db", "state.db-journal")),
                 replace(observed, registered=replace(observed.registered, root_identity="other")))
        for candidate in cases:
            with self.subTest(candidate=candidate), self.assertRaises(Problem) as caught, self.tx(write=True) as db:
                records.prepare_handoff_record(db, handoff_id="handoff-a", source=source, target=target, inventory=candidate)
            self.assertEqual(caught.exception.reason, "handoff_source_not_ready")

    def test_same_source_and_target_is_rejected(self):
        observed = self.inputs()
        source = records.HandoffLocation(str(self.db_path), observed.registered.root_identity, files.observe_file(self.db_path).identity)
        with self.assertRaises(Problem) as caught, self.tx(write=True) as db:
            records.prepare_handoff_record(db, handoff_id="handoff-a", source=source, target=source, inventory=observed)
        self.assertEqual(caught.exception.reason, "handoff_location_conflict")

    def test_cancelled_attempt_cannot_freeze_preparation(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE attempts SET cancel_requested_at='cancelled',revision=revision+1 WHERE id='handoff-a'")
        observed = self.inputs()
        source = records.HandoffLocation(str(self.db_path), observed.registered.root_identity, files.observe_file(self.db_path).identity)
        target = records.HandoffLocation(str(self.state.parent / "other/state.db"), "other-root", "other-file")
        with self.assertRaises(Problem) as caught, self.tx(write=True) as db:
            records.prepare_handoff_record(db, handoff_id="handoff-a", source=source, target=target, inventory=observed)
        self.assertEqual(caught.exception.reason, "handoff_attempt_changed")

    def test_other_pending_attempt_blocks_freezing_current_inventory(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('backup-plan','task-a','maintenance','fixture','{}','{}','now')")
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('backup-pending','task-a','backup-plan','backup',2,'{}','prepared','fixture','now')")
        observed = self.inputs()
        source = records.HandoffLocation(str(self.db_path), observed.registered.root_identity, files.observe_file(self.db_path).identity)
        target = records.HandoffLocation(str(self.state.parent / "other/state.db"), "other-root", "other-file")
        with self.assertRaises(Problem) as caught, self.tx(write=True) as db:
            records.prepare_handoff_record(db, handoff_id="handoff-a", source=source, target=target, inventory=observed)
        self.assertEqual(caught.exception.reason, "handoff_attempts_pending")

    def test_unsafe_ambiguous_or_incomplete_file_list_is_not_frozen(self):
        self.prepare()
        item, = self.inventory.files
        cases = [replace(self.inventory, files=(replace(item, path=path),))
                 for path in ("../elsewhere", "state.db", "state.db-wal", "folder/note.md")]
        cases += [replace(self.inventory, files=(item, replace(item, path="ACTIVE.md"))),
                  replace(self.inventory, directories=("active.md",))]
        for candidate in cases:
            with self.subTest(candidate=candidate), self.assertRaises(Problem) as caught, self.record_tx() as db:
                records.prepare_handoff_record(db, handoff_id="handoff-a", source=self.source,
                                               target=self.target, inventory=candidate)
            self.assertEqual(caught.exception.reason, "invalid_handoff_payload")

    def test_malformed_source_confirmation_is_not_accepted_on_read(self):
        self.prepare()
        with closing(sqlite3.connect(self.db_path, autocommit=True)) as db:
            # SQL은 필드/순서를 검사하지만 JSON의 의미까지 검증하지 않는다.
            db.execute("UPDATE handoffs SET state='released',receipt_id='receipt-a',receipt_json='{}',source_confirmation_json='{}'")
        with self.assertRaises(Problem) as caught, self.tx() as db:
            records.read_handoff_record(db, "handoff-a")
        self.assertEqual(caught.exception.reason, "invalid_handoff_record")

    def test_malformed_external_record_reports_problem_without_writing(self):
        self.prepare()
        for action in (lambda: self.release(None), lambda: self.activate(None)):
            with self.assertRaises(Problem) as caught:
                action()
            self.assertEqual(caught.exception.reason, "invalid_handoff_record")
        with self.assertRaises(Problem) as caught, self.record_tx(target=True) as db:
            records.receive_handoff(db, None, location=self.target, files=self.copied, receipt_id="receipt-a")
        self.assertEqual(caught.exception.reason, "invalid_handoff_record")

    def test_normal_changes_after_activation_do_not_repeat_initial_fingerprint_check(self):
        self.prepare()
        released = self.release(self.receive())
        active = self.activate(released)
        with self.target_tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('later','task-a','maintenance','fixture','{}','{}','now')")
        self.assertEqual(self.activate(released), active)


if __name__ == "__main__":
    unittest.main()
