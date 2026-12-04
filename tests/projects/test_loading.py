"""시작 전 DB/JSON 선택, 작업 사본 대조와 읽기 실패의 보존 검사."""

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.loading import load_connection
from oneploom.state.database import SCHEMA_VERSION
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 연결 조회")
class ConnectionLoadingTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?,revision=revision+1", (str(self.wiki),))
        self.local = self.root / ".oneploom/local.json"

    def local_settings(self, **settings):
        self.write_json(self.local, {"project_id": "project-a", "project_root": str(self.root), **settings})

    def test_current_database_values_are_read_without_local_json_or_changes(self):
        before = self.files()
        connection = load_connection(self.root)
        self.assertEqual(connection.wiki_root, self.wiki)
        self.assertEqual(connection.codex_path, Path("C:/Programs/codex.exe"))
        self.assertEqual(connection.launch, {"args": self.args, "context": "a" * 64})
        self.assertEqual(self.files(), before)
        self.assertFalse(self.local.exists())

    def test_normal_connection_does_not_require_external_setup_storage(self):
        before = self.files()
        with patch("oneploom.state.setup.local_app_data", side_effect=AssertionError("unexpected lookup")):
            self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(self.files(), before)

    def test_discovery_json_and_custom_module_are_used_with_database_settings(self):
        custom = self.root / "tools/custom-install"
        custom.parent.mkdir()
        self.module.rename(custom)
        self.local_settings(module_path="tools/custom-install")
        before = self.files()
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(self.files(), before)

    def test_operational_fields_are_rejected_even_when_equal_to_database(self):
        for settings in ({"wiki_path": str(self.wiki)}, {"codex_path": "C:/Programs/codex.exe"},
                         {"launch": {"args": self.args, "context": "a" * 64}}):
            self.local_settings(**settings)
            with self.subTest(settings=list(settings)):
                self.assert_rejected("invalid_config", lambda: load_connection(self.root))

    def test_operational_fields_are_rejected_regardless_of_database_values(self):
        for settings in ({"wiki_path": str(self.old)}, {"codex_path": "C:/Programs/other.exe"},
                         {"launch": {"args": ["--other"], "context": "a" * 64}}):
            self.local_settings(**settings)
            with self.subTest(settings=list(settings)):
                self.assert_rejected("invalid_config", lambda: load_connection(self.root))

    def test_invalid_discovery_does_not_create_a_missing_database(self):
        self.path.unlink()
        self.local_settings(wiki_path=str(self.wiki))
        self.assert_rejected("invalid_config", lambda: load_connection(self.root))
        self.assertFalse(self.path.exists())

    def test_malformed_operational_fields_are_rejected_in_discovery_json(self):
        self.local_settings(launch={"args": "PRIVATE_VALUE", "context": "a" * 64})
        self.assert_rejected("invalid_config", lambda: load_connection(self.root))

    def test_missing_database_does_not_infer_new_clone_or_create_files(self):
        self.path.unlink()
        for directory in (None, self.path.parent, self.path.parent.parent):
            if directory is not None:
                directory.rmdir()
            with self.subTest(missing=directory):
                self.assert_rejected("connection_setup_required", lambda: load_connection(self.root))
        self.assertFalse((self.root / ".oneploom").exists())

    def test_missing_database_with_remaining_journal_requires_recovery(self):
        self.path.unlink()
        for suffix in ("-journal", "-wal", "-shm"):
            residue = self.path.with_name(self.path.name + suffix)
            residue.write_bytes(b"PRIVATE_VALUE")
            with self.subTest(suffix=suffix):
                self.assert_rejected("state_recovery_required", lambda: load_connection(self.root))
            residue.unlink()

    def test_empty_or_corrupt_database_is_preserved(self):
        self.local_settings()
        for content in (b"", b"PRIVATE_VALUE"):
            self.path.write_bytes(content)
            with self.subTest(empty=not content):
                self.assert_rejected("state_database_failed", lambda: load_connection(self.root))

    def test_database_without_current_connection_is_not_default_settings(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("DELETE FROM current_connection")
        self.assert_rejected("connection_state_missing", lambda: load_connection(self.root))

    def test_other_project_id_is_not_accepted(self):
        self.shared["project_id"] = "project-b"
        self.write_json(self.config, self.shared)
        self.assert_rejected("state_mismatch", lambda: load_connection(self.root))

    def test_same_project_id_in_other_working_copy_is_not_accepted(self):
        other = self.base / "다른 작업 사본"
        shutil.copytree(self.root, other)
        self.assert_rejected("state_mismatch", lambda: load_connection(other))

    def test_unsupported_schema_is_not_converted(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("DROP TRIGGER metadata_immutable")
            db.execute("UPDATE metadata SET schema_version=?", (SCHEMA_VERSION + 1,))
        self.assert_rejected("unsupported_state_version", lambda: load_connection(self.root))

    def test_current_version_without_connection_table_is_not_accepted(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("ALTER TABLE current_connection RENAME TO unavailable_connection")
            self.assertEqual(db.execute("SELECT schema_version FROM metadata").fetchone(), (SCHEMA_VERSION,))
        self.assert_rejected("state_database_failed", lambda: load_connection(self.root))

    def test_current_version_without_folder_identity_is_not_filled_in(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("ALTER TABLE current_connection RENAME COLUMN project_identity TO unavailable_identity")
            self.assertEqual(db.execute("SELECT schema_version FROM metadata").fetchone(), (SCHEMA_VERSION,))
        self.assert_rejected("state_database_failed", lambda: load_connection(self.root))

    def test_state_directory_file_collision_is_not_treated_as_absence(self):
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.write_bytes(b"PRIVATE_VALUE")
        self.assert_rejected("unsupported_state_location", lambda: load_connection(self.root))

    def test_parent_junction_is_rejected_even_inside_same_project(self):
        directory = self.path.parent
        moved = directory.with_name("moved-state")
        directory.rename(moved)
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(directory), str(moved)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        try:
            self.assert_rejected("unsupported_state_location", lambda: load_connection(self.root))
        finally:
            directory.rmdir()

    def test_database_hard_link_is_rejected(self):
        os.link(self.path, self.base / "linked.db")
        self.assert_rejected("unsupported_state_file", lambda: load_connection(self.root))

    def test_permission_failure_is_not_classified_as_missing(self):
        original = Path.lstat
        target = self.path.parent
        def blocked(path, *args, **kwargs):
            if path == target:
                raise PermissionError("PRIVATE_VALUE")
            return original(path, *args, **kwargs)
        with patch.object(Path, "lstat", blocked):
            self.assert_rejected("state_access_failed", lambda: load_connection(self.root))

    def test_internal_wiki_still_requires_known_state_but_does_not_copy_wiki_path(self):
        inside = self.root / "docs"
        inside.mkdir()
        (inside / "map.json").write_text("{}", encoding="utf8")
        self.shared["wiki"]["path"] = "docs"
        self.write_json(self.config, self.shared)
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL,revision=revision+1")
        before = self.files()
        self.assertEqual(load_connection(self.root).wiki_root, inside)
        self.assertEqual(self.files(), before)
        self.path.unlink()
        self.assert_rejected("connection_setup_required", lambda: load_connection(self.root))

    def test_missing_wiki_preserves_database_and_does_not_search_for_other_directory(self):
        self.mapping.unlink()
        self.wiki.rmdir()
        self.assert_rejected("wiki_not_found", lambda: load_connection(self.root))

    def test_wal_database_does_not_create_sidecars_during_inspection(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        self.assert_rejected("unsupported_state_settings", lambda: load_connection(self.root))

    def test_hot_journal_is_preserved_instead_of_recovery_during_read_only_lookup(self):
        script = """import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1],autocommit=True)
db.execute('PRAGMA cache_size=1')
db.execute('BEGIN IMMEDIATE')
db.execute('CREATE TABLE interrupted(payload BLOB)')
db.executemany('INSERT INTO interrupted VALUES(?)', [(b'x'*4096,) for _ in range(128)])
os._exit(73)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], capture_output=True)
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertTrue(self.path.with_name(self.path.name + "-journal").is_file())
        self.assert_rejected("state_database_failed", lambda: load_connection(self.root))


if __name__ == "__main__":
    unittest.main()
