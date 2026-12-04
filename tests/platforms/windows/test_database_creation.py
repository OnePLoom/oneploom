"""새 파일 확보를 실제 Windows SQLite와 대조한다. 전체 최초 설치 검사는 아니다."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.platforms.windows import files
from oneploom.platforms.windows import constants as win32
from oneploom.platforms.windows.files import candidate_file
from oneploom.errors import Problem
from oneploom.platforms.windows.files import reserve_database
from oneploom.state.database import transaction
from tests.test_file_rename import set_junction


@unittest.skipUnless(os.name == "nt", "실제 Windows의 새 DB 파일과 공유/종료 검사")
class DatabaseCreationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-db-create-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "새 기록 # 10%.db"

    def initialize(self, db):
        # 파일과 트랜잭션에 집중하는 작은 fixture다. 제품 초기화는 state/test_initialization이 검사한다.
        db.execute("CREATE TABLE metadata(singleton INTEGER PRIMARY KEY, schema_version INTEGER, db_id TEXT)")
        db.execute("INSERT INTO metadata VALUES(1, 1, 'creation-test')")
        db.execute("CREATE TABLE initial_record(id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO initial_record VALUES('setup')")

    def open_new(self, path):
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, autocommit=True, timeout=0)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            self.assertEqual(db.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
            return db
        except BaseException:
            db.close()
            raise

    def read_ready(self):
        with transaction(self.path, db_id="creation-test", schema_version=1) as db:
            return db.execute("SELECT id FROM initial_record").fetchall()

    def test_new_file_is_not_a_ready_database(self):
        with reserve_database(self.path) as reserved:
            path = reserved.claim_empty()
            self.assertEqual(path, self.path)
            self.assertEqual(path.stat().st_size, 0)
            with self.assertRaises(Problem):
                self.read_ready()
        self.assertTrue(self.path.is_file())
        with self.assertRaises(Problem):
            self.read_ready()

    def test_sqlite_initialization_and_existing_transaction_share_guard(self):
        with reserve_database(self.path) as reserved:
            path = reserved.claim_empty()
            before = path.stat()
            with closing(self.open_new(path)) as db:
                self.initialize(db)
                db.execute("COMMIT")
            self.assertEqual(self.read_ready(), [("setup",)])
            self.assertEqual((path.stat().st_dev, path.stat().st_ino), (before.st_dev, before.st_ino))
        self.assertEqual(self.read_ready(), [("setup",)])

    def test_reservation_identity_is_available_before_initialization(self):
        with reserve_database(self.path) as reserved:
            self.assertEqual(reserved.path, self.path)
            self.assertRegex(reserved.identity, r"^[0-9a-f]{64}$")
            with reserve_database(self.root / "second.db") as other:
                self.assertNotEqual(reserved.identity, other.identity)
            self.assertEqual(self.path.read_bytes(), b"")
            for name, value in (("path", self.root / "other.db"), ("identity", "a" * 64)):
                with self.subTest(name=name), self.assertRaises(AttributeError):
                    setattr(reserved, name, value)
            self.assertEqual(reserved.claim_empty(), self.path)
            with self.assertRaises(Problem) as caught:
                reserved.claim_empty()
            self.assertEqual(caught.exception.reason, "invalid_database_reservation")

    def test_unused_reservation_expires_on_normal_or_interrupted_exit(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                path = self.root / f"expired-{interrupted}.db"
                try:
                    with reserve_database(path) as reserved:
                        if interrupted:
                            raise KeyboardInterrupt()
                except KeyboardInterrupt:
                    pass
                with self.assertRaises(Problem) as caught:
                    reserved.claim_empty()
                self.assertEqual(caught.exception.reason, "invalid_database_reservation")
                self.assertEqual(path.read_bytes(), b"")
                path.rename(path.with_suffix(".leftover"))

    def test_dirty_reservation_is_rejected_and_cannot_be_retried(self):
        with reserve_database(self.path) as reserved:
            self.path.write_bytes(b"other writer")
            with self.assertRaises(Problem) as caught:
                reserved.claim_empty()
            self.assertEqual(caught.exception.reason, "database_reservation_changed")
            self.assertEqual(self.path.read_bytes(), b"other writer")
            with self.assertRaises(Problem) as caught:
                reserved.claim_empty()
            self.assertEqual(caught.exception.reason, "invalid_database_reservation")

    def test_changed_identity_is_rejected_before_consumption(self):
        with reserve_database(self.path) as reserved:
            with patch.object(files, "_observed_identity", return_value="different"):
                with self.assertRaises(Problem) as caught:
                    reserved.claim_empty()
            self.assertEqual(caught.exception.reason, "database_reservation_changed")
            self.assertEqual(self.path.read_bytes(), b"")

    def test_late_hardlink_is_rejected_before_consumption(self):
        alias = self.root / "late-before-use.db"
        with self.assertRaises(Problem):
            with reserve_database(self.path) as reserved:
                os.link(self.path, alias)
                with self.assertRaises(Problem) as caught:
                    reserved.claim_empty()
                self.assertEqual(caught.exception.reason, "unsupported_file")
                self.assertEqual(alias.read_bytes(), b"")
        self.assertEqual(self.path.read_bytes(), b"")

    def test_creation_time_change_after_use_is_detected_before_success(self):
        import ctypes
        from ctypes import wintypes
        import msvcrt

        with self.assertRaises(Problem) as caught:
            with reserve_database(self.path) as reserved:
                reserved.claim_empty()
                # 열린 핸들의 이름은 유지되지만 준비 기록의 생성 시각 관측은 달라진다.
                api = files.file_api()
                api.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                           ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
                api.SetFileTime.restype = wintypes.BOOL
                info = files.FileInformation()
                handle = msvcrt.get_osfhandle(reserved._stream.fileno())
                self.assertTrue(api.GetFileInformationByHandle(handle, ctypes.byref(info)))
                info.creation_time.dwHighDateTime -= 1
                self.assertTrue(api.SetFileTime(handle, ctypes.byref(info.creation_time), None, None))
        self.assertEqual(caught.exception.reason, "database_reservation_changed")
        self.assertEqual(self.path.read_bytes(), b"")
        with self.assertRaises(Problem):
            reserved.claim_empty()

    def test_reservation_expires_even_when_protection_close_reports_failure(self):
        from contextlib import contextmanager

        original = files.checked_stream
        @contextmanager
        def failed_close(*args, **kwargs):
            with original(*args, **kwargs) as stream:
                yield stream
            raise Problem("file_close_failed", "injected close report")

        with patch.object(files, "checked_stream", failed_close), self.assertRaises(Problem) as caught:
            with reserve_database(self.path) as reserved:
                pass
        self.assertEqual(caught.exception.reason, "file_close_failed")
        with self.assertRaises(Problem) as caught:
            reserved.claim_empty()
        self.assertEqual(caught.exception.reason, "invalid_database_reservation")
        self.path.rename(self.path.with_suffix(".leftover"))

    def test_existing_empty_text_database_and_directory_are_preserved(self):
        for kind in ("empty", "text", "database", "directory"):
            with self.subTest(kind=kind):
                path = self.root / kind
                if kind == "directory":
                    path.mkdir()
                elif kind == "database":
                    with closing(sqlite3.connect(path, autocommit=True)) as db:
                        db.execute("CREATE TABLE original(value)")
                else:
                    path.write_bytes(b"" if kind == "empty" else b"original")
                before = path.read_bytes() if path.is_file() else None
                with self.assertRaises(Problem):
                    with reserve_database(path):
                        self.fail("existing target accepted")
                self.assertEqual(path.read_bytes() if path.is_file() else None, before)

    def test_existing_hardlink_is_not_opened(self):
        original = self.root / "original"
        original.write_bytes(b"original")
        os.link(original, self.path)
        with self.assertRaises(Problem):
            with reserve_database(self.path):
                self.fail("existing alias accepted")
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(self.path.read_bytes(), b"original")

    def test_missing_parent_and_invalid_location_do_not_create_files(self):
        for path in (self.root / "missing" / "state.db", Path("relative.db"), self.root / ".." / "outside.db"):
            with self.subTest(path=path), self.assertRaises(Problem):
                with reserve_database(path):
                    self.fail("invalid location accepted")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_second_creator_cannot_reopen_reserved_file(self):
        with reserve_database(self.path):
            with self.assertRaises(Problem) as caught:
                with reserve_database(self.path):
                    self.fail("second creator accepted")
            self.assertEqual(caught.exception.reason, "file_destination_exists")
        self.assertEqual(self.path.stat().st_size, 0)

    def test_late_parent_junction_does_not_create_database_outside(self):
        folder = self.root / "parent"
        folder.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        path = folder / "state.db"
        create = files.create_handle

        def race(*args, **kwargs):
            set_junction(folder, outside)
            return create(*args, **kwargs)

        try:
            with patch("oneploom.platforms.windows.files.create_handle", side_effect=race):
                with self.assertRaises(Problem) as caught, reserve_database(path):
                    self.fail("late junction followed")
            self.assertEqual(caught.exception.reason, "file_create_failed")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            set_junction(folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_separate_process_cannot_rename_delete_or_replace(self):
        source = """
