"""등록 목록과 실제 Windows 사본을 대조한다. 원래 프로젝트/WIKI는 열지 않는다."""

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff
from oneploom.state.backup import backup_database
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_handoff_file import change_creation_time
from tests.state.test_initialization import task_plan
from tests.state.test_manifest import encode, file_content, manifest_document


@unittest.skipUnless(os.name == "nt", "실제 Windows 백업 내부 사본 대조")
class BackupHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-backup-inventory-")
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve() / "상태 # 10%"
        self.state.mkdir()
        self.db_path = self.state / "state.db"
        initialize_database(self.db_path, db_id="db-a", task=task_plan())
        with self.tx(write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('handoff-a','task-a','plan-a','handoff',1,'{}','prepared','fixture','now')")

    def tx(self, *, write=False):
        return transaction(self.db_path, db_id="db-a", schema_version=SCHEMA_VERSION, write=write)

    def references(self):
        with self.tx() as db:
            return handoff.read_handoff_references(db, handoff_id="handoff-a")

    def observe(self, references=None):
        return handoff.observe_handoff_backups(self.state, references or self.references())

    def make_backup(self, identifier="backup-a", change=None, *, root_manifest=False):
        attempt = identifier + "-attempt"
        plan = identifier + "-plan"
        with self.tx(write=True) as db:
            sequence = db.execute("SELECT max(sequence)+1 FROM attempts").fetchone()[0]
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES(?,'task-a','maintenance','fixture','{}','{}','now')", (plan,))
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at,ended_at) "
                       "VALUES(?,'task-a',?,'backup',?,'{}','ended','fixture','now','later')", (attempt, plan, sequence))
        folder = self.state if root_manifest else self.state / "backups" / identifier
        folder.mkdir(parents=True, exist_ok=True)
        snapshot = folder / "snapshot.db"
        backup_database(self.db_path, snapshot, db_id="db-a")
        (folder / "files").mkdir()
        (folder / "files/log").write_bytes(b"copy")
        value = manifest_document() | {"id": identifier, "attempt_id": attempt}
        value["database"] = file_content("snapshot.db", snapshot.read_bytes())
        if change:
            change(value, folder)
        body = encode(value)
        manifest = folder / "manifest.json"
        manifest.write_bytes(body)
        relative = manifest.relative_to(self.state).as_posix()
        with self.tx(write=True) as db:
            db.execute("INSERT INTO backups VALUES(?,?,?,?, 'later')",
                       (identifier, attempt, relative, hashlib.sha256(body).hexdigest()))
        return folder, value

    def test_database_and_file_copies_match_and_originals_remain_unchanged(self):
        folder, value = self.make_backup()
        originals = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        references = self.references()
        result = self.observe(references)
        self.assertEqual(len(result), 1)
        backup = result[0]
        self.assertEqual(backup.manifest.body, encode(value))
        self.assertEqual([p.path for p in backup.files], ["backups/backup-a/snapshot.db", "backups/backup-a/files/log"])
        self.assertEqual(backup.files[0].file.sha256, value["database"]["sha256"])
        self.assertEqual(backup.files[1].file.size, 4)
        self.assertEqual(self.references(), references)
        self.assertEqual({p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}, originals)

    def test_empty_registration_does_not_scan_or_adopt_a_manifest(self):
        (self.state / "unknown.json").write_text("not a backup", encoding="utf8")
        with patch.object(handoff, "read_observed_file", side_effect=AssertionError("must not read")):
            self.assertEqual(self.observe(), ())

    def test_source_paths_and_absence_are_metadata_not_current_access(self):
        def change(value, folder):
            value["files"][0].update(root="wiki", original_path="private/note.md")
            value["files"].append({"role": "active", "root": "state", "original_path": "active.md",
                                   "presence": "absent", "reason": "not created"})
            value["excluded"] = [{"root": "code", "reason": "selected scope"}]
            value["unresolved"] = [{"reason": "previous inspection incomplete"}]
        self.make_backup(change=change)
        with patch.object(handoff, "observe_handoff_file", wraps=handoff.observe_handoff_file) as observe:
            result = self.observe()
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(result[0].manifest.files[0].root, "wiki")
        self.assertEqual(result[0].manifest.files[1].presence, "absent")
        self.assertFalse((self.state / "active.md").exists())

    def test_duplicate_members_read_once_but_keep_each_reference(self):
        def change(value, folder):
            value["files"].append(value["files"][0] | {"artifact_id": "other", "path": "files\\log"})
        self.make_backup(change=change)
        with patch.object(handoff, "observe_handoff_file", wraps=handoff.observe_handoff_file) as observe:
            result = self.observe()
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(len(result[0].files), 3)
        self.assertEqual(result[0].files[1], result[0].files[2])
        self.assertEqual(len(result[0].manifest.files), 2)

    def test_case_aliases_remain_in_manifest_and_are_checked_as_real_paths(self):
        def change(value, folder):
            value["files"].append(value["files"][0] | {"artifact_id": "other", "path": "FILES/LOG"})
        self.make_backup(change=change)
        result = self.observe()[0]
        self.assertEqual(result.files[1].file, result.files[2].file)
        self.assertNotEqual(result.files[1].path, result.files[2].path)

    def test_same_file_changed_between_alias_reads_is_not_merged(self):
        def change(value, folder):
            value["files"].append(value["files"][0] | file_content("FILES/LOG", b"next"))
        folder, _ = self.make_backup(change=change)
        original = handoff.observe_handoff_file
        def read(root, path):
            observed = original(root, path)
            if path.endswith("files/log"):
                (folder / "files/log").write_bytes(b"next")
            return observed
        with patch.object(handoff, "observe_handoff_file", side_effect=read), self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "state_identity_changed")

    def test_snapshot_and_manifest_metadata_are_not_modified_or_reinterpreted(self):
        folder, _ = self.make_backup()
        before = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        # 사본 안의 source 필드는 과거 근거다. 과거 DB를 현재 운영 DB처럼 연결하지 않는다.
        refs = self.references()
        with patch.object(sqlite3, "connect", side_effect=AssertionError("no database open")):
            self.observe(refs)
        self.assertEqual({path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}, before)

    def test_missing_final_copy_fails_and_rerun_reads_current_files(self):
        folder, value = self.make_backup()
        path = folder / "files/log"
        path.unlink()
        with self.assertRaises(Problem):
            self.observe()
        path.write_bytes(b"copy")
        self.assertEqual(len(self.observe()[0].files), 2)

    def test_changed_manifest_is_not_parsed_as_registered_version(self):
        folder, _ = self.make_backup()
        (folder / "manifest.json").write_bytes(b"replacement")
        with patch.object(handoff, "parse_backup_manifest", side_effect=AssertionError("must not parse")):
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "handoff_content_mismatch")

    def test_changed_snapshot_or_member_never_returns_partial_success(self):
        folder, _ = self.make_backup()
        for name in ("snapshot.db", "files/log"):
            path = folder / name
            body = path.read_bytes()
            path.write_bytes(b"changed")
            with self.assertRaises(Problem) as caught:
                self.observe()
            self.assertEqual(caught.exception.reason, "handoff_content_mismatch")
            path.write_bytes(body)
        self.assertEqual(len(self.observe()), 1)

    def test_correct_hash_with_wrong_recorded_size_is_rejected(self):
        self.make_backup(change=lambda value, folder: value["files"][0].update(size=99))
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "handoff_content_mismatch")

    def test_manifest_id_and_attempt_must_match_database_registration(self):
        for field in ("id", "attempt_id"):
            identifier = field + "-backup"
            self.make_backup(identifier, lambda value, folder: value.update({field: "other"}))
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "handoff_reference_conflict")

    def test_manifest_cannot_list_itself_even_through_case_alias(self):
        self.make_backup(change=lambda value, folder: value["database"].update(path="MANIFEST.JSON"))
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "invalid_backup_manifest")

    def test_current_database_is_not_read_as_a_backup_copy(self):
        self.make_backup(root_manifest=True, change=lambda value, folder: value["database"].update(path="state.db"))
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "invalid_handoff_file")

    def test_invalid_member_path_is_rejected_before_any_member_access(self):
        self.make_backup(change=lambda value, folder: value["files"][0].update(path="../outside"))
        with patch.object(handoff, "observe_handoff_file", side_effect=AssertionError("must not read")):
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "invalid_backup_manifest")

    def test_unlisted_files_and_nested_manifests_are_not_traversed(self):
        def change(value, folder):
            body = b'{"files": ["../../outside"]}'
            (folder / "files/nested.json").write_bytes(body)
            value["files"].append(value["files"][0] | file_content("files/nested.json", body))
            (folder / "unregistered.txt").write_bytes(b"not selected")
        folder, _ = self.make_backup(change=change)
        result = self.observe()
        self.assertEqual(len(result[0].files), 3)
        self.assertEqual((folder / "unregistered.txt").read_bytes(), b"not selected")

    def test_read_failure_and_interrupt_release_handles_without_db_changes(self):
        folder, _ = self.make_backup()
        before = self.db_path.read_bytes()
        original = handoff.observe_handoff_file
        for error in (OSError("injected"), KeyboardInterrupt()):
            def fail(root, path):
                if path.endswith("files/log"):
                    raise error
                return original(root, path)
            with patch.object(handoff, "observe_handoff_file", side_effect=fail), self.assertRaises(type(error)):
                self.observe()
            self.assertEqual(self.db_path.read_bytes(), before)
            (folder / "files/log").write_bytes(b"copy")
        self.assertEqual(len(self.observe()), 1)

    def test_root_change_during_last_member_is_detected(self):
        self.make_backup()
        original = handoff.observe_handoff_file
        def change(root, path):
            result = original(root, path)
            if path.endswith("files/log"):
                change_creation_time(self.state)
            return result
        with patch.object(handoff, "observe_handoff_file", side_effect=change), self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "state_identity_changed")

    def test_open_snapshot_is_not_read_through_a_writing_connection(self):
        folder, _ = self.make_backup()
        db = sqlite3.connect(folder / "snapshot.db")
        try:
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(Problem):
                self.observe()
        finally:
            db.close()
        self.assertEqual(len(self.observe()), 1)

    def test_hard_link_copy_is_rejected_and_other_name_preserved(self):
        folder, _ = self.make_backup()
        os.link(folder / "files/log", self.state / "alias")
        with self.assertRaises(Problem):
            self.observe()
        self.assertEqual((self.state / "alias").read_bytes(), b"copy")

    def test_later_bad_backup_does_not_return_earlier_success(self):
        self.make_backup("a")
        folder, _ = self.make_backup("z")
        (folder / "files/log").unlink()
        with self.assertRaises(Problem):
            self.observe()

    def test_database_change_after_reference_read_requires_later_revalidation(self):
        self.make_backup()
        refs = self.references()
        self.make_backup("later")
        result = self.observe(refs)
        self.assertEqual(len(result), 1)
        self.assertNotEqual(refs.database_sha256, self.references().database_sha256)
        self.assertEqual(len(self.observe()), 2)

    def test_invalid_database_registration_is_rejected_before_io(self):
        self.make_backup()
        refs = self.references()
        for key, value in (("id", None), ("attempt_id", b"blob"), ("manifest_sha256", "bad"), ("manifest_path", b"blob")):
            rows = tuple(dict(row) | {key: value} for row in refs.records["backups"])
            modified = replace(refs, records=MappingProxyType(dict(refs.records) | {"backups": rows}))
            with patch.object(handoff, "read_observed_file", side_effect=AssertionError("must not read")):
                with self.assertRaises(Problem):
                    self.observe(modified)

    def test_invalid_request_is_not_defaulted_to_a_current_directory(self):
        refs = self.references()
        for root, value in ((str(self.state), refs), (self.state, None)):
            with self.assertRaises(Problem) as caught:
                handoff.observe_handoff_backups(root, value)
            self.assertEqual(caught.exception.reason, "invalid_handoff_request")

    def test_observed_content_is_from_same_handle_and_matches_the_digest(self):
        path = self.state / "metadata.json"
        body = b"\xef\xbb\xbf" + "한글\r\n".encode() + b"\0\xff"
        path.write_bytes(body)
        observation, actual = files.read_observed_file(path)
        self.assertEqual(actual, body)
        self.assertEqual(observation.sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(observation.size, len(body))
        self.assertEqual(files.observe_file(path), observation)

    def test_second_read_mismatch_and_io_error_never_return_observed_content(self):
        path = self.state / "metadata"
        path.write_bytes(b"original")
        for digest, size in ((hashlib.sha256(b"anything").hexdigest(), 8), (hashlib.sha256(b"original").hexdigest(), 7)):
            with patch.object(files, "_hash_content", return_value=(digest, size)), self.assertRaises(Problem) as caught:
                files.read_observed_file(path)
            self.assertEqual(caught.exception.reason, "file_changed")
        with patch.object(files, "_hash_content", side_effect=OSError("injected")), self.assertRaises(Problem) as caught:
            files.read_observed_file(path)
        self.assertEqual(caught.exception.reason, "file_read_failed")
        path.write_bytes(b"still writable")


if __name__ == "__main__":
    unittest.main()
