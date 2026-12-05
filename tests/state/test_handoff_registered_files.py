"""실제 DB 등록과 Windows 원문을 연결하며 누락/오래된 내용을 성공으로 숨기지 않는다."""

from dataclasses import FrozenInstanceError, replace
import hashlib
import os
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_handoff_file import change_creation_time
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows 등록 파일 대조")
class RegisteredHandoffFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-registered-files-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "상태 # 10%"
        self.state.mkdir()
        self.db_path = self.state / "state.db"
        initialize_database(self.db_path, db_id="registered-db", task=task_plan())
        with self.tx(write=True) as db:
            db.execute("INSERT INTO units VALUES('plan-a','unit-a','required','not_required','not_required','{}')")
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('handoff-a','task-a','plan-a','handoff',1,'{}','prepared','fixture','now')")

    def tx(self, *, write=False):
        return transaction(self.db_path, db_id="registered-db", schema_version=SCHEMA_VERSION, write=write)

    def references(self):
        with self.tx() as db:
            return handoff.read_handoff_references(db, handoff_id="handoff-a")

    def observe(self, references=None):
        return handoff.observe_registered_handoff_files(self.state, references or self.references())

    def write(self, path, body=b"original\x00\xff\r\n"):
        target = self.state / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        return hashlib.sha256(body).hexdigest()

    def artifact(self, identifier, path, digest, *, root="state", role="candidate"):
        with self.tx(write=True) as db:
            plan, attempt = "plan-a", None
            if role in ("before_image", "log", "report"):
                attempt = identifier + "-attempt"
                kind = "apply" if role == "before_image" else "verify"
                if kind == "verify":
                    plan = identifier + "-plan"
                    db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                               "VALUES(?,'task-a','verification','fixture','{}','{}','now')", (plan,))
                sequence = db.execute("SELECT max(sequence)+1 FROM attempts").fetchone()[0]
                db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,sequence,input_json,command_json,state,reason,created_at) "
                           "VALUES(?,'task-a',?,?,?,?,'{}',?,'prepared','fixture','now')",
                           (attempt, plan, kind, "unit-a" if kind == "apply" else None,
                            sequence, '{}' if kind == 'verify' else None))
            db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)", (identifier, plan, attempt, role, root, path, digest))

    def backup(self, identifier, path, digest):
        plan, attempt = identifier + "-plan", identifier + "-attempt"
        with self.tx(write=True) as db:
            sequence = db.execute("SELECT max(sequence)+1 FROM attempts").fetchone()[0]
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES(?,'task-a','maintenance','fixture','{}','{}','now')", (plan,))
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at,ended_at) "
                       "VALUES(?,'task-a',?,'backup',?,'{}','ended','fixture','now','later')", (attempt, plan, sequence))
            db.execute("INSERT INTO backups VALUES(?,?,?,?,'later')", (identifier, attempt, path, digest))

    def cleanup(self, identifier, path, digest, *, removed=False):
        assessment_hash = self.write("runs/recheck.json", b"assessment")
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('cleanup-plan','task-a','maintenance','fixture','{}','{}','now')")
            db.execute("INSERT INTO cleanup_plans VALUES('cleanup-plan',?,?,1)", ("a" * 64, "b" * 64))
            db.execute("INSERT INTO cleanup_items VALUES('cleanup-plan','item-a','state',?,'{}',?,10,?,NULL,'{}')",
                       (path, digest, identifier))
            db.execute("INSERT INTO cleanup_decisions VALUES('decision-a','cleanup-plan',NULL,?,?,'approved','{}','now')",
                       ("a" * 64, "b" * 64))
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('cleanup-a','task-a','cleanup-plan','cleanup',2,'{}','prepared','fixture','now')")
            db.execute("INSERT INTO artifacts VALUES('recheck','cleanup-plan','cleanup-a','assessment','state','runs/recheck.json',?)",
                       (assessment_hash,))
            db.execute("INSERT INTO cleanup_claims VALUES('cleanup-plan','item-a','decision-a','cleanup-a','recheck','now')")
            if removed:
                db.execute("INSERT INTO cleanup_observations VALUES('removed-a','cleanup-plan','item-a','cleanup-a',NULL,'removed','{}','later')")

    def test_registration_and_full_bytes_are_bound_to_unchanged_database(self):
        body = b"\xef\xbb\xbf" + "한글\r\n".encode() + b"\x00\xffend"
        digest = self.write("runs/log.txt", body)
        self.artifact("log", "runs/log.txt", digest, role="log")
        refs = self.references()
        before = self.db_path.read_bytes()
        result = self.observe(refs)
        self.assertIs(result.references, refs)
        self.assertEqual(result.root_identity, files.directory_identity(self.state))
        self.assertEqual(result.files[0].artifact_ids, ("log",))
        actual = result.files[0].observations[0]
        self.assertEqual((actual.path, actual.file.sha256, actual.file.size), ("runs/log.txt", digest, len(body)))
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual((self.state / "runs/log.txt").read_bytes(), body)
        self.assertEqual(self.references(), refs)

    def test_same_path_registrations_are_read_once_and_keep_all_ids(self):
        digest = self.write("runs/file")
        for identifier in ("z", "a", "한글"):
            self.artifact(identifier, "runs/file", digest)
        with patch.object(handoff, "observe_handoff_file", wraps=handoff.observe_handoff_file) as observe:
            result = self.observe()
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(len(result.files), 1)
        self.assertEqual(result.files[0].artifact_ids, ("a", "z", "한글"))

    def test_separator_spellings_share_read_but_database_paths_are_preserved(self):
        digest = self.write("runs/file")
        self.artifact("slash", "runs/file", digest)
        self.artifact("backslash", "runs\\file", digest)
        refs = self.references()
        with patch.object(handoff, "observe_handoff_file", wraps=handoff.observe_handoff_file) as observe:
            result = self.observe(refs)
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(result.files[0].artifact_ids, ("backslash", "slash"))
        self.assertEqual({r["path"] for r in refs.records["artifacts"]}, {"runs/file", "runs\\file"})

    def test_case_aliases_group_only_after_actual_identity_and_keep_each_observation(self):
        digest = self.write("runs/File.txt")
        self.artifact("lower", "runs/File.txt", digest)
        self.artifact("upper", "RUNS/FILE.TXT", digest)
        result = self.observe()
        self.assertEqual(len(result.files), 1)
        item = result.files[0]
        self.assertEqual(item.artifact_ids, ("lower", "upper"))
        self.assertEqual([o.path for o in item.observations], ["RUNS/FILE.TXT", "runs/File.txt"])
        self.assertEqual(item.observations[0].file, item.observations[1].file)

    def test_same_bytes_in_distinct_files_are_not_deduplicated(self):
        for name in ("one", "two"):
            digest = self.write("runs/" + name)
            self.artifact(name, "runs/" + name, digest)
        result = self.observe()
        self.assertEqual(len(result.files), 2)
        self.assertNotEqual(*(item.observations[0].file.identity for item in result.files))

    def test_empty_and_unicode_spelling_files_preserve_names_and_zero_size(self):
        for path in ("runs/é", "runs/e\u0301", "runs/한글"):
            self.artifact(path, path, self.write(path, b""))
        result = self.observe()
        self.assertEqual([f.observations[0].path for f in result.files], ["runs/e\u0301", "runs/é", "runs/한글"])
        self.assertTrue(all(f.observations[0].file.size == 0 for f in result.files))

    def test_artifact_and_backup_manifest_share_file_without_merging_id_namespaces(self):
        digest = self.write("backups/a/manifest.json", b'{"files": []}')
        self.artifact("same-id", "backups/a/manifest.json", digest, role="assessment")
        self.backup("same-id", "backups/a/manifest.json", digest)
        with patch.object(handoff, "observe_handoff_file", wraps=handoff.observe_handoff_file) as observe:
            result = self.observe()
        self.assertEqual(observe.call_count, 1)
        self.assertEqual((result.files[0].artifact_ids, result.files[0].backup_ids), (("same-id",), ("same-id",)))

    def test_backup_manifest_is_observed_without_claiming_internal_file_validation(self):
        body = b'{"database": "missing.db", "files": ["also-missing"]}'
        self.backup("backup-a", "backups/a/manifest.json", self.write("backups/a/manifest.json", body))
        result = self.observe()
        self.assertEqual(result.files[0].artifact_ids, ())
        self.assertEqual(result.files[0].backup_ids, ("backup-a",))
        self.assertEqual(result.files[0].observations[0].file.size, len(body))
        self.assertFalse((self.state / "backups/a/missing.db").exists())

    def test_code_and_wiki_references_are_retained_without_opening_their_paths(self):
        for root in ("code", "wiki"):
            self.artifact(root, "../not-a-state-path", "a" * 64, root=root)
        refs = self.references()
        with patch.object(handoff, "observe_handoff_file") as observe:
            result = self.observe(refs)
        observe.assert_not_called()
        self.assertEqual(result.files, ())
        self.assertEqual({r["root"] for r in result.references.records["artifacts"]}, {"code", "wiki"})

    def test_empty_registration_does_not_scan_or_create_active_or_change_unknown_files(self):
        unknown = self.state / "unknown.txt"
        unknown.write_bytes(b"not registered")
        before = {p.name: p.read_bytes() for p in self.state.iterdir()}
        result = self.observe()
        self.assertEqual(result.files, ())
        self.assertEqual({p.name: p.read_bytes() for p in self.state.iterdir()}, before)
        self.assertFalse((self.state / "active.md").exists())

    def test_every_artifact_role_is_observed(self):
        for role in ("candidate", "before_image", "log", "report", "assessment"):
            path = "runs/" + role
            self.artifact(role, path, self.write(path), role=role)
        result = self.observe()
        self.assertEqual({f.artifact_ids[0] for f in result.files}, {"candidate", "before_image", "log", "report", "assessment"})

    def test_conflicting_hashes_for_same_path_fail_before_any_file_access(self):
        digest = self.write("runs/file")
        self.artifact("one", "runs/file", digest)
        self.backup("two", "runs\\file", "a" * 64)
        with patch.object(handoff, "protected_directory") as protect:
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "handoff_reference_conflict")
        protect.assert_not_called()

    def test_changed_artifact_is_not_accepted_as_registered_content(self):
        digest = self.write("runs/file")
        self.artifact("one", "runs/file", digest)
        self.write("runs/file", b"changed")
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "handoff_content_mismatch")
        self.assertEqual((self.state / "runs/file").read_bytes(), b"changed")

    def test_changed_backup_manifest_is_not_accepted(self):
        self.backup("one", "backups/manifest.json", self.write("backups/manifest.json"))
        self.write("backups/manifest.json", b"changed")
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "handoff_content_mismatch")

    def test_missing_last_file_fails_without_partial_result_and_can_be_rechecked(self):
        digest = self.write("runs/a")
        self.artifact("a", "runs/a", digest)
        self.artifact("z", "runs/z", digest)
        refs = self.references()
        with patch.object(handoff, "observe_handoff_file", wraps=handoff.observe_handoff_file) as observe:
            with self.assertRaises(Problem) as caught:
                self.observe(refs)
        self.assertEqual(caught.exception.reason, "file_not_found")
        self.assertEqual(observe.call_count, 2)
        self.assertFalse((self.state / "runs/z").exists())
        self.write("runs/z")
        self.assertEqual(len(self.observe(refs).files), 2)

    def test_retired_artifact_and_released_hold_do_not_hide_existing_file(self):
        digest = self.write("runs/file")
        self.artifact("one", "runs/file", digest)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO resource_holds VALUES('hold-a','task-a','one',NULL,'fixture','now',NULL,NULL)")
            db.execute("UPDATE resource_holds SET released_at='later',release_reason='finished' WHERE id='hold-a'")
        self.cleanup("one", "runs/file", digest)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM retired_artifacts").fetchall(), [("one",)])
        result = self.observe()
        self.assertEqual({identifier for f in result.files for identifier in f.artifact_ids}, {"one", "recheck"})

    def test_removal_record_does_not_authorize_missing_file_in_this_observer(self):
        self.artifact("one", "runs/missing", "a" * 64)
        self.cleanup("one", "runs/missing", "a" * 64, removed=True)
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "file_not_found")
        self.assertFalse((self.state / "runs/missing").exists())

    def test_new_content_at_removed_path_is_not_adopted_by_old_reference(self):
        self.artifact("one", "runs/reused", "a" * 64)
        self.cleanup("one", "runs/reused", "a" * 64, removed=True)
        self.write("runs/reused", b"new user data")
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "handoff_content_mismatch")
        self.assertEqual((self.state / "runs/reused").read_bytes(), b"new user data")

    def test_invalid_registered_paths_fail_before_observation(self):
        for path in ("../outside", "./runs/file", "runs/../file", "runs//file", "C:/absolute",
                     "C:relative", "runs/file:ads", "NUL", "state.db", "STATE.DB-WAL", "state.db-shm", "state.db-journal"):
            with self.subTest(path=path):
                # 같은 DB를 반복 생성하지 않고 조회 결과의 경로 입력 경계만 바꾼다.
                refs = self.references()
                refs = replace(refs, records=MappingProxyType(dict(refs.records) | {
                    "artifacts": ({"id": "invalid", "root": "state", "path": path, "sha256": "a" * 64},),
                }))
                with patch.object(handoff, "observe_handoff_file") as observe:
                    with self.assertRaises(Problem) as caught:
                        self.observe(refs)
                self.assertEqual(caught.exception.reason, "invalid_handoff_file")
                observe.assert_not_called()

    def test_invalid_backup_path_uses_same_boundary_as_artifact(self):
        self.backup("bad", "../manifest.json", "a" * 64)
        with self.assertRaises(Problem) as caught:
            self.observe()
        self.assertEqual(caught.exception.reason, "invalid_handoff_file")

    def test_blob_path_in_database_is_rejected_before_sorting_or_file_access(self):
        self.artifact("valid", "runs/file", self.write("runs/file"))
        self.artifact("blob", b"runs/blob", "a" * 64)
        with patch.object(handoff, "protected_directory") as protect:
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "invalid_handoff_file")
        protect.assert_not_called()

    def test_unusable_registration_id_or_digest_is_not_returned_as_success(self):
        refs = self.references()
        for identifier, digest in ((b"backup", "a" * 64), ("backup", b"a" * 64), ("backup", "G" * 64)):
            with self.subTest(identifier=identifier, digest=digest):
                candidate = replace(refs, records=MappingProxyType(dict(refs.records) | {
                    "backups": ({"id": identifier, "manifest_path": "backups/manifest.json", "manifest_sha256": digest},),
                }))
                with patch.object(handoff, "protected_directory") as protect:
                    with self.assertRaises(Problem) as caught:
                        self.observe(candidate)
                self.assertEqual(caught.exception.reason, "invalid_handoff_reference")
                protect.assert_not_called()

    def test_hard_link_is_rejected_without_modifying_either_name(self):
        digest = self.write("runs/file")
        os.link(self.state / "runs/file", self.root / "outside-link")
        self.artifact("one", "runs/file", digest)
        with self.assertRaises(Problem):
            self.observe()
        self.assertEqual((self.root / "outside-link").read_bytes(), (self.state / "runs/file").read_bytes())

    def test_late_error_and_interrupt_release_root_without_mutating_records(self):
        for name in ("a", "z"):
            self.artifact(name, "runs/" + name, self.write("runs/" + name))
        refs = self.references()
        real = handoff.observe_handoff_file
        before = self.db_path.read_bytes()
        for failure in (OSError("injected read failure"), KeyboardInterrupt()):
            with self.subTest(kind=type(failure).__name__):
                def fail_late(root, path):
                    if path == "runs/z":
                        raise failure
                    return real(root, path)
                with patch.object(handoff, "observe_handoff_file", side_effect=fail_late):
                    with self.assertRaises(type(failure)):
                        self.observe(refs)
                moved = self.root / "moved"
                self.state.rename(moved)
                moved.rename(self.state)
                self.assertEqual(self.db_path.read_bytes(), before)
                self.assertEqual(len(self.observe(refs).files), 2)

    def test_root_identity_change_between_files_is_rejected(self):
        for name in ("a", "z"):
            self.artifact(name, "runs/" + name, self.write("runs/" + name))
        real = handoff.observe_handoff_file
        def changed(root, path):
            observed = real(root, path)
            if path == "runs/a":
                change_creation_time(root)
            return observed
        with patch.object(handoff, "observe_handoff_file", side_effect=changed):
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "state_identity_changed")

    def test_root_identity_change_after_last_file_is_rejected(self):
        self.artifact("one", "runs/file", self.write("runs/file"))
        real = handoff.observe_handoff_file
        def changed(root, path):
            observed = real(root, path)
            change_creation_time(root)
            return observed
        with patch.object(handoff, "observe_handoff_file", side_effect=changed):
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "state_identity_changed")

    def test_alias_observations_with_different_current_content_are_not_merged(self):
        old = self.write("runs/file", b"old")
        self.artifact("first", "RUNS/FILE", old)
        self.artifact("second", "runs/file", hashlib.sha256(b"new").hexdigest())
        real = handoff.observe_handoff_file
        def changed(root, path):
            observed = real(root, path)
            if path == "RUNS/FILE":
                self.write("runs/file", b"new")
            return observed
        with patch.object(handoff, "observe_handoff_file", side_effect=changed):
            with self.assertRaises(Problem) as caught:
                self.observe()
        self.assertEqual(caught.exception.reason, "state_identity_changed")
        self.assertEqual((self.state / "runs/file").read_bytes(), b"new")

    def test_later_database_registration_does_not_silently_refresh_original_snapshot(self):
        self.artifact("one", "runs/one", self.write("runs/one"))
        refs = self.references()
        self.artifact("later", "runs/later", self.write("runs/later"))
        result = self.observe(refs)
        self.assertIs(result.references, refs)
        self.assertEqual([f.artifact_ids for f in result.files], [("one",)])
        self.assertNotEqual(self.references().database_sha256, result.references.database_sha256)

    def test_output_is_immutable_and_order_does_not_depend_on_registration_order(self):
        for name in ("z", "a"):
            self.artifact(name, "runs/" + name, self.write("runs/" + name))
        refs = self.references()
        reversed_refs = replace(refs, records=MappingProxyType(dict(refs.records) | {
            "artifacts": tuple(reversed(refs.records["artifacts"])),
        }))
        result = self.observe(refs)
        self.assertEqual(result.files, self.observe(reversed_refs).files)
        self.assertEqual([f.observations[0].path for f in result.files], ["runs/a", "runs/z"])
        with self.assertRaises(FrozenInstanceError):
            result.files = ()
        with self.assertRaises(FrozenInstanceError):
            result.files[0].artifact_ids = ()

    def test_invalid_request_does_not_open_files(self):
        for root, refs in ((str(self.state), self.references()), (self.state, None), (self.state, {})):
            with self.subTest(root=type(root), refs=type(refs)), patch.object(handoff, "protected_directory") as protect:
                with self.assertRaises(Problem) as caught:
                    handoff.observe_registered_handoff_files(root, refs)
                self.assertEqual(caught.exception.reason, "invalid_handoff_request")
                protect.assert_not_called()

    def test_missing_or_file_root_is_not_an_empty_success(self):
        refs = self.references()
        for root in (self.root / "missing", self.db_path):
            with self.subTest(root=root), self.assertRaises(Problem):
                handoff.observe_registered_handoff_files(root, refs)


if __name__ == "__main__":
    unittest.main()