import json,sys
from pathlib import Path
p=Path(sys.argv[1]); other=p.with_suffix('.other');other.write_bytes(b'other');result={}
for action in ('rename','unlink','replace'):
    try:
        if action=='rename':p.rename(p.with_suffix('.moved'))
        elif action=='unlink':p.unlink()
        else:other.replace(p)
    except OSError as e:result[action]=e.winerror
    else:raise AssertionError(action+' succeeded')
assert other.read_bytes()==b'other'
print(json.dumps(result))
"""
        with reserve_database(self.path):
            result = subprocess.run([sys.executable, "-B", "-c", source, str(self.path)],
                                    capture_output=True, text=True, check=True, timeout=30)
            errors = json.loads(result.stdout)
            self.assertEqual(set(errors), {"rename", "unlink", "replace"})
            self.assertTrue(set(errors.values()) <= {win32.ERROR_SHARING_VIOLATION, win32.ERROR_ACCESS_DENIED}, errors)
            self.assertEqual(self.path.read_bytes(), b"")
            self.assertFalse(self.path.with_suffix(".moved").exists())
        moved = self.path.with_suffix(".moved")
        self.path.rename(moved)
        self.assertTrue(moved.exists())

    def test_sqlite_writer_lock_rejects_other_process(self):
        source = """
