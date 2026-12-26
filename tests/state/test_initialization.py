"""새 제품 DB의 첫 기록, 중단과 기존 파일 보존을 실제 Windows에서 검사한다."""

from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.plans.models import TaskPlan
from oneploom.errors import Problem
from oneploom.platforms.windows.files import directory_identity
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database


def task_plan(**changes):
    values = dict(task_id="task-a", plan_id="plan-a", target={"project_id": "sample"},
                  request={"operation": "wiki.connect"}, reason="WIKI 연결 준비",
                  context={"revision": 0}, details={"wiki_path": "D:\\wiki"})
    return TaskPlan(**(values | changes))


@unittest.skipUnless(os.name == "nt", "실제 Windows의 최초 제품 DB 생성")
class DatabaseInitializationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-init-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "첫 기록 # 10%.db"
        self.task = task_plan()

    def initialize(self, **options):
        return initialize_database(self.path, **({"db_id": "initial-db", "task": self.task} | options))

    def tx(self, **options):
        return transaction(self.path, db_id="initial-db", schema_version=SCHEMA_VERSION, **options)

    def test_full_schema_and_first_records_are_visible_after_reopen(self):
        self.initialize()
        with self.tx() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT db_id, schema_version FROM metadata").fetchone(),
                             ("initial-db", 1))  # 첫 배포 형식의 고정 기대값이다.
            self.assertEqual(db.execute("SELECT id, current_change_plan_id, revision FROM tasks").fetchone(),
                             (self.task.task_id, None, 0))
            self.assertEqual(db.execute("SELECT id, task_id, kind, previous_id FROM plans").fetchone(),
                             (self.task.plan_id, self.task.task_id, "change", None))
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM current_connection").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT created_at FROM tasks").fetchone(),
                             db.execute("SELECT created_at FROM plans").fetchone())
        self.assertEqual({p.name for p in self.root.iterdir()}, {self.path.name})

    def test_internal_preparation_uses_same_transaction_and_returns_after_reopen(self):
        calls = []
        def prepare(db):
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchall(), [(self.task.task_id,)])
            db.execute("INSERT INTO current_connection(singleton,project_id,project_root,revision,project_identity) "
                       "VALUES(1,'sample',?,0,?)", (str(self.root), directory_identity(self.root)))
            calls.append(db)
            return "prepared"
        self.assertEqual(self.initialize(prepare=prepare), "prepared")
        self.assertEqual(len(calls), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            calls[0].execute("SELECT 1")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT revision FROM current_connection").fetchone(), (0,))

    def test_invalid_preparation_function_stops_before_file_creation(self):
        for value in (False, "prepare", {}):
            with self.subTest(value=value):
                with self.assertRaises(Problem) as error:
                    self.initialize(prepare=value)
                self.assertEqual(error.exception.reason, "invalid_task_request")
                self.assertFalse(self.path.exists())

    def test_preparation_cannot_rewrite_the_first_plan(self):
        def prepare(db):
            db.execute("UPDATE plans SET reason='changed' WHERE id=?", (self.task.plan_id,))
        with self.assertRaises(Problem) as error:
            self.initialize(prepare=prepare)
        self.assertEqual(error.exception.reason, "state_constraint_failed")
        # 기존 계획 불변 제약이 COMMIT 전에 거부하므로 앞선 구조/첫 기록도 취소된다.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [])

    def test_schema_can_resolve_all_declared_tables_views_and_foreign_keys(self):
        self.initialize()
        with self.tx() as db:
            objects = db.execute("SELECT type, name FROM sqlite_schema WHERE type IN ('table', 'view')").fetchall()
            tables = {name for kind, name in objects if kind == "table"}
            self.assertEqual(len(tables), 60)
            self.assertTrue({"followup_tasks", "followup_sessions", "followup_registry"} <= tables)
            self.assertIn("wiki_creations", tables)
            self.assertTrue({"harness_detachments", "harness_release", "harness_updates", "harness_images", "harness_events"} <= tables)
            self.assertIn("project_moves", tables)
            self.assertTrue({"git_settings", "git_local_only", "issue_requests", "pr_work", "pr_requests"} <= tables)
            self.assertEqual([row[1] for row in db.execute("PRAGMA table_info(git_local_only)")], ["role"])
            self.assertEqual([row[1] for row in db.execute("PRAGMA table_info(pr_requests)")],
                             ["fingerprint", "work_id"])
            self.assertIn("document_reviews", tables)
            self.assertEqual([row[1] for row in db.execute("PRAGMA table_info(document_reviews)")],
                             ["selection", "context_hash", "head_oid", "pending_hash", "documents_hash"])
            self.assertFalse(tables & {"requirement_analyses", "document_analyses",
                                       "reconstruction_chats", "reconstruction_parts"})
            self.assertTrue({"command_cleanup_observations", "handoff_cleanup", "handoff_cleanup_observations"} <= tables)
            self.assertTrue({"backup_repairs", "repair_candidates", "repair_observations", "file_edits"} <= tables)
            for kind, name in objects:
                with self.subTest(name=name):
                    # 이름은 제품 DDL에서 읽은 값이며 외부 입력을 SQL에 넣지 않는다.
                    quoted = '"' + name.replace('"', '""') + '"'
                    db.execute(f"SELECT * FROM {quoted} LIMIT 0")
                    if kind == "table":
                        for foreign_key in db.execute(f"PRAGMA foreign_key_list({quoted})"):
                            self.assertIn(foreign_key[2], tables)

    def test_existing_empty_invalid_valid_file_or_directory_is_never_reinitialized(self):
        for kind in ("empty", "invalid", "valid", "directory"):
            with self.subTest(kind=kind):
                self.path = self.root / kind
                if kind == "directory":
                    self.path.mkdir()
                elif kind == "valid":
                    self.initialize()
                else:
                    self.path.write_bytes(b"" if kind == "empty" else b"keep original")
                before = self.path.read_bytes() if self.path.is_file() else None
                with self.assertRaises(Problem):
                    self.initialize()
                self.assertEqual(self.path.read_bytes() if self.path.is_file() else None, before)

    def test_resource_failure_at_each_sql_file_stops_before_database_creation(self):
        read = Path.read_text
        failures = (FileNotFoundError("missing resource"), PermissionError("denied resource"),
                    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid resource"))
        for name in ("schema.sql", "connection.sql", "plan_decisions.sql", "repair.sql", "registration.sql",
                     "file_edits.sql", "harness.sql", "handoff_cleanup.sql", "document_reviews.sql", "followup.sql"):
            for failure in failures:
                with self.subTest(name=name, failure=type(failure).__name__):
                    def unavailable(path, *args, **kwargs):
                        if path.name == name:
                            raise failure
                        return read(path, *args, **kwargs)
                    with patch("pathlib.Path.read_text", unavailable), self.assertRaises(Problem) as caught:
                        self.initialize()
                    self.assertEqual(caught.exception.reason, "state_schema_unavailable")
                    self.assertEqual(list(self.root.iterdir()), [])

    def test_schema_resources_are_resolved_from_the_package_not_working_directory(self):
        source = Path(__file__).resolve().parents[2]
        # 현재 작업 폴더에 같은 이름의 잘못된 SQL이 있어도 제품 정의만 읽어야 한다.
        for name in ("schema.sql", "connection.sql", "plan_decisions.sql", "repair.sql", "registration.sql",
                     "file_edits.sql", "harness.sql", "handoff_cleanup.sql", "document_reviews.sql", "followup.sql"):
            (self.root / name).write_text("INVALID SQL;", encoding="utf-8")
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan
initialize_database(Path(sys.argv[2]), db_id='initial-db', task=task_plan())
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(source), str(self.path)],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchall(), [(self.task.task_id,)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        for name in ("schema.sql", "connection.sql", "plan_decisions.sql", "repair.sql"):
            self.assertEqual((self.root / name).read_text(encoding="utf-8"), "INVALID SQL;")

    def test_invalid_input_leaves_no_file(self):
        for options in ({"db_id": ""}, {"db_id": "\ud800"}, {"task": None},
                        {"task": replace(self.task, target={1: "not a string key"})}):
            with self.subTest(options=options), self.assertRaises(Problem):
                self.initialize(**options)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_sqlite_python_or_schema_is_reported_before_file_creation(self):
        for failure in (patch.dict(sys.modules, {"sqlite3": None}),
                        patch("oneploom.state.database.sys.version_info", (3, 11, 9)),
                        patch("pathlib.Path.read_text", side_effect=FileNotFoundError)):
            with failure, self.assertRaises(Problem):
                self.initialize()
            self.assertEqual(list(self.root.iterdir()), [])

    def test_failure_in_middle_of_ddl_rolls_back_structure_and_preserves_file(self):
        read_text = Path.read_text

        def broken_schema(path, **options):
            content = read_text(path, **options)
            return content + "\nINVALID SQL;" if path.name == "connection.sql" else content

        with patch("pathlib.Path.read_text", broken_schema), self.assertRaises(Problem) as caught:
            self.initialize()
        self.assertEqual(caught.exception.reason, "state_database_failed")
        self.assert_uninitialized()

    def assert_uninitialized(self):
        self.assertTrue(self.path.is_file())
        with self.assertRaises(Problem):
            with self.tx():
                self.fail("incomplete initialization accepted")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, autocommit=True)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [])
        before = self.path.read_bytes()
        with self.assertRaises(Problem):
            self.initialize()
        self.assertEqual(self.path.read_bytes(), before)

    def test_record_failure_or_interrupt_rolls_back_ddl_and_all_first_rows(self):
        connect = sqlite3.connect
        for index, failure in enumerate((sqlite3.OperationalError("injected"), KeyboardInterrupt(), SystemExit(4))):
            class FailingRecord(sqlite3.Connection):
                def execute(self, sql, parameters=()):
                    if sql.startswith("INSERT INTO plans"):
                        raise failure
                    return super().execute(sql, parameters)

            self.path = self.root / f"failure-{index}.db"
            expected = Problem if isinstance(failure, sqlite3.Error) else type(failure)
            with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=FailingRecord, **kw)):
                with self.assertRaises(expected):
                    self.initialize()
            self.assert_uninitialized()

    def test_commit_failure_is_not_success_and_keeps_file(self):
        connect = sqlite3.connect

        class FailingCommit(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("injected")
                return super().execute(sql, parameters)

        with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=FailingCommit, **kw)):
            with self.assertRaises(Problem) as caught:
                self.initialize()
        self.assertEqual(caught.exception.reason, "state_commit_failed")
        self.assert_uninitialized()

    def test_close_failure_after_commit_requires_reading_existing_records(self):
        connect = sqlite3.connect

        class FailingClose(sqlite3.Connection):
            def close(self):
                super().close()
                raise sqlite3.OperationalError("injected")

        with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=FailingClose, **kw)):
            with self.assertRaises(Problem) as caught:
                self.initialize()
        self.assertEqual(caught.exception.reason, "state_close_failed")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchall(), [(self.task.task_id,)])
        with self.assertRaises(Problem):
            self.initialize()

    def test_final_reopen_failure_does_not_delete_committed_records(self):
        with patch("oneploom.state.initialization.transaction", side_effect=Problem("injected", "injected")):
            with self.assertRaises(Problem):
                self.initialize()
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM plans").fetchall(), [(self.task.plan_id,)])

    def test_initialization_race_does_not_merge_unexpected_structure(self):
        from oneploom.state.database import _open_transaction
        from contextlib import contextmanager

        @contextmanager
        def competing_writer(path, *, write):
            # 빈 대상 확인 뒤 실제 SQLite 연결 직전에 들어온 쓰기도 기존 검사가 거부한다.
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, autocommit=True)) as db:
                db.execute("CREATE TABLE competing(value)")
            with _open_transaction(path, write=write) as db:
                yield db

        with patch("oneploom.state.initialization._open_transaction", competing_writer):
            with self.assertRaises(Problem) as caught:
                self.initialize()
        self.assertEqual(caught.exception.reason, "state_initialization_conflict")
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [("competing",)])

    def test_abrupt_exit_before_and_after_first_commit(self):
        script = """
import os, sqlite3, sys
from pathlib import Path
from unittest.mock import patch
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan
original = sqlite3.connect
class Interrupted(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sys.argv[2] == 'before' and sql.startswith('INSERT INTO plans'):
            # 실제 journal을 남기기 위한 시험 자료. 제품 저장 한도가 아니다.
            super().execute('CREATE TABLE interrupted_payload(value)')
            super().execute('INSERT INTO interrupted_payload VALUES(zeroblob(?))', (4 * 1024 * 1024,))
            os._exit(17)
        result = super().execute(sql, parameters)
        if sys.argv[2] == 'after' and sql == 'COMMIT':
            os._exit(18)
        return result
with patch('sqlite3.connect', side_effect=lambda *a, **kw: original(*a, factory=Interrupted, **kw)):
    initialize_database(Path(sys.argv[1]), db_id='initial-db', task=task_plan())
"""
        for point, code in (("before", 17), ("after", 18)):
            self.path = self.root / f"exit-{point}.db"
            result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.path), point],
                                    cwd=Path(__file__).resolve().parents[2], capture_output=True,
                                    text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertTrue(self.path.is_file())
            with self.assertRaises(Problem):
                self.initialize()
            if point == "before":
                # 시험 소유 DB만 SQLite로 복구해 미확정 DDL까지 롤백됐는지 대조한다.
                journal = Path(str(self.path) + "-journal")
                self.assertTrue(journal.is_file())
                with self.assertRaises(Problem):
                    with self.tx():
                        self.fail("interrupted database accepted")
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, autocommit=True)) as db:
                    self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [])
            else:
                with self.tx() as db:
                    self.assertEqual(db.execute("SELECT id FROM tasks").fetchall(), [(self.task.task_id,)])
                    self.assertEqual(db.execute("SELECT id FROM plans").fetchall(), [(self.task.plan_id,)])


if __name__ == "__main__":
    unittest.main()
