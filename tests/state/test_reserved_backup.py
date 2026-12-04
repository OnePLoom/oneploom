"""새 대상 확보와 원본 준비 기록, 사본의 순서를 실제 Windows에서 조합한다."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows.files import reserve_database
from oneploom.state.backup import backup_database, copy_to_reserved_database
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.handoff import database_fingerprint
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows의 신규 대상 인계")
class ReservedBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-reserved-copy-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "원본 # 10%.db"
        self.target = self.root / "새 대상.db"
        initialize_database(self.source, db_id="reserved-db", task=task_plan())

    def prepare(self, reserved):
        # 저장 순서 검증용 기록이다. 전체 인계/파일 목록/승인 검증을 대신하지 않는다.
        location = json.dumps({"path": str(reserved.path), "identity": reserved.identity})
        with transaction(self.source, db_id="reserved-db", schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('handoff-a','task-a','plan-a','handoff',1,'{}','prepared','fixture','now')")
            db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) "
                       "VALUES('handoff-a','prepared','{}',?,'{}',?)", (location, "a" * 64))

    def copy(self, reserved):
        copy_to_reserved_database(self.source, reserved, db_id="reserved-db")

    def files(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()}

    def test_target_identity_is_recorded_before_copy_and_preserved_after_reopen(self):
        with reserve_database(self.target) as reserved:
            self.prepare(reserved)
            self.assertEqual(self.target.read_bytes(), b"")
            before = self.source.read_bytes()
            self.copy(reserved)
            identity = reserved.identity
        self.assertEqual(self.source.read_bytes(), before)
        with transaction(self.target, db_id="reserved-db", schema_version=SCHEMA_VERSION) as db:
            row = db.execute("SELECT target_json,state,receipt_id,activated_at FROM handoffs").fetchone()
            self.assertEqual(json.loads(row[0]), {"path": str(self.target), "identity": identity})
            self.assertEqual(row[1:], ("prepared", None, None))
            target_fingerprint = database_fingerprint(db, handoff_id="handoff-a")
        with transaction(self.source, db_id="reserved-db", schema_version=SCHEMA_VERSION) as db:
            self.assertEqual(database_fingerprint(db, handoff_id="handoff-a"), target_fingerprint)

    def test_plain_existing_empty_path_cannot_stand_in_for_reservation(self):
        self.target.touch()
        before = self.files()
        with self.assertRaises(Problem) as caught:
            self.copy(self.target)
        self.assertEqual(caught.exception.reason, "invalid_state_request")
        self.assertEqual(self.files(), before)

    def test_same_live_target_cannot_be_copied_twice(self):
        with reserve_database(self.target) as reserved:
            self.copy(reserved)
            before = self.files()
            with self.assertRaises(Problem) as caught:
                self.copy(reserved)
            self.assertEqual(caught.exception.reason, "invalid_database_reservation")
            self.assertEqual(self.files(), before)

    def test_closed_unused_target_is_not_reopened_even_if_still_empty(self):
        with reserve_database(self.target) as reserved:
            pass
        before = self.files()
        with self.assertRaises(Problem) as caught:
            self.copy(reserved)
        self.assertEqual(caught.exception.reason, "invalid_database_reservation")
        self.assertEqual(self.files(), before)

    def test_closed_target_replaced_at_same_path_is_preserved(self):
        with reserve_database(self.target) as reserved:
            pass
        self.target.rename(self.root / "saved.db")
        self.target.write_bytes(b"user file")
        before = self.files()
        with self.assertRaises(Problem):
            self.copy(reserved)
        self.assertEqual(self.files(), before)

    def test_dirty_live_target_is_not_overwritten(self):
        with reserve_database(self.target) as reserved:
            with closing(sqlite3.connect(self.target, autocommit=True)) as db:
                db.execute("CREATE TABLE other(value)")
            before = self.files()
            with self.assertRaises(Problem) as caught:
                self.copy(reserved)
            self.assertEqual(caught.exception.reason, "database_reservation_changed")
            self.assertEqual(self.files(), before)

    def test_original_standalone_copy_does_not_adopt_reserved_empty_file(self):
        with reserve_database(self.target) as reserved:
            with self.assertRaises(Problem) as caught:
                backup_database(self.source, self.target, db_id="reserved-db")
            self.assertEqual(caught.exception.reason, "file_destination_exists")
            self.assertEqual(self.target.read_bytes(), b"")
            self.copy(reserved)

    def test_bad_source_preserves_and_consumes_the_reserved_target(self):
        self.source.write_bytes(b"not a database")
        with reserve_database(self.target) as reserved:
            before = self.files()
            with self.assertRaises(Problem):
                self.copy(reserved)
            with self.assertRaises(Problem) as caught:
                self.copy(reserved)
            self.assertEqual(caught.exception.reason, "invalid_database_reservation")
            self.assertEqual(self.files(), before)

    def test_copy_failure_or_interrupt_preserves_preparation_and_disallows_retry(self):
        connect = sqlite3.connect
        for index, failure in enumerate((sqlite3.OperationalError("PRIVATE_VALUE"), KeyboardInterrupt())):
            with self.subTest(error=type(failure).__name__):
                self.source = self.root / f"failure-{index}-source.db"
                initialize_database(self.source, db_id="reserved-db", task=task_plan())
                self.target = self.root / f"failure-{index}.db"
                class Failing(sqlite3.Connection):
                    def backup(self, target, **options):
                        raise failure
                with reserve_database(self.target) as reserved:
                    self.prepare(reserved)
                    before = self.source.read_bytes()
                    with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=Failing, **kw)):
                        with self.assertRaises(Problem if index == 0 else KeyboardInterrupt) as caught:
                            self.copy(reserved)
                    self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
                    self.assertEqual(self.source.read_bytes(), before)
                    with self.assertRaises(Problem) as caught:
                        self.copy(reserved)
                    self.assertEqual(caught.exception.reason, "invalid_database_reservation")
                self.assertTrue(self.target.exists())

    def test_open_source_preparation_transaction_is_not_copied_or_retried(self):
        with reserve_database(self.target) as reserved:
            with closing(sqlite3.connect(self.source, autocommit=True, timeout=0)) as other:
                other.execute("BEGIN IMMEDIATE")
                with self.assertRaises(Problem):
                    self.copy(reserved)
                other.execute("ROLLBACK")
            with self.assertRaises(Problem) as caught:
                self.copy(reserved)
            self.assertEqual(caught.exception.reason, "invalid_database_reservation")
            self.assertEqual(self.target.read_bytes(), b"")

    def test_copy_mismatch_preserves_both_files_and_keeps_target_inactive(self):
        with reserve_database(self.target) as reserved:
            self.prepare(reserved)
            before = self.source.read_bytes()
            with patch("oneploom.state.backup._check_copy", side_effect=Problem("injected_mismatch", "fixture")):
                with self.assertRaises(Problem):
                    self.copy(reserved)
            self.assertEqual(self.source.read_bytes(), before)
            with transaction(self.target, db_id="reserved-db", schema_version=SCHEMA_VERSION) as db:
                self.assertEqual(db.execute("SELECT state,activated_at FROM handoffs").fetchone(), ("prepared", None))
            with self.assertRaises(Problem):
                self.copy(reserved)

    def test_process_exit_after_reservation_preparation_and_copy_preserves_evidence(self):
        script = """
