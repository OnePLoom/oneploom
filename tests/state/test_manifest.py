"""목록은 파일 참조만 검증하며 과거 백업 완료나 현재 복원 가능성을 대신하지 않는다."""

from dataclasses import FrozenInstanceError
import hashlib
import json
import unittest

from oneploom.errors import Problem
from oneploom.state.manifest import BackupPresence, parse_backup_manifest


def file_content(path, body=b"copy"):
    return {"path": path, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}


def manifest_document():
    return {
        "id": "backup-a", "attempt_id": "backup-attempt", "created_at": "2026-12-05T12:00:00Z",
        "source": {"db_id": "db-a", "schema_version": 1, "workcopy_id": "work-a"},
        "scope": {"task_ids": ["task-a"], "plan_ids": ["plan-a"], "revision": 1},
        "database": file_content("snapshot.db"),
        "files": [{"role": "log", "root": "state", "original_path": "runs/한글.log",
                   "artifact_id": "log-a", "presence": "present", **file_content("files/log")}],
        "excluded": [], "unresolved": [],
    }


def encode(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


class BackupManifestTests(unittest.TestCase):
    def assert_invalid(self, body):
        with self.assertRaises(Problem) as caught:
            parse_backup_manifest(body)
        self.assertEqual(caught.exception.reason, "invalid_backup_manifest")

    def test_original_bytes_and_all_references_are_preserved(self):
        value = manifest_document()
        value["source"]["past_path"] = "C:/old/원본"
        value["excluded"] = [{"root": "wiki", "reason": "partial selection"}]
        value["unresolved"] = [{"task_id": "task-b", "reason": "not checked"}]
        body = encode(value) + b"\r\n"
        result = parse_backup_manifest(body)
        self.assertEqual(result.body, body)
        self.assertEqual((result.id, result.attempt_id), ("backup-a", "backup-attempt"))
        self.assertEqual((result.files[0].original_path, result.files[0].artifact_id), ("runs/한글.log", "log-a"))
        self.assertIs(result.database.presence, BackupPresence.PRESENT)
        self.assertEqual(json.loads(result.body), value)
        with self.assertRaises(FrozenInstanceError):
            result.id = "changed"

    def test_absence_keeps_reason_without_a_fake_copy(self):
        value = manifest_document()
        value["files"] = [{"role": "active", "root": "state", "original_path": "active.md",
                           "presence": "absent", "reason": "not created"}]
        result = parse_backup_manifest(encode(value)).files[0]
        self.assertIs(result.presence, BackupPresence.ABSENT)
        self.assertIsNone(result.path)
        self.assertIsNone(result.sha256)
        self.assertIsNone(result.size)
        self.assertEqual(result.reason, "not created")

    def test_empty_backup_files_and_zero_byte_member_are_distinct(self):
        value = manifest_document()
        value["files"][0].update(file_content("empty", b""))
        self.assertEqual(parse_backup_manifest(encode(value)).files[0].size, 0)
        value["files"] = []
        self.assertEqual(parse_backup_manifest(encode(value)).files, ())

    def test_repeated_references_are_preserved_and_conflicting_content_is_rejected(self):
        value = manifest_document()
        value["files"].append(value["files"][0] | {"artifact_id": "other", "path": "files\\log"})
        self.assertEqual(len(parse_backup_manifest(encode(value)).files), 2)
        value["files"][1]["size"] += 1
        self.assert_invalid(encode(value))

    def test_spelling_and_case_are_not_normalized(self):
        value = manifest_document()
        value["files"] = [value["files"][0] | {"path": path} for path in ("é", "e\u0301", "A", "a")]
        self.assertEqual([item.path for item in parse_backup_manifest(encode(value)).files], ["é", "e\u0301", "A", "a"])

    def test_json_errors_duplicates_and_invalid_unicode_are_rejected(self):
        valid = encode(manifest_document())
        for body in (None, valid.decode(), b"[]", b"null", b"{}", b"\xff", b"\xef\xbb\xbf" + valid,
                     valid + b"{}", valid.replace(b'"backup-a"', b'"backup-a","id":"other"', 1),
                     valid.replace(b'"revision": 1', b'"revision": NaN'),
                     valid.replace(b'"revision": 1', b'"revision": Infinity'),
                     valid.replace(b'"work-a"', b'"\\ud800"'),
                     b'{"x":' * 1100 + b"0" + b"}" * 1100):
            with self.subTest(body_type=type(body).__name__, length=len(body) if body is not None else None):
                self.assert_invalid(body)

    def test_nested_duplicate_keys_are_rejected(self):
        body = encode(manifest_document()).replace(b'"size": 4', b'"size":4,"size":5', 1)
        self.assert_invalid(body)

    def test_required_top_level_fields_cannot_be_omitted_or_invented(self):
        for name in manifest_document():
            value = manifest_document()
            del value[name]
            with self.subTest(name=name):
                self.assert_invalid(encode(value))
        value = manifest_document() | {"unknown": 1}
        self.assert_invalid(encode(value))

    def test_metadata_and_scope_must_be_explicit(self):
        for key in ("source", "scope", "excluded", "unresolved"):
            for bad in (None, "", 0, {} if key in ("source", "scope") else [None]):
                with self.subTest(key=key, bad=bad):
                    value = manifest_document()
                    value[key] = bad
                    self.assert_invalid(encode(value))
        for key in ("id", "attempt_id", "created_at"):
            value = manifest_document()
            value[key] = "bad\nvalue"
            self.assert_invalid(encode(value))

    def test_member_path_and_original_path_require_unambiguous_relative_names(self):
        for path in ("", ".", "..", "../x", "a/../b", "./a", "a//b", "a/", "/a", "C:/a",
                     "C:a", "\\\\server\\share\\file", "a:b", "NUL", "a.", "a ", "a\0b", "a?"):
            for field in ("path", "original_path"):
                value = manifest_document()
                value["files"][0][field] = path
                with self.subTest(path=path, field=field):
                    self.assert_invalid(encode(value))

    def test_database_and_member_content_types_are_checked(self):
        for field, bads in {"size": [True, -1, 1.0, "4", None], "sha256": ["A" * 64, "a" * 63, None, 3]}.items():
            for bad in bads:
                for location in ("database", "files"):
                    value = manifest_document()
                    item = value["database"] if location == "database" else value["files"][0]
                    item[field] = bad
                    with self.subTest(field=field, bad=bad, location=location):
                        self.assert_invalid(encode(value))

    def test_member_presence_and_role_are_not_silently_defaulted(self):
        for field, bads in {"presence": ["unknown", None, True], "root": ["external", None],
                            "role": ["", None], "artifact_id": ["", None]}.items():
            for bad in bads:
                value = manifest_document()
                value["files"][0][field] = bad
                self.assert_invalid(encode(value))
        for field in ("path", "sha256", "size"):
            value = manifest_document()
            del value["files"][0][field]
            self.assert_invalid(encode(value))

    def test_present_and_absent_fields_do_not_mix(self):
        value = manifest_document()
        value["files"][0]["reason"] = "already absent"
        self.assert_invalid(encode(value))
        value["files"][0]["presence"] = "absent"
        self.assert_invalid(encode(value))
        value["files"][0] = {"role": "log", "root": "state", "original_path": "log", "presence": "absent"}
        self.assert_invalid(encode(value))

    def test_member_container_and_unknown_fields_are_rejected(self):
        for bad in (None, {}, [None], ["file"]):
            value = manifest_document()
            value["files"] = bad
            self.assert_invalid(encode(value))
        value = manifest_document()
        value["files"][0]["unexpected"] = True
        self.assert_invalid(encode(value))


if __name__ == "__main__":
    unittest.main()
