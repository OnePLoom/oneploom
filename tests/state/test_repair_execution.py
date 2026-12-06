"""실제 Windows 파일/DB 복구와 관측 사이 중단을 대조한다."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff, inventory, repair_execution as execution, repair_records as records
from oneploom.state.handoff_manifest import build_file_manifest
from tests.state import test_repair_records as fixture
from tests.state import test_repair as assessment_fixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 백업 복구 실행")
class BackupRecoveryExecutionTests(unittest.TestCase):
    setUp = fixture.BackupRepairRecordTests.setUp
    tx = fixture.BackupRepairRecordTests.tx
    references = fixture.BackupRepairRecordTests.references
    make_backup = fixture.BackupRepairRecordTests.make_backup
    missing_with_source = fixture.BackupRepairRecordTests.missing_with_source
    assess = fixture.BackupRepairRecordTests.assess
    prepare = fixture.BackupRepairRecordTests.prepare
    claimed = assessment_fixture.BackupRecoveryTests.claimed

    def recovery(self):
        return execution.BackupRecovery(self.state, db_id="db-a", attempt_id="repair-attempt")

    def candidates(self):
        with self.tx() as db:
            return records.read_repair_candidates(db, "repair-attempt")

    def target(self):
        return self.state / "backups/backup-a/files/log"

    def source(self):
        return self.state / "backups/backup-b/files/log"

    def partial_copy(self, source, destination, *, expected, on_created):
        # 파일/DB는 실제이며, 복사 중단 위치만 주입한다.
        destination.write_bytes(b"")
        on_created(files.observe_file(destination))
        destination.write_bytes(b"co")
        raise KeyboardInterrupt("복사 중단 주입")

    def test_full_recovery_preserves_source_manifests_and_database_identity(self):
        self.prepare()
        manifests = {p: p.read_bytes() for p in self.state.rglob("manifest.json")}
        source = files.observe_file(self.source())
        result = self.recovery().run()
        self.assertEqual(self.target().read_bytes(), b"copy")
        self.assertEqual(files.observe_file(self.source()), source)
        self.assertEqual({p: p.read_bytes() for p in manifests}, manifests)
        self.assertEqual(files.observe_file(self.target()), result)
        self.assertFalse(self.state.joinpath(*Path(self.candidates()[0].path).parts).exists())
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT db_id FROM metadata").fetchone(), ("db-a",))
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE id='repair-attempt'").fetchone(), ("ended",))
            self.assertEqual(db.execute("SELECT count(*) FROM resource_holds WHERE released_at IS NULL").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_repeating_completed_attempt_only_rechecks_without_copy_or_new_records(self):
        self.prepare()
        first = self.recovery().run()
        before = self.db_path.read_bytes()
        with patch.object(execution, "copy_verified_file", side_effect=AssertionError("no second copy")):
            self.assertEqual(self.recovery().run(), first)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_same_content_or_empty_existing_target_is_preserved(self):
        self.prepare()
        for body in (b"", b"copy", b"user"):
            with self.subTest(body=body):
                self.target().write_bytes(body)
                with self.assertRaises(Problem) as caught:
                    self.recovery().run()
                self.assertEqual(caught.exception.reason, "repair_target_exists")
                self.assertEqual(self.target().read_bytes(), body)
                self.assertFalse(self.candidates())

    def test_interrupt_after_path_preparation_reuses_that_empty_reservation(self):
        self.prepare()
        with patch.object(execution, "copy_verified_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        candidate, = self.candidates()
        self.assertIsNone(candidate.phase)
        self.recovery().run()
        self.assertEqual(self.candidates()[0].id, candidate.id)

    def test_file_created_without_observation_is_not_adopted(self):
        self.prepare()
        with patch.object(execution, "record_repair_observation", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        candidate, = self.candidates()
        path = self.state / candidate.path
        self.assertEqual(path.read_bytes(), b"")
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_candidate_unowned")
        self.assertEqual(path.read_bytes(), b"")
        self.assertFalse(self.target().exists())

    def test_partial_candidate_is_retained_and_new_copy_finishes(self):
        self.prepare()
        with patch.object(execution, "copy_verified_file", side_effect=self.partial_copy), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        old, = self.candidates()
        self.recovery().run()
        candidates = self.candidates()
        self.assertEqual([c.phase for c in candidates], [records.RepairPhase.RETAINED, records.RepairPhase.PLACED])
        self.assertEqual((self.state / old.path).read_bytes(), b"co")
        self.assertEqual(self.target().read_bytes(), b"copy")

    def inventory(self):
        refs = self.references()
        return inventory.observe_handoff_inventory(
            self.state, handoff.observe_registered_handoff_files(self.state, refs),
            handoff.observe_handoff_backups(self.state, refs))

    def test_handoff_includes_retained_candidate_without_treating_it_as_backup_content(self):
        self.prepare()
        with patch.object(execution, "copy_verified_file", side_effect=self.partial_copy), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        old, = self.candidates()
        self.recovery().run()
        result = self.inventory()
        paths = {item.path for item in result.files}
        self.assertIn(old.path, paths)
        entry, = [item for item in build_file_manifest(result) if item["path"] == old.path]
        self.assertEqual(entry["refs"], [{"kind": "repair_candidate", "id": old.id}])
        self.assertIn("backups/backup-a/files/log", paths)
        self.assertEqual((self.state / old.path).read_bytes(), b"co")
        self.assertEqual(self.target().read_bytes(), b"copy")

    def test_handoff_rejects_unfinished_repair_even_when_target_was_placed(self):
        self.prepare()
        with patch.object(execution, "finish_backup_repair", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        with self.assertRaises(Problem) as caught:
            self.inventory()
        self.assertEqual(caught.exception.reason, "handoff_pending_repair")

    def test_handoff_does_not_omit_changed_retained_candidate(self):
        self.prepare()
        with patch.object(execution, "copy_verified_file", side_effect=self.partial_copy), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        self.recovery().run()
        (self.state / self.candidates()[0].path).write_bytes(b"changed")
        with self.assertRaises(Problem) as caught:
            self.inventory()
        self.assertEqual(caught.exception.reason, "handoff_content_mismatch")

    def test_copy_finished_before_verified_record_can_resume_without_source(self):
        self.prepare()
        original = execution.record_repair_observation

        def stop(db, **kwargs):
            if kwargs["phase"] is records.RepairPhase.VERIFIED:
                raise KeyboardInterrupt
            return original(db, **kwargs)

        with patch.object(execution, "record_repair_observation", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        self.source().unlink()  # 시험 원본 사본만 유실시킨다.
        with patch.object(execution, "copy_verified_file", side_effect=AssertionError("must use verified candidate")):
            self.recovery().run()
        self.assertEqual(self.target().read_bytes(), b"copy")

    def test_after_rename_before_record_is_recognized_without_second_copy(self):
        self.prepare()
        place = execution.place_verified_file

        def stop(*args, **kwargs):
            place(*args, **kwargs)
            from tests.state.test_handoff_file import change_creation_time
            change_creation_time(self.target())
            raise KeyboardInterrupt

        with patch.object(execution, "place_verified_file", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        self.assertEqual(self.candidates()[0].phase, records.RepairPhase.VERIFIED)
        with patch.object(execution, "copy_verified_file", side_effect=AssertionError("no second copy")):
            self.recovery().run()

    def test_pending_placement_rejects_another_file_with_the_same_content(self):
        self.prepare()
        with patch.object(execution.BackupRecovery, "_finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        kept = self.target().with_suffix(".kept")
        self.target().rename(kept)
        shutil.copyfile(kept, self.target())
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_target_exists")
        self.assertEqual(self.target().read_bytes(), b"copy")
        self.assertEqual(kept.read_bytes(), b"copy")

    def test_recorded_placement_does_not_ignore_later_creation_time_changes(self):
        self.prepare()
        self.recovery().run()
        from tests.state.test_handoff_file import change_creation_time
        change_creation_time(self.target())
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_target_exists")
        self.assertEqual(self.target().read_bytes(), b"copy")

    def test_after_placement_record_before_finish_releases_holds_on_resume(self):
        self.prepare()
        with patch.object(execution, "finish_backup_repair", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        self.assertEqual(self.candidates()[0].phase, records.RepairPhase.PLACED)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resource_holds WHERE released_at IS NULL").fetchone()[0], 2)
        self.recovery().run()

    def test_changed_candidate_identity_is_not_reused(self):
        self.prepare()
        with patch.object(execution, "copy_verified_file", side_effect=self.partial_copy), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        from tests.state.test_handoff_file import change_creation_time
        candidate, = self.candidates()
        change_creation_time(self.state / candidate.path)
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_candidate_changed")

    def test_changed_source_or_manifest_is_not_used(self):
        self.prepare()
        self.source().write_bytes(b"changed")
        with self.assertRaises(Problem):
            self.recovery().run()
        self.assertFalse(self.target().exists())
        (self.source().parent.parent / "manifest.json").write_bytes(b"changed")
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_input_changed")

    def test_cancelled_or_missing_hold_does_not_copy(self):
        self.prepare()
        with self.tx(write=True) as db:
            db.execute("UPDATE attempts SET cancel_requested_at='now',revision=revision+1 WHERE id='repair-attempt'")
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_not_runnable")
        self.assertFalse(self.candidates())

    def test_released_hold_rejects_pending_recovery(self):
        self.prepare()
        with self.tx(write=True) as db:
            db.execute("UPDATE resource_holds SET released_at='now',release_reason='fixture'")
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_hold_missing")
        self.assertFalse(self.candidates())

    def test_completed_result_deleted_or_changed_is_not_silently_repaired(self):
        self.prepare()
        self.recovery().run()
        self.target().write_bytes(b"user")
        with self.assertRaises(Problem):
            self.recovery().run()
        self.assertEqual(self.target().read_bytes(), b"user")
        self.target().unlink()
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_result_missing")

    def test_changed_retained_candidate_is_not_dropped(self):
        self.prepare()
        with patch.object(execution, "copy_verified_file", side_effect=self.partial_copy), self.assertRaises(KeyboardInterrupt):
            self.recovery().run()
        self.recovery().run()
        (self.state / self.candidates()[0].path).write_bytes(b"user")
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_candidate_changed")

    def test_current_cleanup_claim_blocks_even_when_backup_id_differs(self):
        self.prepare()
        current = self.claimed(path="runs/한글.log")
        with patch.object(execution, "read_handoff_references", return_value=current), self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_cleanup_claimed")
        self.assertFalse(self.candidates())

    def test_target_cannot_be_changed_while_completion_is_saved(self):
        self.prepare()
        finish = execution.finish_backup_repair

        def attempt_write(db, attempt):
            with self.assertRaises(OSError):
                self.target().write_bytes(b"user")
            finish(db, attempt)

        with patch.object(execution, "finish_backup_repair", side_effect=attempt_write):
            self.recovery().run()
        self.assertEqual(self.target().read_bytes(), b"copy")

    def test_other_database_identity_does_not_create_candidates(self):
        self.prepare()
        with self.assertRaises(Problem) as caught:
            execution.BackupRecovery(self.state, db_id="other", attempt_id="repair-attempt").run()
        self.assertEqual(caught.exception.reason, "state_mismatch")
        self.assertFalse(self.candidates())

    def test_database_change_between_observation_and_save_blocks_preparation(self):
        self.prepare()
        original = execution.validate_repair_sources
        sequence = 0

        def changed(*args):
            nonlocal sequence
            original(*args)
            sequence += 1
            with self.tx(write=True) as db:
                db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                           "VALUES(?,'task-a','maintenance','fixture','{}','{}','now')", ("other-" + str(sequence),))

        with patch.object(execution, "validate_repair_sources", side_effect=changed), self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "repair_input_changed")
        self.assertFalse(self.candidates())

    def freeze_handoff(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) "
                       "VALUES('handoff-a','prepared','{}','{}','{}',?)", ("0" * 64,))

    def test_frozen_handoff_does_not_allow_preparation_from_old_assessment(self):
        self.missing_with_source()
        assessment = self.assess()
        self.freeze_handoff()
        with self.assertRaises(Problem) as caught, self.tx(write=True) as db:
            records.prepare_backup_repair(db, assessment, assessment.replacements[0],
                                          task_id="task-a", plan_id="repair-plan", attempt_id="repair-attempt")
        self.assertEqual(caught.exception.reason, "handoff_pending")

    def test_pending_repair_does_not_write_after_handoff_freeze(self):
        self.prepare()
        self.freeze_handoff()
        with self.assertRaises(Problem) as caught:
            self.recovery().run()
        self.assertEqual(caught.exception.reason, "handoff_frozen")
        self.assertFalse(self.candidates())

    def test_handoff_frozen_between_load_and_save_is_rechecked(self):
        self.prepare()
        recovery = self.recovery()
        request, _, _, references = recovery._load()
        self.freeze_handoff()
        with self.assertRaises(Problem) as caught:
            recovery._save(request, references, lambda db: self.fail("must not write"))
        self.assertEqual(caught.exception.reason, "handoff_pending")

    def abrupt_exit(self, phase):
        self.prepare()
        script = '''
import os, sys
from pathlib import Path
from oneploom.state.repair_execution import BackupRecovery
from oneploom.state.database import transaction, SCHEMA_VERSION
from oneploom.state import repair_execution
from tests.state.test_handoff_file import change_creation_time
place = repair_execution.place_verified_file
def after_rename(*args, **kwargs):
    result = place(*args, **kwargs)
    if sys.argv[2] == 'renamed':
        change_creation_time(args[1])
        os._exit(73)
    return result
repair_execution.place_verified_file = after_rename
original = BackupRecovery._save
def save(self, *args):
    original(self, *args)
    with transaction(self.root / 'state.db', db_id=self.db_id, schema_version=SCHEMA_VERSION) as db:
        found = db.execute("SELECT 1 FROM repair_observations WHERE phase=?", (sys.argv[2],)).fetchone()
    if found:
        os._exit(73)
BackupRecovery._save = save
BackupRecovery(Path(sys.argv[1]), db_id='db-a', attempt_id='repair-attempt').run()
'''
        completed = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.state), phase],
                                   cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=30)
        self.assertEqual(completed.returncode, 73, completed.stderr.decode("utf8", errors="replace"))
        self.recovery().run()
        self.assertEqual(self.target().read_bytes(), b"copy")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE id='repair-attempt'").fetchone(), ("ended",))

    def test_process_exit_after_created_record(self):
        self.abrupt_exit("created")

    def test_process_exit_after_verified_record(self):
        self.abrupt_exit("verified")

    def test_process_exit_after_rename_before_record(self):
        self.abrupt_exit("renamed")

    def test_process_exit_after_placed_record(self):
        self.abrupt_exit("placed")


if __name__ == "__main__":
    unittest.main()
