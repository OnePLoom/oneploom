"""실제 Windows DB의 연결 조회와 같은 WIKI 검사로의 전달. 최초 생성/이전 시험은 아니다."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from oneploom.connection import parse_settings, resolve_connection
from oneploom.connection_store import read_settings
from oneploom.errors import Problem
from oneploom.project import Module
from oneploom.state.database import transaction


class SettingsTests(unittest.TestCase):
    def test_only_operational_fields_are_allowed(self):
        for value in (None, [], {"module_path": "other"}, {"project_id": "a"}, {"future": True}):
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                parse_settings(value)
            self.assertEqual(caught.exception.reason, "invalid_config")

    def test_missing_and_explicit_null_are_different(self):
        self.assertEqual(parse_settings({}), (None, None, None))
        for key in ("wiki_path", "codex_path", "launch"):
            with self.subTest(key=key), self.assertRaises(Problem):
                parse_settings({key: None})

    def test_unpaired_unicode_is_rejected_in_paths_and_arguments(self):
        samples = [{"wiki_path": "C:/bad\ud800"}, {"codex_path": "C:/bad\udfff"},
                   {"launch": {"args": ["bad\ud800"], "context": "a" * 64}}]
        for value in samples:
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                parse_settings(value)
            self.assertEqual(caught.exception.reason, "invalid_config")


@unittest.skipUnless(os.name == "nt", "실제 Windows SQLite 파일과 작업 사본 대조")
class ConnectionStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-connection-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "프로젝트"
        self.root.mkdir()
        self.wiki = self.base / "외부 WIKI"
        self.wiki.mkdir()
        (self.wiki / "map.json").write_text('{}\n', encoding="utf-8")
        self.path = self.root / "state.db"
        self.module = Module(self.root / "oneploom", "project-a", {"path": None, "map": "map.json"}, None)
        self.schema = (Path(__file__).resolve().parents[1] / "oneploom/state/sql/connection.sql").read_text(encoding="utf-8")
        # 연결 조회를 고립해 검사한다. metadata만 fixture이며 현용 연결은 제품 DDL을 사용한다.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TABLE metadata(singleton INTEGER PRIMARY KEY, db_id TEXT, schema_version INTEGER)")
            db.execute("INSERT INTO metadata VALUES(1, 'connection-test', 1)")
            db.execute(self.schema)

    def row(self, **changes):
        values = dict(singleton=1, project_id="project-a", project_root=str(self.root), revision=3,
                      wiki_path=str(self.wiki), codex_path=None, launch_args=None, launch_context=None)
        values.update(changes)
        return tuple(values.values())

    def seed(self, rows=None, *, malformed=False):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            if malformed:
                # 읽기 검사가 SQL 제약의 과거 적용 여부를 믿지 않는지 확인한다.
                db.execute("DROP TABLE current_connection")
                db.execute("CREATE TABLE current_connection(singleton, project_id, project_root, revision, "
                           "wiki_path, codex_path, launch_args, launch_context)")
            db.executemany("INSERT INTO current_connection VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                           rows if rows is not None else [self.row()])

    def load(self, *, root=None, project_id="project-a", schema_version=1):
        with transaction(self.path, db_id="connection-test", schema_version=schema_version) as db:
            return read_settings(db, project_id=project_id, root=root if root is not None else self.root)

    def snapshot(self):
        return {p.relative_to(self.base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.base.rglob("*") if p.is_file()}

    def test_saved_values_reach_existing_wiki_checks_without_writes(self):
        args = ["--sandbox", "workspace-write"]
        self.seed([self.row(codex_path="C:/Programs/codex.exe", launch_args=json.dumps(args), launch_context="a" * 64)])
        before = self.snapshot()
        saved = self.load()
        self.assertEqual(saved.revision, 3)
        resolved = resolve_connection(self.root, self.module, saved.values)
        self.assertEqual(resolved.wiki_root, self.wiki)
        self.assertEqual(resolved.map_path, self.wiki / "map.json")
        self.assertEqual(resolved.codex_path, Path("C:/Programs/codex.exe"))
        self.assertEqual(resolved.launch, {"args": args, "context": "a" * 64})
        self.assertEqual(before, self.snapshot())

    def test_defaults_do_not_become_explicit_null_choices(self):
        self.seed([self.row(wiki_path=None)])
        saved = self.load()
        self.assertEqual(saved.values, {})
        self.module.wiki["path"] = "docs"
        (self.root / "docs").mkdir()
        (self.root / "docs/map.json").write_text('{}', encoding="utf-8")
        result = resolve_connection(self.root, self.module, saved.values)
        self.assertEqual(result.wiki_root, self.root / "docs")

    def test_sql_values_are_not_execution_or_access_permission(self):
        self.seed()
        saved = self.load()
        # 저장 뒤 위치표가 없어졌다면 DB 조회 성공으로 실제 파일 검사를 대신하지 않는다.
        (self.wiki / "map.json").unlink()
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            resolve_connection(self.root, self.module, saved.values)
        self.assertEqual(caught.exception.reason, "wiki_map_not_found")
        self.assertEqual(before, self.snapshot())

    def test_internal_and_database_external_choice_conflict(self):
        self.seed()
        self.module.wiki["path"] = "docs"
        with self.assertRaises(Problem) as caught:
            resolve_connection(self.root, self.module, self.load().values)
        self.assertEqual(caught.exception.reason, "connection_conflict")

    def test_wrong_project_does_not_consume_values(self):
        self.seed()
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.load(project_id="project-b")
        self.assertEqual(caught.exception.reason, "state_mismatch")
        self.assertEqual(before, self.snapshot())

    def test_same_project_id_in_another_working_copy_is_rejected(self):
        self.seed()
        clone = self.base / "같은 ID의 다른 사본"
        clone.mkdir()
        with self.assertRaises(Problem) as caught:
            self.load(root=clone)
        self.assertEqual(caught.exception.reason, "state_mismatch")

    def test_moved_or_unavailable_registered_root_is_not_rewritten(self):
        self.seed([self.row(project_root=str(self.base / "old-location"))])
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.load()
        self.assertEqual(caught.exception.reason, "state_mismatch")
        self.assertEqual(before, self.snapshot())

    def test_unsupported_db_version_stops_before_reading_values(self):
        self.seed()
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.load(schema_version=2)
        self.assertEqual(caught.exception.reason, "unsupported_state_version")
        self.assertEqual(before, self.snapshot())

    def test_absent_connection_is_not_an_empty_default(self):
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.load()
        self.assertEqual(caught.exception.reason, "connection_state_missing")
        self.assertEqual(before, self.snapshot())

    def test_absent_table_is_not_created_during_read(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("DROP TABLE current_connection")
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.load()
        self.assertEqual(caught.exception.reason, "state_database_failed")
        self.assertEqual(before, self.snapshot())

    def test_read_requires_the_callers_transaction(self):
        self.seed()
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                read_settings(db, project_id="project-a", root=self.root)
            self.assertEqual(caught.exception.reason, "state_transaction_required")

    def test_invalid_request_does_not_read_connection(self):
        self.seed()
        for project_id, root in [(None, self.root), ("", self.root), ("a\n", self.root), ("project-a", str(self.root))]:
            with self.subTest(project_id=project_id, root=root), self.assertRaises(Problem) as caught:
                self.load(project_id=project_id, root=root)
            self.assertEqual(caught.exception.reason, "invalid_state_request")

    def test_multiple_current_rows_are_not_chosen_arbitrarily(self):
        self.seed([self.row(), self.row(singleton=2)], malformed=True)
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.load()
        self.assertEqual(caught.exception.reason, "invalid_connection_state")
        self.assertEqual(before, self.snapshot())

    def test_malformed_saved_values_are_rejected_without_echoing_them(self):
        samples = [{"singleton": 2}, {"singleton": "1"}, {"revision": -1}, {"revision": "3"},
                   {"revision": 1.5}, {"project_id": ""}, {"project_id": "a\n"},
                   {"wiki_path": "https://PRIVATE_VALUE"}, {"codex_path": 5},
                   {"launch_args": "not-json", "launch_context": "a" * 64},
                   {"launch_args": "null", "launch_context": "a" * 64},
                   {"launch_args": "[NaN]", "launch_context": "a" * 64},
                   {"launch_args": '["bad\\ud800"]', "launch_context": "a" * 64},
                   {"launch_args": "[]", "launch_context": "a" * 64},
                   {"launch_args": '["--sandbox"]', "launch_context": None},
                   {"launch_args": None, "launch_context": "a" * 64},
                   {"launch_args": '["--sandbox"]', "launch_context": "A" * 64}]
        self.seed([], malformed=True)
        for values in samples:
            with self.subTest(values=values):
                with closing(sqlite3.connect(self.path, autocommit=True)) as db:
                    db.execute("DELETE FROM current_connection")
                    db.execute("INSERT INTO current_connection VALUES(?, ?, ?, ?, ?, ?, ?, ?)", self.row(**values))
                before = self.snapshot()
                with self.assertRaises(Problem) as caught:
                    self.load()
                self.assertEqual(caught.exception.reason, "invalid_connection_state")
                self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
                self.assertEqual(before, self.snapshot())

    def test_schema_rejects_invalid_identity_revision_and_partial_launch(self):
        samples = [{"singleton": 2}, {"project_id": None}, {"project_root": ""}, {"revision": -1},
                   {"revision": 0.5}, {"wiki_path": ""}, {"launch_args": "[]"},
                   {"launch_context": "a" * 64},
                   {"launch_args": "[]", "launch_context": "A" * 64}]
        for values in samples:
            with self.subTest(values=values), closing(sqlite3.connect(self.path, autocommit=True)) as db:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO current_connection VALUES(?, ?, ?, ?, ?, ?, ?, ?)", self.row(**values))
        self.assertEqual(self.snapshot().keys(), {"프로젝트/state.db", "외부 WIKI/map.json"})

    def test_settings_are_a_detached_result_not_a_mutable_db_reference(self):
        self.seed([self.row(launch_args='["--sandbox", "workspace-write"]', launch_context="a" * 64)])
        saved = self.load()
        saved.values["wiki_path"] = "C:/different"
        saved.values["launch"]["args"].append("other")
        again = self.load()
        self.assertEqual(again.values["wiki_path"], str(self.wiki))
        self.assertEqual(again.values["launch"]["args"], ["--sandbox", "workspace-write"])


if __name__ == "__main__":
    unittest.main()