import json,os,sys
from pathlib import Path
from oneploom.platforms.windows.files import reserve_database
from oneploom.state.backup import copy_to_reserved_database
from oneploom.state.database import SCHEMA_VERSION,transaction
source,target,mode=Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]
with reserve_database(target) as reserved:
    if mode=='reserve':os._exit(21)
    with transaction(source,db_id='reserved-db',schema_version=SCHEMA_VERSION,write=True) as db:
        db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) VALUES('handoff-a','task-a','plan-a','handoff',1,'{}','prepared','fixture','now')")
        db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) VALUES('handoff-a','prepared','{}',?,'{}',?)",(json.dumps({'identity':reserved.identity,'path':str(target)}),'a'*64))
    if mode=='prepared':os._exit(22)
    copy_to_reserved_database(source,reserved,db_id='reserved-db')
    os._exit(23)
"""
        for mode, code in (("reserve", 21), ("prepared", 22), ("copied", 23)):
            with self.subTest(mode=mode):
                source, target = self.root / f"{mode}-source.db", self.root / f"{mode}-target.db"
                initialize_database(source, db_id="reserved-db", task=task_plan())
                result = subprocess.run([sys.executable, "-B", "-c", script, str(source), str(target), mode],
                                        capture_output=True, text=True, timeout=30,
                                        cwd=Path(__file__).resolve().parents[2])
                self.assertEqual(result.returncode, code, result.stderr)
                before = {p: p.read_bytes() for p in (source, target)}
                with self.assertRaises(Problem):
                    backup_database(source, target, db_id="reserved-db")
                self.assertEqual({p: p.read_bytes() for p in (source, target)}, before)
                with transaction(source, db_id="reserved-db", schema_version=SCHEMA_VERSION) as db:
                    states = db.execute("SELECT state FROM handoffs").fetchall()
                    self.assertEqual(states, [] if mode == "reserve" else [("prepared",)])
                if mode == "copied":
                    with transaction(target, db_id="reserved-db", schema_version=SCHEMA_VERSION) as db:
                        self.assertEqual(db.execute("SELECT state,activated_at FROM handoffs").fetchone(), ("prepared", None))
                else:
                    self.assertEqual(target.read_bytes(), b"")
