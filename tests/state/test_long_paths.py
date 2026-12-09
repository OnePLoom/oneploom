"""DB는 열리지만 journal이 Windows 기본 경로 한계를 넘는 실제 파일 검사."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from oneploom.errors import Problem
from oneploom.state.access import connection_location
from oneploom.state.backup import backup_database
from oneploom.state.database import SCHEMA_VERSION, inspect_database, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows SQLite 경로 검사")
class LongPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-longpath-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.database_path("source")
        initialize_database(self.source, db_id="long-path-db", task=task_plan())

    def database_path(self, label):
        parent = self.root / label
        name = "기록 # 10% & state.db"
        # 257자 DB는 기존 Windows API로도 열리지만 journal은 265자가 된다.
        padding = 257 - len(str(parent / name)) - 1
        self.assertTrue(0 < padding < 255, "시험 임시 루트가 경계 입력보다 깁니다.")
        parent /= "p" * padding
        parent.mkdir(parents=True)
        return parent / name

    def tx(self, *, write=False):
        return transaction(self.source, db_id="long-path-db",
                           schema_version=SCHEMA_VERSION, write=write)

    def test_store_reopen_read_only_and_rollback(self):
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE sample(value)")
            db.execute("INSERT INTO sample VALUES ('saved')")
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with inspect_database(self.source) as db:
            self.assertEqual(db.execute("SELECT value FROM sample").fetchall(), [("saved",)])
        with self.assertRaises(Problem):
            with self.tx() as db:
                db.execute("INSERT INTO sample VALUES ('read-only')")
        with self.assertRaisesRegex(ValueError, "cancel"):
            with self.tx(write=True) as db:
                db.execute("INSERT INTO sample VALUES ('cancelled')")
                raise ValueError("cancel")
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])

    def test_backup_to_long_path_preserves_records_and_original(self):
        target = self.database_path("backup")
        before = self.source.read_bytes()
        backup_database(self.source, target, db_id="long-path-db")
        self.assertEqual(self.source.read_bytes(), before)
        with inspect_database(target) as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchall(), [("task-a",)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_connection_location_preserves_the_regular_record_path(self):
        with self.tx() as db:
            location = connection_location(db)
            self.assertEqual(location.path, str(self.source))
            self.assertTrue(location.root_identity)
            self.assertTrue(location.database_identity)

    def test_second_writer_is_blocked_and_can_retry_after_release(self):
        with self.tx(write=True):
            with self.assertRaises(Problem) as error:
                with self.tx(write=True):
                    self.fail("두 쓰기 연결이 동시에 시작됐습니다.")
            self.assertEqual(error.exception.reason, "state_busy")
        with self.tx(write=True) as db:
            self.assertEqual(db.execute("SELECT db_id FROM metadata").fetchone(), ("long-path-db",))

    def test_interrupted_write_recovers_without_partial_rows(self):
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE sample(value)")
            db.execute("INSERT INTO sample VALUES ('saved')")
        script = """
import os, sys
from pathlib import Path
from oneploom.state.database import SCHEMA_VERSION, transaction
with transaction(Path(sys.argv[1]), db_id='long-path-db', schema_version=SCHEMA_VERSION, write=True) as db:
    db.execute('PRAGMA cache_size=1')
    db.execute("INSERT INTO sample VALUES (zeroblob(100000))")
    os._exit(7)
"""
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.source)],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
        self.assertEqual(result.returncode, 7, result.stderr)
        with self.tx(write=True) as db:
            self.assertEqual(db.execute("SELECT value FROM sample").fetchall(), [("saved",)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])
