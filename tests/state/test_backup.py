"""Windows의 새 DB 사본, 전체 기록 대조와 실패/중단 보존을 확인한다."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import read_review, save_review
from oneploom.plans.store import prepare_plan
from oneploom.state.backup import backup_database
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.plans.test_preparation import plan_units, verification_plan
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows DB 사본")
class DatabaseBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-backup-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "원본 # 10% & state.db"
        self.target = self.root / "새 후보.db"
        self.task = task_plan()
        initialize_database(self.source, db_id="backup-db", task=self.task)
        with transaction(self.source, db_id="backup-db", schema_version=SCHEMA_VERSION, write=True) as db:
            prepare_plan(db, self.task, revision=0, verification=verification_plan(), units=plan_units())
            review = read_review(db, ["task-a"], operation="wiki.connect")
            save_review(db, review, [DecisionRequest("approved", "task-a", "plan-a")],
                        decision="approved", evidence={"channel": "terminal", "response": "y"})
            review = read_review(db, ["task-a"], operation="wiki.connect")
            save_review(db, review, [DecisionRequest("cancelled", "task-a", "plan-a", "approved")],
                        decision="cancelled", evidence={"channel": "terminal", "response": "n"})
            db.execute('CREATE TABLE "sample"(id INTEGER PRIMARY KEY, text_value, binary_value)')
            db.executemany("INSERT INTO sample VALUES(?,?,?)", [(1, "앞\x00뒤", b"\x00\xff"), (2, 1, None)])

    def copy(self):
        return backup_database(self.source, self.target, db_id="backup-db")

    def files(self):
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def rejected(self, function, *, reason=None):
        before = self.files()
        with self.assertRaises(Problem) as caught:
            function()
        if reason is not None:
            self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
        self.assertEqual(before, self.files())

    def connection_factory(self, connection_type):
        connect = sqlite3.connect
        return patch("sqlite3.connect", side_effect=lambda *args, **kwargs:
                     connect(*args, factory=connection_type, **kwargs))

    def test_full_records_and_cancelled_decision_survive_reopen(self):
        before = self.source.read_bytes()
        self.copy()
        with transaction(self.source, db_id="backup-db", schema_version=SCHEMA_VERSION) as source:
            expected = read_review(source, ["task-a"], operation="wiki.connect")
        with transaction(self.target, db_id="backup-db", schema_version=SCHEMA_VERSION) as target:
            self.assertEqual(target.execute("SELECT schema_version FROM metadata").fetchone(), (1,))
            self.assertEqual(read_review(target, ["task-a"], operation="wiki.connect"), expected)
            self.assertEqual(target.execute("SELECT count(*) FROM plan_decisions").fetchone(), (2,))
            self.assertEqual(target.execute("SELECT * FROM sample ORDER BY id").fetchall(),
                             [(1, "앞\x00뒤", b"\x00\xff"), (2, 1, None)])
            self.assertEqual(target.execute("SELECT count(*) FROM handoffs").fetchone(), (0,))
        self.assertEqual(self.source.read_bytes(), before)

    def test_prepared_handoff_and_artifact_references_are_copied_without_activation(self):
        # DB 관계만 위한 합성 기록이다. 실제 인계 계획이나 외부 파일 검증을 대신하지 않는다.
        with transaction(self.source, db_id="backup-db", schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('handoff-a','task-a','plan-a','handoff',1,'{}','prepared','copy fixture','now')")
            db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) "
                       "VALUES('handoff-a','prepared','{}','{}','{}',?)", ("a" * 64,))
            db.execute("INSERT INTO artifacts VALUES('candidate','plan-a',NULL,'candidate','state','candidate.txt',?)",
                       ("b" * 64,))
        before = self.source.read_bytes()
        self.copy()
        with transaction(self.target, db_id="backup-db", schema_version=SCHEMA_VERSION) as target:
            self.assertEqual(target.execute("SELECT state,receipt_id,activated_at FROM handoffs").fetchall(),
                             [("prepared", None, None)])
            self.assertEqual(target.execute("SELECT id,sequence,revision,state FROM attempts").fetchall(),
                             [("handoff-a", 1, 0, "prepared")])
            self.assertEqual(target.execute("SELECT path,sha256 FROM artifacts").fetchall(),
                             [("candidate.txt", "b" * 64)])
        self.assertFalse((self.root / "candidate.txt").exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_existing_target_even_when_empty_is_not_reused(self):
        for content in (b"", b"PRIVATE_VALUE other file"):
            with self.subTest(content=content):
                self.target.write_bytes(content)
                self.rejected(self.copy)

    def test_completed_target_is_not_overwritten_on_retry(self):
        self.copy()
        self.rejected(self.copy)

    def test_same_source_and_target_is_not_overwritten(self):
        self.rejected(lambda: backup_database(self.source, self.source, db_id="backup-db"))

    def test_other_database_identity_is_rejected_before_target_creation(self):
        self.rejected(lambda: backup_database(self.source, self.target, db_id="other"), reason="state_mismatch")
        self.assertFalse(self.target.exists())

    def test_unsupported_format_does_not_create_target(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            db.execute("DROP TRIGGER metadata_immutable")
            db.execute("UPDATE metadata SET schema_version=?", (SCHEMA_VERSION + 1,))
        self.rejected(self.copy, reason="unsupported_state_version")
        self.assertFalse(self.target.exists())

    def test_current_version_without_database_identity_does_not_create_target(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            db.execute("ALTER TABLE metadata RENAME COLUMN db_id TO unavailable_identity")
            self.assertEqual(db.execute("SELECT schema_version FROM metadata").fetchone(), (SCHEMA_VERSION,))
        self.rejected(self.copy, reason="state_database_failed")
        self.assertFalse(self.target.exists())

    def test_empty_or_broken_source_is_not_repaired(self):
        for data in (b"", b"PRIVATE_VALUE not sqlite"):
            with self.subTest(data=data):
                self.source.write_bytes(data)
                self.rejected(self.copy)
                self.assertFalse(self.target.exists())

    def test_missing_source_or_destination_parent_is_not_created(self):
        self.rejected(lambda: backup_database(self.root / "missing.db", self.target, db_id="backup-db"))
        self.target = self.root / "missing" / "target.db"
        self.rejected(self.copy)
        self.assertFalse(self.target.parent.exists())

    def test_path_types_and_relative_target_are_rejected(self):
        self.rejected(lambda: backup_database(str(self.source), self.target, db_id="backup-db"), reason="invalid_state_request")
        self.rejected(lambda: backup_database(self.source, Path("relative.db"), db_id="backup-db"))

    def test_hard_link_source_and_target_preserve_all_files(self):
        os.link(self.source, self.target)
        self.rejected(self.copy, reason="unsupported_state_file")

    def test_directory_target_is_not_replaced(self):
        self.target.mkdir()
        self.rejected(self.copy)
        self.assertTrue(self.target.is_dir())

    def test_wal_source_is_not_converted(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        self.rejected(self.copy)
        self.assertFalse(self.target.exists())

    def test_source_write_lock_stops_before_target_creation(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.rejected(self.copy)
            self.assertFalse(self.target.exists())
            db.execute("ROLLBACK")

    def test_source_and_target_names_remain_protected_during_copy(self):
        case = self
        class Observe(sqlite3.Connection):
            def backup(self, target, **options):
                with case.assertRaises(sqlite3.OperationalError):
                    self.execute("UPDATE sample SET text_value='changed'")
                for path in (case.source, case.target):
                    with case.assertRaises(OSError):
                        path.rename(path.with_suffix(".moved"))
                with case.assertRaises(OSError):
                    case.source.write_bytes(b"changed")
                return super().backup(target, **options)
        with self.connection_factory(Observe):
            self.copy()

    def test_backup_owns_target_transaction_and_keeps_shared_connection_settings(self):
        case = self
        class Observe(sqlite3.Connection):
            def backup(self, target, **options):
                case.assertTrue(self.in_transaction)
                case.assertFalse(target.in_transaction)
                case.assertEqual(target.execute("PRAGMA foreign_keys").fetchone(), (1,))
                case.assertEqual(target.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                case.assertEqual(target.execute("PRAGMA synchronous").fetchone(), (3,))
                result = super().backup(target, **options)
                case.assertFalse(target.in_transaction)
                return result
        with self.connection_factory(Observe):
            self.copy()

    def test_source_or_target_close_error_is_not_reported_as_success(self):
        for index, fail_source in enumerate((False, True)):
            with self.subTest(fail_source=fail_source):
                self.target = self.root / f"close-{index}.db"
                class CloseError(sqlite3.Connection):
                    def backup(self, target, **options):
                        (self if fail_source else target).fail_close = True
                        return super().backup(target, **options)

                    def close(self):
                        super().close()
                        if getattr(self, "fail_close", False):
                            raise sqlite3.OperationalError("PRIVATE_VALUE injected close")
                before = self.source.read_bytes()
                with self.connection_factory(CloseError), self.assertRaises(Problem) as caught:
                    self.copy()
                self.assertEqual(caught.exception.reason, "state_close_failed")
                self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
                self.assertEqual(self.source.read_bytes(), before)
                self.assertTrue(self.target.exists())
                self.rejected(self.copy)

    def test_target_sqlite_reader_reports_busy_without_hidden_retry(self):
        connect = sqlite3.connect
        case = self
        calls = []
        class Busy(sqlite3.Connection):
            def backup(self, target, **options):
                callback = options["progress"]
                def progress(*args):
                    calls.append(args[0])
                    return callback(*args)
                with closing(connect(case.target, autocommit=True, timeout=0)) as other:
                    other.execute("BEGIN")
                    other.execute("SELECT count(*) FROM sqlite_schema").fetchone()
                    return super().backup(target, **(options | {"progress": progress}))
        before = self.source.read_bytes()
        with self.connection_factory(Busy), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "state_busy")
        self.assertEqual(calls, [sqlite3.SQLITE_BUSY])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertTrue(self.target.exists())
        self.rejected(self.copy)

    def test_check_violation_not_seen_by_readonly_source_is_rejected_in_new_copy(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            db.execute("CREATE TABLE checked_value(value INTEGER CHECK(value>=0))")
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("INSERT INTO checked_value VALUES(-1)")
        before = self.source.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "invalid_backup_state")
        self.assertEqual(self.source.read_bytes(), before)
        self.assertTrue(self.target.exists())
        self.rejected(self.copy)

    def test_foreign_key_damage_is_not_certified_as_a_valid_copy(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            db.execute("CREATE TABLE orphan(id TEXT REFERENCES tasks(id))")
            db.execute("INSERT INTO orphan VALUES('missing')")
        before = self.source.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "invalid_backup_state")
        self.assertEqual(self.source.read_bytes(), before)

    def test_changed_schema_and_rows_are_detected_even_with_valid_integrity(self):
        statements = ["CREATE TABLE unexpected(value)", "DELETE FROM sample WHERE id=2",
                      "INSERT INTO sample VALUES(3,'added',NULL)", "UPDATE sample SET text_value=1.0 WHERE id=2",
                      "UPDATE sample SET text_value='앞'||char(0)||'변경' WHERE id=1"]
        for index, statement in enumerate(statements):
            with self.subTest(statement=statement):
                self.target = self.root / f"target-{index}.db"
                class Change(sqlite3.Connection):
                    def backup(self, target, **options):
                        super().backup(target, **options)
                        target.execute(statement)
                before = self.source.read_bytes()
                with self.connection_factory(Change), self.assertRaises(Problem) as caught:
                    self.copy()
                self.assertEqual(caught.exception.reason, "backup_mismatch")
                self.assertEqual(self.source.read_bytes(), before)

    def test_quoted_names_and_composite_primary_key_are_preserved(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            db.execute('CREATE TABLE "two""keys"(a,b,payload,PRIMARY KEY(a,b)) WITHOUT ROWID')
            db.executemany('INSERT INTO "two""keys" VALUES(?,?,?)', [("b", 2, "나"), ("a", 1, "가")])
        self.copy()
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM "two""keys"').fetchone(), (2,))

    def test_mid_backup_error_and_interrupt_preserve_source_and_reject_retry(self):
        for index, failure in enumerate((sqlite3.OperationalError("PRIVATE_VALUE injected"), KeyboardInterrupt())):
            with self.subTest(failure=type(failure).__name__):
                self.target = self.root / f"interrupted-{index}.db"
                class Interrupt(sqlite3.Connection):
                    def backup(self, target, **options):
                        def stop(*args):
                            raise failure
                        # 중단 시점만 주입하려고 나누며 제품의 총량/페이지 수를 제한하지 않는다.
                        return super().backup(target, pages=1, **(options | {"progress": stop}))
                before = self.source.read_bytes()
                with self.connection_factory(Interrupt), self.assertRaises((Problem, KeyboardInterrupt)) as caught:
                    self.copy()
                self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
                self.assertEqual(self.source.read_bytes(), before)
                self.assertTrue(self.target.exists())
                self.rejected(self.copy)

    def test_failure_after_copy_does_not_mean_the_copy_can_be_overwritten(self):
        before = self.source.read_bytes()
        with patch("oneploom.state.backup._check_copy", side_effect=KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.copy()
        self.assertEqual(self.source.read_bytes(), before)
        self.assertTrue(self.target.exists())
        self.rejected(self.copy)

    def test_abrupt_process_exit_during_copy_preserves_source_and_remaining_files(self):
        script = '''
from pathlib import Path
import os,sqlite3,sys
from unittest.mock import patch
from oneploom.state.backup import backup_database
connect=sqlite3.connect
class Exit(sqlite3.Connection):
    def backup(self,target,**options):
        def stop(*args): os._exit(23)
        return super().backup(target,pages=1,**(options|{"progress":stop}))
with patch("sqlite3.connect",side_effect=lambda *a,**kw:connect(*a,factory=Exit,**kw)):
    backup_database(Path(sys.argv[1]),Path(sys.argv[2]),db_id="backup-db")
'''
        before = self.source.read_bytes()
        process = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.source), str(self.target)],
                                 cwd=Path(__file__).resolve().parents[2], capture_output=True)
        self.assertEqual(process.returncode, 23, process.stderr)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertTrue(self.target.exists())
        self.rejected(self.copy)

    def test_new_process_can_inspect_complete_copy_without_original_connection(self):
        self.copy()
        script = '''
from pathlib import Path
import sys
from oneploom.state.database import inspect_database
with inspect_database(Path(sys.argv[1])) as db:
    assert db.execute("SELECT count(*) FROM plan_decisions").fetchone()==(2,)
    assert db.execute("SELECT text_value FROM sample WHERE id=1").fetchone()==("앞\\x00뒤",)
'''
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.target)],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
