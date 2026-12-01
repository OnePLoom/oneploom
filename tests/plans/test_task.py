"""첫 작업/계획의 중복, 충돌과 확정 뒤 보존을 제품 스키마로 검사한다."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from oneploom.plans.models import DecisionRequest
from oneploom.plans.store import prepare_task, save_decisions
from oneploom.errors import Problem
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows 제품 DB의 작업과 계획")
class TaskPlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-task-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "state.db"
        self.task = task_plan()
        initialize_database(self.path, db_id="task-db", task=self.task)

    def tx(self, *, write=False):
        return transaction(self.path, db_id="task-db", schema_version=SCHEMA_VERSION, write=write)

    def test_another_task_can_use_the_same_database_without_reinitialization(self):
        other = task_plan(task_id="task-b", plan_id="plan-b")
        with self.tx(write=True) as db:
            self.assertEqual(prepare_task(db, other), "plan-b")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM tasks ORDER BY id").fetchall(), [("task-a",), ("task-b",)])
            self.assertEqual(db.execute("SELECT id FROM plans ORDER BY id").fetchall(), [("plan-a",), ("plan-b",)])

    def test_same_delivery_preserves_timestamps_progress_and_approval(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE tasks SET current_change_plan_id='plan-a', revision=revision+1 WHERE id='task-a'")
            save_decisions(db, [DecisionRequest("decision", "task-a", "plan-a")], operation="wiki.connect",
                           decision="approved", scope_hash="a" * 64,
                           evidence={"channel": "terminal", "response": "y"})
        before = self.path.read_bytes()
        with self.tx(write=True) as db:
            self.assertEqual(prepare_task(db, self.task), "plan-a")
        self.assertEqual(self.path.read_bytes(), before)

    def test_same_delivery_does_not_restore_an_old_current_plan(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE tasks SET current_change_plan_id='plan-a', revision=revision+1")
            db.execute("UPDATE tasks SET current_change_plan_id=NULL, revision=revision+1")
            prepare_task(db, self.task)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT current_change_plan_id, revision FROM tasks").fetchone(), (None, 2))

    def test_json_object_order_is_normalized_but_arrays_and_text_are_preserved(self):
        original = task_plan(task_id="b", plan_id="b", details={"z": [2, 1], "a": {"text": "한글", "empty": None}})
        same = replace(original, details={"a": {"empty": None, "text": "한글"}, "z": [2, 1]})
        with self.tx(write=True) as db:
            prepare_task(db, original)
            prepare_task(db, same)
        for value in ({"a": {"empty": None, "text": "한글"}, "z": [1, 2]},
                      {"a": {"empty": None, "text": "한글 "}, "z": [2, 1]}):
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    prepare_task(db, replace(original, details=value))
            self.assertEqual(caught.exception.reason, "task_conflict")
        with self.tx() as db:
            saved = db.execute("SELECT details_json FROM plans WHERE id='b'").fetchone()[0]
            self.assertEqual(json.loads(saved), original.details)

    def test_changed_task_plan_or_owner_does_not_overwrite_existing_rows(self):
        before = self.path.read_bytes()
        for change in ({"task_id": "other"}, {"plan_id": "other"}, {"target": {"project_id": "other"}},
                       {"request": {"operation": "other"}}, {"reason": "new"},
                       {"context": {"revision": 1}}, {"details": {"wiki_path": "E:\\wiki"}}):
            with self.subTest(change=change), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    prepare_task(db, replace(self.task, **change))
            self.assertEqual(caught.exception.reason, "task_conflict")
            self.assertEqual(self.path.read_bytes(), before)

    def test_partial_existing_task_is_not_filled_implicitly(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO tasks(id,target_json,request_json,created_at) VALUES('partial','{}','{}','observed')")
        before = self.path.read_bytes()
        with self.assertRaises(Problem):
            with self.tx(write=True) as db:
                prepare_task(db, task_plan(task_id="partial", plan_id="missing", target={}, request={}))
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_values_do_not_silently_coerce_or_drop_content(self):
        cycle = {}
        cycle["cycle"] = cycle
        values = ({"task_id": "bad\n"}, {"plan_id": ""}, {"reason": "\ud800"},
                  {"target": []}, {"target": {1: "integer key"}}, {"request": {"nested": {False: 1}}},
                  {"details": {"x": float("nan")}}, {"details": {"x": float("inf")}},
                  {"details": {"x": (1, 2)}}, {"context": {"x": b"bytes"}},
                  {"details": {"x": "\udfff"}}, {"details": cycle})
        before = self.path.read_bytes()
        for value in values:
            with self.subTest(fields=list(value)), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    prepare_task(db, replace(self.task, **value))
            self.assertEqual(caught.exception.reason, "invalid_task_request")
            self.assertEqual(self.path.read_bytes(), before)

    def test_requires_explicit_transaction(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                prepare_task(db, self.task)
            self.assertEqual(caught.exception.reason, "state_transaction_required")

    def test_failure_on_second_insert_rolls_back_new_task(self):
        with self.tx(write=True) as db:
            db.executescript("""
                CREATE TRIGGER reject_plan BEFORE INSERT ON plans BEGIN
                    SELECT RAISE(ABORT, 'injected');
                END;
            """)
        with self.assertRaises(Problem):
            with self.tx(write=True) as db:
                prepare_task(db, task_plan(task_id="b", plan_id="b"))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchall(), [("task-a",)])

    def add_unit(self, db, unit_id="unit"):
        db.execute("INSERT INTO units VALUES('plan-a', ?, 'required', 'undetermined', 'undetermined', '{}')", (unit_id,))

    def test_unpublished_draft_can_collect_units_but_cannot_receive_approval(self):
        with self.tx(write=True) as db:
            self.add_unit(db)
        with self.assertRaises(Problem) as caught:
            with self.tx(write=True) as db:
                save_decisions(db, [DecisionRequest("decision", "task-a", "plan-a")], operation="wiki.connect",
                               decision="approved", scope_hash="a" * 64,
                               evidence={"channel": "terminal", "response": "y"})
        self.assertEqual(caught.exception.reason, "plan_changed")

    def test_confirmed_plan_stays_frozen_after_current_reference_is_removed(self):
        statements = (
            "INSERT INTO units VALUES('plan-a','late','required','undetermined','undetermined','{}')",
            "INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json,candidate_id) VALUES('plan-a','late','unit',0,'modify','{}',NULL)",
            "INSERT INTO unit_dependencies VALUES('plan-a','unit','second')",
            "INSERT INTO unit_requirements VALUES('plan-a','unit','apply','verification','check')",
            "UPDATE plans SET reason='replacement' WHERE id='plan-a'",
            "DELETE FROM plans WHERE id='plan-a'",
            "UPDATE units SET completion_json='changed' WHERE plan_id='plan-a'",
            "DELETE FROM units WHERE plan_id='plan-a'",
        )
        with self.tx(write=True) as db:
            self.add_unit(db)
            self.add_unit(db, "second")
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('verification','task-a','verification','check','{}','{}','observed')")
            db.execute("INSERT INTO checks VALUES('verification','check','required','check','minimum','fresh','{}')")
            db.execute("UPDATE tasks SET current_change_plan_id='plan-a', revision=revision+1")
        for choice in ("approved", "cancelled"):
            previous = None if choice == "approved" else "approved"
            with self.tx(write=True) as db:
                db.execute("UPDATE tasks SET current_change_plan_id='plan-a', revision=revision+1")
                save_decisions(db, [DecisionRequest(choice, "task-a", "plan-a", previous)], operation="wiki.connect",
                               decision=choice, scope_hash="a" * 64, evidence={"channel": "terminal", "response": choice})
                db.execute("UPDATE tasks SET current_change_plan_id=NULL, revision=revision+1")
            before = self.path.read_bytes()
            for statement in statements:
                with self.subTest(choice=choice, statement=statement), self.assertRaises(Problem):
                    with self.tx(write=True) as db:
                        db.execute(statement)
                self.assertEqual(self.path.read_bytes(), before)

    def test_previous_plan_protection_and_same_task_foreign_keys_remain(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans(id,task_id,kind,previous_id,reason,context_json,details_json,created_at) "
                       "VALUES('next','task-a','change','plan-a','next','{}','{}','observed')")
            prepare_task(db, task_plan(task_id="b", plan_id="b"))
        with self.assertRaises(Problem):
            with self.tx(write=True) as db:
                self.add_unit(db)
        for statement in ("UPDATE tasks SET current_change_plan_id='b',revision=revision+1 WHERE id='task-a'",
                          "UPDATE tasks SET revision=revision+2 WHERE id='task-a'"):
            with self.subTest(statement=statement), self.assertRaises(Problem):
                with self.tx(write=True) as db:
                    db.execute(statement)
        with self.tx() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
