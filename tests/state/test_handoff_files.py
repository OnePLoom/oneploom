"""실제 Windows 생성/중단과 SQLite 진행 기록을 함께 대조한다."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff_files, handoff_records as records
from oneploom.state.backup import copy_to_reserved_database
from oneploom.state.database import transaction, SCHEMA_VERSION
from oneploom.state.handoff_format import CopyPhase
from oneploom.state.handoff_progress import record_copy_progress
from tests.state import test_handoff_records as fixture
from tests.state.test_handoff_file import change_creation_time


@unittest.skipUnless(os.name == "nt", "Windows 실제 파일 인계")
class HandoffFilesTests(unittest.TestCase):
    setUp = fixture.HandoffRecordTests.setUp
    tx = fixture.HandoffRecordTests.tx
    references = fixture.HandoffRecordTests.references
    inputs = fixture.HandoffRecordTests.inputs
    make_backup = fixture.HandoffRecordTests.make_backup
    record_tx = fixture.HandoffRecordTests.record_tx
    target_tx = fixture.HandoffRecordTests.target_tx
    observed = fixture.HandoffRecordTests.observed
    receive = fixture.HandoffRecordTests.receive
    release = fixture.HandoffRecordTests.release
    activate = fixture.HandoffRecordTests.activate

    def prepare(self, *, backup=False, active=True, content="현재 작업\n두 번째 줄\n"):
        if active:
            (self.state / "active.md").write_text(content, encoding="utf8")
        if backup:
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

    def copy(self):
        return handoff_files.copy_handoff_file_contents(self.db_path, db_id="db-a", handoff_id="handoff-a")

    def record(self):
        with self.target_tx() as db:
            return records.read_handoff_record(db, "handoff-a")

    def progress(self):
        value = self.record().copy_progress_json
        return json.loads(value) if value is not None else None

    def remember(self, path, identity, *, phase=None, file=None, target=True):
        with self.record_tx(target=target) as db:
            return record_copy_progress(db, self.prepared, path=path, identity=identity, phase=phase, file=file)

    def rejected(self, reason=None):
        before = {p: p.read_bytes() for root in (self.state, self.target_root) for p in root.rglob("*") if p.is_file()}
        with self.assertRaises(Problem) as caught:
            self.copy()
        if reason is not None:
            self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(before, {p: p.read_bytes() for root in (self.state, self.target_root) for p in root.rglob("*") if p.is_file()})

    def test_copies_nested_backup_and_active_with_frozen_source_and_exact_content(self):
        self.prepare(backup=True)
        original = self.db_path.read_bytes()
        copied = self.copy()
        self.assertEqual(self.db_path.read_bytes(), original)
        self.assertEqual({v.path for v in copied}, {v.path for v in self.inventory.files})
        for item in copied:
            self.assertEqual((self.state / item.path).read_bytes(), (self.target_root / item.path).read_bytes())
        self.assertEqual({e["phase"] for e in self.progress()["files"]}, {"verified"})
        self.assertEqual(self.record().phase, records.HandoffPhase.PREPARED)
        with self.assertRaises(Problem) as caught, self.target_tx(write=True):
            self.fail("copy must not activate")
        self.assertEqual(caught.exception.reason, "handoff_pending")

    def test_reuses_verified_copies_without_copying_or_database_writes(self):
        self.prepare(backup=True)
        expected = self.copy()
        before = self.target_path.read_bytes()
        with patch.object(handoff_files.files, "copy_verified_file", side_effect=AssertionError("copy again")):
            self.assertEqual(self.copy(), expected)
        self.assertEqual(self.target_path.read_bytes(), before)

    def test_missing_active_remains_absent_and_no_file_is_invented(self):
        self.prepare(active=False)
        self.assertEqual(self.copy(), ())
        self.assertFalse((self.target_root / "active.md").exists())
        self.assertEqual(self.record().phase, records.HandoffPhase.PREPARED)

    def test_source_empty_file_is_valid_after_recorded_creation(self):
        self.prepare(content="")
        self.assertEqual(self.copy()[0].file.size, 0)
        self.assertEqual(self.progress()["files"][0]["phase"], "verified")

    def test_created_complete_file_recovers_missing_verification(self):
        self.prepare()
        actual = files.copy_verified_file(self.state / "active.md", self.target_root / "active.md",
            expected=self.inventory.files[0].file,
            on_created=lambda empty: self.remember("active.md", empty.identity, phase=CopyPhase.CREATED))
        self.assertEqual(self.progress()["files"][0]["phase"], "created")
        with patch.object(handoff_files.files, "copy_verified_file", side_effect=AssertionError("copy again")):
            self.assertEqual(self.copy()[0].file, actual)
        self.assertEqual(self.progress()["files"][0]["phase"], "verified")

    def test_partial_owned_copy_is_preserved_not_rewritten(self):
        self.prepare()
        with files.candidate_file(self.target_root / "active.md") as stream:
            observation, _ = files._observe_stream(stream, self.target_root / "active.md")
            self.remember("active.md", observation.identity, phase=CopyPhase.CREATED)
            stream.write(b"partial")
        self.rejected("handoff_copy_mismatch")

    def test_unregistered_existing_file_is_not_adopted_even_when_bytes_match(self):
        self.prepare()
        (self.target_root / "active.md").write_bytes((self.state / "active.md").read_bytes())
        self.rejected("handoff_unregistered_entry")

    def test_unknown_target_entries_are_not_silently_skipped(self):
        self.prepare()
        (self.target_root / "unexpected").mkdir()
        (self.target_root / "unexpected" / "note.md").write_text("user data")
        self.rejected("handoff_unregistered_entry")

    def test_late_source_entry_blocks_before_target_creation(self):
        self.prepare()
        (self.state / "unregistered.md").write_text("user data")
        self.rejected("handoff_unregistered_entry")

    def test_changed_source_content_blocks_before_copy(self):
        self.prepare()
        (self.state / "active.md").write_text("changed")
        self.rejected("handoff_copy_mismatch")

    def test_source_identity_change_is_not_accepted(self):
        self.prepare()
        change_creation_time(self.state / "active.md")
        self.rejected("handoff_copy_conflict")

    def test_missing_recorded_target_is_not_recreated(self):
        self.prepare()
        self.copy()
        (self.target_root / "active.md").rename(self.state.parent / "preserved.md")
        self.rejected("handoff_file_missing")

    def test_replaced_target_is_not_adopted(self):
        self.prepare()
        self.copy()
        change_creation_time(self.target_root / "active.md")
        self.rejected("handoff_copy_conflict")

    def test_hardlinked_target_is_not_adopted(self):
        self.prepare()
        self.copy()
        os.link(self.target_root / "active.md", self.state.parent / "alias.md")
        self.rejected("unsupported_file")

    def test_missing_created_directory_is_not_recreated(self):
        self.prepare(backup=True)
        self.copy()
        relative = self.progress()["directories"][0]["path"]
        (self.target_root / relative).rename(self.state.parent / "preserved directory")
        self.rejected("handoff_file_missing")

    def test_received_copy_does_not_go_back_to_copying(self):
        self.prepare()
        self.copied = self.copy()
        self.receive()
        self.rejected("handoff_wrong_phase")

    def test_complete_progress_stays_consistent_through_existing_lifecycle(self):
        self.prepare(backup=True)
        self.copied = self.copy()
        received = self.receive()
        released = self.release(received)
        active = self.activate(released)
        self.assertEqual(active.copy_progress_json, received.copy_progress_json)
        self.assertIsNone(released.copy_progress_json)
        with self.target_tx(write=True):
            pass

    def test_incomplete_progress_cannot_be_received(self):
        self.prepare()
        files.copy_verified_file(self.state / "active.md", self.target_root / "active.md", expected=self.inventory.files[0].file,
            on_created=lambda empty: self.remember("active.md", empty.identity, phase=CopyPhase.CREATED))
        self.copied = self.observed(self.target_root)
        with self.assertRaises(Problem) as caught:
            self.receive()
        self.assertEqual(caught.exception.reason, "handoff_copy_incomplete")
        self.assertIsNone(self.record().receipt_json)

    def test_source_cannot_store_target_creation(self):
        self.prepare()
        with self.assertRaises(Problem):
            self.remember("active.md", "new-file", phase=CopyPhase.CREATED, target=False)

    def test_unknown_absent_or_outside_paths_cannot_be_recorded(self):
        self.prepare(active=False)
        for path in ("unknown.md", "active.md", "../outside", "state.db", "STATE.DB", "C:/outside"):
            with self.subTest(path=path), self.assertRaises(Problem):
                self.remember(path, "new-file", phase=CopyPhase.CREATED)
        self.assertIsNone(self.progress())

    def test_verified_requires_prior_creation_and_matching_body(self):
        self.prepare()
        with self.assertRaises(Problem):
            self.remember("active.md", "new-file", phase=CopyPhase.VERIFIED, file=self.inventory.files[0].file)
        self.remember("active.md", "new-file", phase=CopyPhase.CREATED)
        with self.assertRaises(Problem):
            self.remember("active.md", "new-file", phase=CopyPhase.VERIFIED,
                          file=files.FileObservation("new-file", "0" * 64, 0, "new-file-id"))

    def test_creation_identity_and_verified_phase_cannot_be_rewritten(self):
        self.prepare()
        self.copy()
        identity = self.progress()["files"][0]["identity"]
        for value in (identity, "different"):
            with self.subTest(identity=value), self.assertRaises(Problem):
                self.remember("active.md", value, phase=CopyPhase.CREATED)

    def test_nested_file_requires_recorded_parent(self):
        self.prepare(backup=True)
        path = next(item.path for item in self.inventory.files if "/" in item.path)
        with self.assertRaises(Problem):
            self.remember(path, "new-file", phase=CopyPhase.CREATED)

    def test_sql_preserves_progress_after_reception(self):
        self.prepare()
        self.copied = self.copy()
        self.receive()
        with closing(sqlite3.connect(self.target_path)) as db:
            for value in (None, '{}'):
                with self.subTest(value=value), self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE handoffs SET copy_progress_json=?", (value,))

    def test_corrupt_progress_is_rejected_without_repair(self):
        self.prepare()
        with closing(sqlite3.connect(self.target_path)) as db:
            db.execute("UPDATE handoffs SET copy_progress_json='{}'")
            db.commit()
        self.rejected("invalid_handoff_progress")

    def test_record_write_failure_leaves_owned_empty_file_and_no_body(self):
        self.prepare()
        with patch.object(handoff_files, "record_copy_progress", side_effect=RuntimeError("disk failure")):
            with self.assertRaises(RuntimeError):
                self.copy()
        self.assertEqual((self.target_root / "active.md").read_bytes(), b"")
        self.assertIsNone(self.progress())
        self.rejected("handoff_unregistered_entry")

    def test_process_exit_after_creation_preserves_partial_candidate(self):
        self.prepare()
        code = '''import os,sys
from contextlib import contextmanager
from pathlib import Path
from oneploom.state import handoff_files
original=handoff_files.handoff_transaction
@contextmanager
def stop(*args,**kwargs):
 with original(*args,**kwargs) as db:
  yield db
 os._exit(74)
handoff_files.handoff_transaction=stop
handoff_files.copy_handoff_file_contents(Path(sys.argv[1]),db_id="db-a",handoff_id="handoff-a")
'''
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.db_path)], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 74, result.stderr)
        self.assertEqual(self.progress()["files"][0]["phase"], "created")
        self.rejected("handoff_copy_mismatch")

    def test_process_exit_after_body_reuses_same_file(self):
        self.prepare()
        code = '''import os,sys
from pathlib import Path
from oneploom.state import handoff_files
original=handoff_files.files.copy_verified_file
def stop(*args,**kwargs):
 original(*args,**kwargs)
 os._exit(74)
handoff_files.files.copy_verified_file=stop
handoff_files.copy_handoff_file_contents(Path(sys.argv[1]),db_id="db-a",handoff_id="handoff-a")
'''
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.db_path)], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 74, result.stderr)
        original = files.observe_file(self.target_root / "active.md")
        self.assertEqual(self.progress()["files"][0]["phase"], "created")
        self.assertEqual(self.copy()[0].file, original)
        self.assertEqual(self.progress()["files"][0]["phase"], "verified")

    def test_file_arriving_after_listing_is_not_overwritten(self):
        self.prepare()
        original = handoff_files.files.copy_verified_file
        def conflict(source, destination, **kwargs):
            destination.write_bytes(b"user file arrived")
            return original(source, destination, **kwargs)
        with patch.object(handoff_files.files, "copy_verified_file", conflict), self.assertRaises(Problem):
            self.copy()
        self.assertEqual((self.target_root / "active.md").read_bytes(), b"user file arrived")
        self.assertIsNone(self.progress())

    def test_source_changed_after_copy_does_not_report_completion(self):
        self.prepare()
        original = handoff_files.files.copy_verified_file
        def change(source, destination, **kwargs):
            result = original(source, destination, **kwargs)
            source.write_text("changed after body copy")
            return result
        with patch.object(handoff_files.files, "copy_verified_file", change), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "handoff_copy_mismatch")
        self.assertIsNone(self.record().receipt_json)
        self.assertEqual(self.progress()["files"][0]["phase"], "verified")

    def test_unregistered_file_arriving_after_copy_is_not_omitted(self):
        self.prepare()
        original = handoff_files.files.copy_verified_file
        def extra(source, destination, **kwargs):
            result = original(source, destination, **kwargs)
            (destination.parent / "unexpected.md").write_text("do not omit")
            return result
        with patch.object(handoff_files.files, "copy_verified_file", extra), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "handoff_unregistered_entry")
        self.assertIsNone(self.record().receipt_json)

    def test_progress_does_not_hide_changes_in_other_database_rows(self):
        self.prepare()
        self.copy()
        with closing(sqlite3.connect(self.target_path)) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('unexpected','task-a','maintenance','fixture','{}','{}','now')")
            db.commit()
        self.rejected("handoff_input_changed")

    def test_malformed_or_outside_progress_is_not_a_resume_instruction(self):
        self.prepare()
        invalid = [
            {"directories": [], "files": [{"path": "active.md", "identity": "file-a", "phase": "unknown"}]},
            {"directories": [], "files": [{"path": "../outside", "identity": "file-a", "phase": "created"}]},
            {"directories": [], "files": [{"path": "active.md", "identity": "", "phase": "created"}]},
            {"directories": [], "files": [{"path": "active.md", "identity": "file-a", "phase": "created"}]*2},
            {"directories": [{"path": "unknown", "identity": "dir-a"}], "files": []},
        ]
        for value in invalid:
            with self.subTest(value=value):
                with closing(sqlite3.connect(self.target_path)) as db:
                    db.execute("UPDATE handoffs SET copy_progress_json=?", (json.dumps(value, sort_keys=True, separators=(',', ':')),))
                    db.commit()
                self.rejected("invalid_handoff_progress")
