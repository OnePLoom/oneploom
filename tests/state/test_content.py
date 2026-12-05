"""Windows 파일 DB의 전체 내용 직렬화와 인계 행 한 개의 제외 경계를 확인한다."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from oneploom.errors import Problem
from oneploom.state.backup import backup_database
from oneploom.state.content import iter_database_content
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.handoff import database_fingerprint
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows DB 내용 기준")
class DatabaseContentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-content-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "원본 # 10%.db"
        self.target = self.root / "사본.db"
        initialize_database(self.source, db_id="content-db", task=task_plan())
        with self.tx(write=True) as db:
            self.add_attempt(db)
            db.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY, value)")
            db.execute("INSERT INTO sample VALUES(1,?)", ("본문\x00\n끝",))

    def tx(self, *, write=False, path=None):
        return transaction(path or self.source, db_id="content-db", schema_version=SCHEMA_VERSION, write=write)

    def add_attempt(self, db, attempt_id="handoff-a", sequence=1, kind="handoff", plan_id="plan-a"):
        db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                   "VALUES(?,'task-a',?,?,?,'{}','prepared','내용 고정','2026-12-04 00:00:00')",
                   (attempt_id, plan_id, kind, sequence))

    def add_handoff(self, db, attempt_id="handoff-a"):
        db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) "
                   "VALUES(?,'prepared','{}','{}','{}',?)", (attempt_id, "a" * 64))

    def fingerprint(self, *, path=None):
        with self.tx(path=path) as db:
            return database_fingerprint(db, handoff_id="handoff-a")

    def files(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()}

    def test_repeated_reads_and_reopening_preserve_files(self):
        before = self.files()
        first = self.fingerprint()
        self.assertEqual(len(first), 64)
        self.assertEqual(self.fingerprint(), first)
        self.assertEqual(self.files(), before)

    def test_closing_partial_iteration_releases_query_and_sort_function(self):
        before = self.fingerprint()
        with self.tx() as db:
            with closing(iter_database_content(db)) as records:
                for record in records:
                    if b'["text","row"]' in record:
                        break
                else:
                    self.fail("검사할 행을 받지 못했습니다")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("SELECT _oneploom_content_value(1)")
            self.assertEqual(database_fingerprint(db, handoff_id="handoff-a"), before)

    def test_backup_has_same_content_and_fingerprint(self):
        expected = self.fingerprint()
        backup_database(self.source, self.target, db_id="content-db")
        self.assertEqual(self.fingerprint(path=self.target), expected)
        with self.tx() as source, self.tx(path=self.target) as target:
            self.assertEqual(list(iter_database_content(source)), list(iter_database_content(target)))

    def test_only_current_handoff_row_is_excluded_from_fingerprint(self):
        before = self.fingerprint()
        with self.tx(write=True) as db:
            full_before = list(iter_database_content(db))
            self.add_handoff(db)
            self.assertNotEqual(list(iter_database_content(db)), full_before)
        self.assertEqual(self.fingerprint(), before)
        # 직렬화만 검사하도록 합성 인계 행을 직접 바꾼다. 일반 저장은 인계 중 차단된다.
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE handoffs SET state='received',receipt_id='receipt-a',receipt_json='{}' WHERE attempt_id='handoff-a'")
        self.assertEqual(self.fingerprint(), before)

    def test_current_attempt_is_still_part_of_fingerprint(self):
        before = self.fingerprint()
        with self.tx(write=True) as db:
            db.execute("UPDATE attempts SET reason='changed',revision=revision+1 WHERE id='handoff-a'")
        self.assertNotEqual(self.fingerprint(), before)

    def test_other_handoff_row_is_not_excluded(self):
        with self.tx(write=True) as db:
            self.add_attempt(db, "handoff-b", 2)
            self.add_handoff(db, "handoff-b")
        before = self.fingerprint()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE handoffs SET state='received',receipt_id='receipt-b',receipt_json='{}' WHERE attempt_id='handoff-b'")
        self.assertNotEqual(self.fingerprint(), before)

    def test_metadata_and_non_handoff_records_are_part_of_fingerprint(self):
        before = self.fingerprint()
        with self.tx(write=True) as db:
            db.execute("UPDATE sample SET value='changed' WHERE id=1")
        changed = self.fingerprint()
        self.assertNotEqual(changed, before)
        with self.tx() as db:
            # DB 식별자는 불변이다. 변경하지 않고 유일하게 metadata에 있는 값의 포함을 확인한다.
            self.assertIn(b'["text","content-db"]', b"".join(iter_database_content(db, handoff_id="handoff-a")))

    def test_rows_inserted_in_different_order_have_same_content(self):
        with self.tx(write=True) as db:
            db.executemany("INSERT INTO sample VALUES(?,?)", [(2, "second"), (3, "third")])
        before = self.fingerprint()
        with self.tx(write=True) as db:
            rows = db.execute("SELECT * FROM sample ORDER BY id DESC").fetchall()
            db.execute("DELETE FROM sample")
            db.executemany("INSERT INTO sample VALUES(?,?)", rows)
        self.assertEqual(self.fingerprint(), before)

    def test_nullable_composite_keys_do_not_leave_order_ambiguous(self):
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE pairs(a TEXT,b TEXT,value,PRIMARY KEY(a,b))")
            db.executemany("INSERT INTO pairs VALUES(NULL,NULL,?)", [("z",), ("a",), ("same",), ("same",)])
        before = self.fingerprint()
        with self.tx(write=True) as db:
            rows = db.execute("SELECT * FROM pairs ORDER BY rowid DESC").fetchall()
            db.execute("DELETE FROM pairs")
            db.executemany("INSERT INTO pairs VALUES(?,?,?)", rows)
        self.assertEqual(self.fingerprint(), before)

    def test_keyless_nocase_values_and_numeric_types_have_stable_order(self):
        values = [("a",), ("A",), (1,), (1.0,), (None,), (b"1",)]
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE records(value COLLATE NOCASE)")
            db.executemany("INSERT INTO records VALUES(?)", values)
        before = self.fingerprint()
        with self.tx(write=True) as db:
            db.execute("DELETE FROM records")
            db.executemany("INSERT INTO records VALUES(?)", reversed(values))
        self.assertEqual(self.fingerprint(), before)

    def test_rowid_named_columns_and_without_rowid_tables_are_supported(self):
        with self.tx(write=True) as db:
            db.execute('CREATE TABLE identifiers(rowid,_rowid_,oid)')
            db.execute("INSERT INTO identifiers VALUES('a',1,x'00')")
            db.execute('CREATE TABLE "quote""table"(a TEXT,b INTEGER,PRIMARY KEY(a,b)) WITHOUT ROWID')
            db.execute('INSERT INTO "quote""table" VALUES(?,?)', ("한글", 2))
        backup_database(self.source, self.target, db_id="content-db")
        self.assertEqual(self.fingerprint(), self.fingerprint(path=self.target))

    def test_storage_classes_are_not_conflated(self):
        results = []
        for value in (1, 1.0, "1", b"1", None, "", b""):
            with self.subTest(value=value):
                with self.tx(write=True) as db:
                    db.execute("UPDATE sample SET value=? WHERE id=1", (value,))
                results.append(self.fingerprint())
        self.assertEqual(len(set(results)), len(results))

    def test_large_integers_and_exact_real_values_remain_distinct(self):
        results = []
        for value in (-(2**63), 2**63 - 1, 0.1, 0.10000000000000002, float("inf"), -float("inf")):
            with self.subTest(value=value):
                with self.tx(write=True) as db:
                    db.execute("UPDATE sample SET value=? WHERE id=1", (value,))
                results.append(self.fingerprint())
        self.assertEqual(len(set(results)), len(results))

    def test_signed_zero_keeps_exact_value_with_stable_row_order(self):
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE zeros(value)")
            db.executemany("INSERT INTO zeros VALUES(?)", [(-0.0,), (0.0,)])
        before = self.fingerprint()
        with self.tx(write=True) as db:
            db.execute("DELETE FROM zeros")
            db.executemany("INSERT INTO zeros VALUES(?)", [(0.0,), (-0.0,)])
        self.assertEqual(self.fingerprint(), before)
        with self.tx(write=True) as db:
            db.execute("DELETE FROM zeros")
            db.executemany("INSERT INTO zeros VALUES(?)", [(0.0,), (0.0,)])
        self.assertNotEqual(self.fingerprint(), before)

    def test_row_and_value_boundaries_cannot_be_concatenated_ambiguously(self):
        results = []
        values = (("ab", "c"), ("a", "bc"), ('["null"]\n', ""), ("한글\x00", "끝"))
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE boundaries(a,b)")
        for pair in values:
            with self.tx(write=True) as db:
                db.execute("DELETE FROM boundaries")
                db.execute("INSERT INTO boundaries VALUES(?,?)", pair)
            results.append(self.fingerprint())
        self.assertEqual(len(set(results)), len(results))

    def test_schema_indexes_views_and_triggers_are_included(self):
        statements = (
            "CREATE TABLE empty_table(value)",
            "CREATE INDEX sample_value ON sample(value)",
            "CREATE VIEW sample_view AS SELECT id FROM sample",
            "CREATE TRIGGER sample_insert AFTER INSERT ON sample BEGIN SELECT 1; END",
        )
        before = self.fingerprint()
        for sql in statements:
            with self.subTest(sql=sql):
                with self.tx(write=True) as db:
                    db.execute(sql)
                after = self.fingerprint()
                self.assertNotEqual(after, before)
                before = after

    def test_temp_table_does_not_shadow_main_content(self):
        with self.tx(write=True) as db:
            before = database_fingerprint(db, handoff_id="handoff-a")
            db.execute("CREATE TEMP TABLE sample(unrelated)")
            db.execute("INSERT INTO temp.sample VALUES('PRIVATE_VALUE')")
            db.execute("CREATE TEMP TABLE attempts(id)")
            self.assertEqual(database_fingerprint(db, handoff_id="handoff-a"), before)

    def test_generated_columns_are_not_silently_omitted(self):
        with self.tx(write=True) as db:
            db.execute("CREATE TABLE generated(a INTEGER,b INTEGER GENERATED ALWAYS AS (a+1) STORED)")
            db.execute("INSERT INTO generated(a) VALUES(9)")
            records = b"".join(iter_database_content(db))
            self.assertIn(b'[["text","row"],["integer","9"],["integer","10"]]', records)

    def test_large_table_includes_last_row_and_binary_data(self):
        with self.tx(write=True) as db:
            db.executemany("INSERT INTO sample VALUES(?,?)", ((i, bytes(range(256))) for i in range(2, 2002)))
        before = self.fingerprint()
        with self.tx(write=True) as db:
            db.execute("UPDATE sample SET value=? WHERE id=2001", (b"changed-tail",))
        self.assertNotEqual(self.fingerprint(), before)

    def test_invalid_or_missing_handoff_id_is_rejected(self):
        before = self.files()
        for value, reason in ((None, "invalid_handoff_request"), ("", "invalid_handoff_request"),
                              ("x\n", "invalid_handoff_request"), ("missing", "handoff_not_prepared")):
            with self.subTest(value=value):
                with self.assertRaises(Problem) as caught:
                    with self.tx() as db:
                        database_fingerprint(db, handoff_id=value)
                self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.files(), before)

    def test_other_attempt_kind_cannot_be_used_as_exclusion(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('maintenance-a','task-a','maintenance','사본 준비','{}','{}','2026-12-04 00:00:00')")
            self.add_attempt(db, "backup-a", 2, "backup", "maintenance-a")
        with self.assertRaises(Problem) as caught:
            with self.tx() as db:
                database_fingerprint(db, handoff_id="backup-a")
        self.assertEqual(caught.exception.reason, "handoff_not_prepared")

    def test_ended_attempt_cannot_recreate_old_baseline(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE attempts SET state='ended',ended_at='2026-12-04 01:00:00',revision=revision+1 "
                       "WHERE id='handoff-a'")
        with self.assertRaises(Problem) as caught:
            self.fingerprint()
        self.assertEqual(caught.exception.reason, "handoff_not_prepared")

    def test_connection_without_transaction_is_rejected(self):
        with closing(sqlite3.connect(self.source, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                list(iter_database_content(db))
            self.assertEqual(caught.exception.reason, "state_transaction_required")

    def test_converting_factories_are_rejected(self):
        for attribute, value in (("row_factory", sqlite3.Row), ("text_factory", bytes)):
            with self.subTest(attribute=attribute):
                with self.assertRaises(Problem) as caught:
                    with self.tx() as db:
                        setattr(db, attribute, value)
                        database_fingerprint(db, handoff_id="handoff-a")
                self.assertEqual(caught.exception.reason, "invalid_state_reader")

    def test_invalid_utf8_is_not_replaced_or_reported_as_complete(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE sample SET value=CAST(x'80' AS TEXT) WHERE id=1")
        before = self.files()
        with self.assertRaises(Problem) as caught:
            self.fingerprint()
        self.assertEqual(caught.exception.reason, "state_database_failed")
        self.assertEqual(self.files(), before)

    def test_interrupted_query_does_not_return_partial_fingerprint(self):
        before = self.files()
        with self.assertRaises(Problem) as caught:
            with self.tx() as db:
                db.set_progress_handler(lambda: 1, 1)
                try:
                    database_fingerprint(db, handoff_id="handoff-a")
                finally:
                    db.set_progress_handler(None, 0)
        self.assertEqual(caught.exception.reason, "state_database_failed")
        self.assertEqual(self.files(), before)
