"""실제 Windows 원본에서 목록 누락, 뒤늦은 변경과 알 수 없는 자료의 보존을 확인한다."""

from dataclasses import FrozenInstanceError, replace
import hashlib
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.state import handoff, inventory
from tests.state import test_handoff_backups as backup_fixtures
from tests.state.test_handoff_file import change_creation_time
from tests.test_file_rename import set_junction


@unittest.skipUnless(os.name == "nt", "실제 Windows 인계 폴더 대조")
class HandoffInventoryTests(unittest.TestCase):
    setUp = backup_fixtures.BackupHandoffTests.setUp
    tx = backup_fixtures.BackupHandoffTests.tx
    references = backup_fixtures.BackupHandoffTests.references
    make_backup = backup_fixtures.BackupHandoffTests.make_backup

    def inputs(self):
        refs = self.references()
        return (handoff.observe_registered_handoff_files(self.state, refs),
                handoff.observe_handoff_backups(self.state, refs))

    def observe(self, inputs=None):
        return inventory.observe_handoff_inventory(self.state, *(inputs or self.inputs()))

    def artifact(self, path="runs/log.txt", body=b"original\r\n\x00\xff", identifier="artifact-a"):
        target = self.state / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO artifacts VALUES(?, 'plan-a', NULL, 'candidate', 'state', ?, ?)",
                       (identifier, path, hashlib.sha256(body).hexdigest()))
        return target

    def assert_problem(self, reason, inputs=None):
        with self.assertRaises(Problem) as caught:
            self.observe(inputs)
        self.assertEqual(caught.exception.reason, reason)

    def test_initial_record_without_active_or_files_is_not_empty_active(self):
        before = self.db_path.read_bytes()
        result = self.observe()
        self.assertEqual(result.files, ())
        self.assertEqual(result.directories, ())
        self.assertIsNone(result.active)
        self.assertEqual(result.database_entries, ("state.db",))
        self.assertFalse((self.state / "active.md").exists())
        self.assertEqual(self.db_path.read_bytes(), before)
        with self.assertRaises(FrozenInstanceError):
            result.active = None

    def test_artifacts_backup_copies_and_active_are_preserved(self):
        self.artifact()
        self.make_backup()
        active = self.state / "active.md"
        active.write_bytes(b"\xef\xbb\xbfcurrent\r\n\xff")
        before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        result = self.observe()
        self.assertEqual([f.path for f in result.files], ["active.md", "backups/backup-a/files/log",
                         "backups/backup-a/manifest.json", "backups/backup-a/snapshot.db", "runs/log.txt"])
        self.assertEqual(result.directories, ("backups", "backups/backup-a", "backups/backup-a/files", "runs"))
        self.assertEqual(result.active.file.sha256, hashlib.sha256(active.read_bytes()).hexdigest())
        self.assertEqual({p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}, before)

    def test_database_and_sidecar_bodies_are_not_opened_as_general_files(self):
        # DB 조회를 마친 상태를 사용한다. 합성 sidecar를 SQLite로 열지 않는다.
        inputs = self.inputs()
        for suffix in ("-journal", "-wal", "-shm"):
            (self.state / ("state.db" + suffix)).write_bytes(b"synthetic sidecar")
        with patch.object(inventory, "observe_handoff_file", side_effect=AssertionError("not general files")):
            result = self.observe(inputs)
        self.assertEqual(result.database_entries, ("state.db", "state.db-journal", "state.db-shm", "state.db-wal"))

    def test_unknown_file_is_preserved_without_reading_its_body(self):
        inputs = self.inputs()
        path = self.state / "private.txt"
        path.write_bytes(b"must remain private")
        with patch.object(inventory, "observe_handoff_file", side_effect=AssertionError("no body read")):
            self.assert_problem("handoff_unregistered_entry", inputs)
        self.assertEqual(path.read_bytes(), b"must remain private")

    def test_unknown_empty_directory_is_not_silently_omitted(self):
        (self.state / "unexpected").mkdir()
        self.assert_problem("handoff_unregistered_entry")
        self.assertTrue((self.state / "unexpected").is_dir())

    def test_unknown_directory_is_not_descended(self):
        folder = self.state / "unknown"
        folder.mkdir()
        (folder / "nested").mkdir()
        real = inventory.os.scandir
        def scan(path):
            self.assertNotEqual(Path(path), folder)
            return real(path)
        with patch.object(inventory.os, "scandir", side_effect=scan):
            self.assert_problem("handoff_unregistered_entry")

    def test_unlisted_file_under_known_backup_directory_still_blocks(self):
        folder, _ = self.make_backup()
        (folder / "unexpected.txt").write_bytes(b"keep")
        self.assert_problem("handoff_unregistered_entry")
        self.assertEqual((folder / "unexpected.txt").read_bytes(), b"keep")

    def test_known_file_deleted_after_observation_is_not_accepted_as_cleanup(self):
        path = self.artifact()
        inputs = self.inputs()
        path.unlink()
        self.assert_problem("handoff_file_missing", inputs)
        self.assertFalse(path.exists())

    def test_file_changed_after_observation_requires_new_observation(self):
        path = self.artifact()
        inputs = self.inputs()
        path.write_bytes(b"changed")
        self.assert_problem("handoff_content_mismatch", inputs)
        self.assertEqual(path.read_bytes(), b"changed")

    def test_file_replaced_with_same_bytes_has_different_identity(self):
        path = self.artifact()
        inputs = self.inputs()
        original = path.read_bytes()
        path.unlink()
        path.write_bytes(original)
        change_creation_time(path)
        self.assert_problem("handoff_content_mismatch", inputs)

    def test_case_and_separator_aliases_do_not_duplicate_physical_file(self):
        path = self.artifact("Runs/Log.txt")
        with self.tx(write=True) as db:
            db.execute("INSERT INTO artifacts VALUES('alias', 'plan-a', NULL, 'candidate', 'state', ?, ?)",
                       ("runs\\log.TXT", hashlib.sha256(path.read_bytes()).hexdigest()))
        result = self.observe()
        self.assertEqual([item.path for item in result.files], ["Runs/Log.txt"])
        self.assertEqual(result.registered.files[0].artifact_ids, ("alias", "artifact-a"))
        self.assertEqual(len(result.registered.files[0].observations), 2)

    def test_identical_body_at_different_paths_remains_two_files(self):
        self.artifact("runs/a", b"same", "a")
        self.artifact("runs/b", b"same", "b")
        result = self.observe()
        self.assertEqual([item.path for item in result.files], ["runs/a", "runs/b"])
        self.assertNotEqual(result.files[0].file.identity, result.files[1].file.identity)

    def test_active_registered_as_artifact_is_read_once_in_result(self):
        self.artifact("active.md")
        result = self.observe()
        self.assertEqual(len(result.files), 1)
        self.assertEqual(result.active, result.files[0])

    def test_active_appearing_after_listing_is_detected(self):
        inputs = self.inputs()
        real = inventory._entries
        calls = 0
        def entries(path):
            nonlocal calls
            result = real(path)
            calls += 1
            if calls == 1:
                (self.state / "active.md").write_bytes(b"new")
            return result
        with patch.object(inventory, "_entries", side_effect=entries):
            self.assert_problem("state_identity_changed", inputs)
        self.assertEqual((self.state / "active.md").read_bytes(), b"new")

    def test_previous_file_mutation_while_reading_later_file_is_detected(self):
        path = self.artifact("runs/a", b"first", "a")
        self.artifact("runs/b", b"later", "b")
        inputs = self.inputs()
        real = inventory.observe_handoff_file
        changed = False
        def observe(root, relative):
            nonlocal changed
            result = real(root, relative)
            if relative == "runs/b" and not changed:
                path.write_bytes(b"changed")
                changed = True
            return result
        with patch.object(inventory, "observe_handoff_file", side_effect=observe):
            self.assert_problem("state_identity_changed", inputs)

    def test_directory_identity_change_is_detected(self):
        self.artifact()
        inputs = self.inputs()
        change_creation_time(self.state)
        self.assert_problem("state_identity_changed", inputs)

    def test_nested_directory_replacement_is_detected_on_final_recheck(self):
        self.artifact()
        inputs = self.inputs()
        real = inventory.observe_handoff_file
        calls = 0
        def observe(root, relative):
            nonlocal calls
            result = real(root, relative)
            calls += 1
            if calls == 2:
                change_creation_time(self.state / "runs")
            return result
        with patch.object(inventory, "observe_handoff_file", side_effect=observe):
            self.assert_problem("state_identity_changed", inputs)

    def test_listing_error_is_not_an_empty_directory(self):
        inputs = self.inputs()
        for error in (PermissionError("denied"), FileNotFoundError("gone"), OSError("io")):
            with self.subTest(error=type(error).__name__), patch.object(inventory.os, "scandir", side_effect=error):
                self.assert_problem("handoff_listing_failed", inputs)
        self.assertIsNone(self.observe(inputs).active)

    def test_listing_interrupt_releases_protection_and_allows_retry(self):
        inputs = self.inputs()
        with patch.object(inventory.os, "scandir", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.observe(inputs)
        renamed = self.state.with_name("renamed")
        self.state.rename(renamed)
        renamed.rename(self.state)
        self.assertIsNone(self.observe(inputs).active)

    def test_known_file_read_interrupt_releases_protection(self):
        path = self.artifact()
        inputs = self.inputs()
        with patch.object(inventory, "observe_handoff_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.observe(inputs)
        path.write_bytes(path.read_bytes())
        self.assertEqual(len(self.observe().files), 1)

    def test_hard_link_is_not_treated_as_an_extra_ordinary_file(self):
        inputs = self.inputs()
        outside = self.state.parent / "outside"
        outside.write_bytes(b"protected")
        os.link(outside, self.state / "active.md")
        self.assert_problem("unsupported_file", inputs)
        self.assertEqual(outside.read_bytes(), b"protected")

    def test_junction_is_not_followed(self):
        inputs = self.inputs()
        outside = self.state.parent / "outside"
        outside.mkdir()
        (outside / "private").write_bytes(b"keep")
        link = self.state / "outside-link"
        link.mkdir()
        set_junction(link, outside)
        self.addCleanup(lambda: os.rmdir(link) if link.exists() else None)
        self.assert_problem("unsupported_file", inputs)
        self.assertEqual((outside / "private").read_bytes(), b"keep")

    def test_missing_database_is_not_a_valid_initial_record(self):
        inputs = self.inputs()
        self.db_path.unlink()
        self.assert_problem("handoff_database_missing", inputs)

    def test_incomplete_backup_observations_are_rejected_before_scan(self):
        self.make_backup()
        registered, backups = self.inputs()
        with patch.object(inventory.os, "scandir", side_effect=AssertionError("invalid inputs")):
            self.assert_problem("invalid_handoff_inventory", (registered, ()))
            self.assert_problem("invalid_handoff_inventory", (registered, backups + backups))

    def test_backup_from_another_database_revision_is_not_silently_combined(self):
        self.make_backup()
        registered, backups = self.inputs()
        other = replace(backups[0], manifest=replace(backups[0].manifest, attempt_id="other"))
        self.assert_problem("handoff_reference_conflict", (registered, (other,)))

    def test_observations_from_another_root_are_rejected(self):
        self.artifact()
        registered, backups = self.inputs()
        self.assert_problem("state_identity_changed", (replace(registered, root_identity="other"), backups))

    def test_original_code_and_wiki_references_are_not_walked(self):
        with self.tx(write=True) as db:
            for root in ("code", "wiki"):
                db.execute("INSERT INTO artifacts VALUES(?, 'plan-a', NULL, 'candidate', ?, 'absent.txt', ?)",
                           (root, root, hashlib.sha256(b"original").hexdigest()))
        result = self.observe()
        self.assertEqual(result.files, ())
        self.assertEqual(len(result.registered.references.records["artifacts"]), 2)

    def test_unknown_file_after_prior_failure_is_not_bypassed_by_retry(self):
        inputs = self.inputs()
        path = self.state / "unknown"
        path.write_bytes(b"keep")
        self.assert_problem("handoff_unregistered_entry", inputs)
        self.assert_problem("handoff_unregistered_entry", inputs)
        self.assertEqual(path.read_bytes(), b"keep")