import sqlite3,sys
from contextlib import closing
try:
    with closing(sqlite3.connect(sys.argv[1],autocommit=True,timeout=0)) as db:db.execute('BEGIN IMMEDIATE')
except sqlite3.Error as e:print(e.sqlite_errorname)
else:raise AssertionError('second writer acquired transaction')
"""
        with reserve_database(self.path) as reserved:
            path = reserved.claim_empty()
            with closing(self.open_new(path)) as db:
                self.initialize(db)
                result = subprocess.run([sys.executable, "-B", "-c", source, str(path)],
                                        capture_output=True, text=True, check=True, timeout=30)
                self.assertEqual(result.stdout.strip(), "SQLITE_BUSY")
                db.execute("COMMIT")
        self.assertEqual(self.read_ready(), [("setup",)])

    def test_initialization_rollback_leaves_no_ready_record(self):
        with reserve_database(self.path) as reserved:
            path = reserved.claim_empty()
            with closing(self.open_new(path)) as db:
                self.initialize(db)
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO metadata VALUES(1,1,'other')")
                db.execute("ROLLBACK")
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
        with self.assertRaises(Problem):
            self.read_ready()

    def test_interrupt_preserves_file_and_releases_guard(self):
        with self.assertRaises(KeyboardInterrupt):
            with reserve_database(self.path):
                raise KeyboardInterrupt()
        self.assertTrue(self.path.exists())
        self.path.rename(self.path.with_suffix(".leftover"))

    def test_process_exit_before_setup_before_commit_and_after_commit(self):
        source = """
import os,sqlite3,sys
from contextlib import closing
from pathlib import Path
from oneploom.platforms.windows.files import reserve_database
with reserve_database(Path(sys.argv[1])) as reserved:
    path = reserved.claim_empty()
    if sys.argv[2]=='reserve':os._exit(21)
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,autocommit=True)) as db:
        db.execute('PRAGMA synchronous=EXTRA')
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE metadata(singleton INTEGER PRIMARY KEY,schema_version INTEGER,db_id TEXT)')
        db.execute("INSERT INTO metadata VALUES(1,1,'creation-test')")
        db.execute('CREATE TABLE initial_record(id TEXT PRIMARY KEY)')
        db.execute("INSERT INTO initial_record VALUES('setup')")
        if sys.argv[2]=='before':os._exit(22)
        db.execute('COMMIT')
        os._exit(23)
"""
        for mode, exit_code in (("reserve", 21), ("before", 22), ("after", 23)):
            with self.subTest(mode=mode):
                self.path = self.root / (mode + ".db")
                result = subprocess.run([sys.executable, "-B", "-c", source, str(self.path), mode],
                                        cwd=Path(__file__).resolve().parents[3], capture_output=True,
                                        text=True, timeout=30)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                if mode == "after":
                    self.assertEqual(self.read_ready(), [("setup",)])
                else:
                    with self.assertRaises(Problem):
                        self.read_ready()
                    # 소유가 확인된 시험 DB만 복구한다. 제품의 복구 허가를 대신하지 않는다.
                    with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, autocommit=True)) as db:
                        self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
                with self.assertRaises(Problem):
                    with reserve_database(self.path):
                        self.fail("leftover was replaced")

    def test_late_hardlink_is_detected_and_both_names_preserved(self):
        alias = self.root / "late.db"
        with self.assertRaises(Problem):
            with reserve_database(self.path):
                os.link(self.path, alias)
        self.assertTrue(self.path.exists())
        self.assertTrue(alias.exists())
        self.assertEqual(self.path.stat().st_ino, alias.stat().st_ino)

    def test_ordinary_candidate_still_blocks_other_io(self):
        with candidate_file(self.path):
            with self.assertRaises(sqlite3.OperationalError):
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0)):
                    self.fail("ordinary exclusive file became shared")
