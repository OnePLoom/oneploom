"""파일 관측과 DB 연결 관측의 관계, 복원과 완료 제약을 제품 DDL로 확인한다.

이 파일의 보고서/검사 참조는 DB 관계용 합성 입력이며 외부 파일 검증 결과가 아니다.
"""

import os
import sqlite3
import unittest

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest, PlanChange, PlanUnit, TaskPlan, VerificationPlan
from oneploom.plans.review import save_review
from oneploom.plans.store import prepare_plan
from oneploom.projects.changes import apply_connection
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "Windows 제품 DB의 변경 관측 제약")
class EffectConstraintsTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.prepared = self.prepare()

    def attempt(self, db, *, ident="apply-a", kind="apply", restore_of=None, plan="connect-plan",
                task="connect-task", unit="connection", change="connection-settings", sequence=1):
        db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,restore_of,sequence,input_json,state,reason,created_at) "
                   "VALUES(?,?,?,?,?,?,?,'{}','prepared','constraint fixture','now')",
                   (ident, task, plan, kind, unit, restore_of, sequence))
        db.execute("INSERT INTO attempt_changes VALUES(?,?,?,?)", (ident, plan, unit, change))

    def end(self, db, ident="apply-a", plan="connect-plan"):
        db.execute("UPDATE attempts SET state='ended',ended_at='now',revision=revision+1 WHERE id=?", (ident,))
        db.execute("INSERT INTO artifacts VALUES(?,?,?,'assessment','state','report.json',?)",
                   (ident + "-report", plan, ident, "a" * 64))

    def apply(self):
        with self.tx(write=True) as db:
            save_review(db, self.prepared, [DecisionRequest("approved", "connect-task", "connect-plan")],
                        decision="approved", evidence={"channel": "terminal", "response": "y"})
            apply_connection(db, self.root, self.prepared, decision_id="approved", attempt_id="apply-a")

    def test_connection_cannot_be_proved_by_file_observations(self):
        with self.tx(write=True) as db:
            self.attempt(db)
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                db.execute("INSERT INTO attempt_files(attempt_id,change_id,slot,task_id,write_order,root,path,"
                           "before_presence,after_presence,after_sha256,observation) "
                           "VALUES('apply-a','connection-settings','target','connect-task',1,'state','state.db','missing','file',?,'pending')",
                           ("a" * 64,))
            self.assertIn("파일 변경만", str(caught.exception))

    def test_completed_attempt_without_connection_observation_cannot_finish_unit(self):
        with self.tx(write=True) as db:
            self.attempt(db)
            self.end(db)
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                db.execute("INSERT INTO unit_outcomes VALUES('apply-a','completed','apply-a-report','now')")
            self.assertIn("반영 관측", str(caught.exception))

    def test_observation_requires_current_value_and_original_plan_values(self):
        from oneploom.plans.validation import json_object
        import json
        scope = json.loads(self.prepared.scope_json)["plans"][0]
        before = json_object(scope["change"]["context"]["before"])
        after = json_object(scope["change"]["details"]["after"])
        with self.tx(write=True) as db:
            self.attempt(db)
            sql = "INSERT INTO attempt_connections VALUES('apply-a','connection-settings',?,?,?,?)"
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, (3, 4, before, after))
            db.execute("UPDATE current_connection SET wiki_path=?,revision=4", (str(self.wiki),))
            for values in ((2, 4, before, after), (3, 4, "{}", after), (3, 4, before, "{}"),
                           (3, 4, before, '[]'), (3, 4, before, 'broken'), (3, 4, before, before)):
                with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql, values)
            db.execute(sql, (3, 4, before, after))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, (3, 4, before, after))

    def test_restoration_uses_original_values_and_advances_revision(self):
        self.apply()
        with self.tx(write=True) as db:
            original = db.execute("SELECT before_json,after_json FROM attempt_connections WHERE attempt_id='apply-a'").fetchone()
            self.attempt(db, ident="restore-a", kind="restore", restore_of="apply-a", sequence=2)
            db.execute("UPDATE current_connection SET wiki_path=?,revision=5", (str(self.old),))
            db.execute("INSERT INTO attempt_connections VALUES('restore-a','connection-settings',4,5,?,?)", (original[1], original[0]))
            self.end(db, "restore-a")
            self.assertEqual(db.execute("SELECT after_revision FROM attempt_connections ORDER BY after_revision").fetchall(), [(4,), (5,)])
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                db.execute("INSERT INTO unit_outcomes VALUES('restore-a','restored','restore-a-report','now')")
            self.assertIn("필수 검사", str(caught.exception))

    def test_restore_cannot_overwrite_a_later_connection_change(self):
        self.apply()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path='D:/later',revision=5")
        before = self.files()
        with self.assertRaises(Problem) as caught:
            with self.tx(write=True) as db:
                original = db.execute("SELECT before_json,after_json FROM attempt_connections WHERE attempt_id='apply-a'").fetchone()
                self.attempt(db, ident="restore-a", kind="restore", restore_of="apply-a", sequence=2)
                db.execute("UPDATE current_connection SET wiki_path=?,revision=6", (str(self.old),))
                db.execute("INSERT INTO attempt_connections VALUES('restore-a','connection-settings',5,6,?,?)", (original[1], original[0]))
        self.assertEqual(caught.exception.reason, "state_constraint_failed")
        self.assertEqual(self.files(), before)

    def test_file_change_still_requires_its_matched_file_observation(self):
        with self.tx(write=True) as db:
            prepare_plan(db, TaskPlan("file-task", "file-plan", {}, {}, "file fixture", {}, {}), revision=0,
                         verification=VerificationPlan("file-checks", "no extra checks", {}, {}, ()),
                         units=(PlanUnit("file-unit", "required", "not_required", "not_required", {},
                                         (PlanChange("file-change", 0, "create", {}),)),))
            self.attempt(db, plan="file-plan", task="file-task", unit="file-unit", change="file-change")
            self.end(db, plan="file-plan")
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                db.execute("INSERT INTO unit_outcomes VALUES('apply-a','completed','apply-a-report','now')")
            self.assertIn("반영 관측", str(caught.exception))

    def test_file_change_cannot_use_a_connection_observation(self):
        with self.tx(write=True) as db:
            prepare_plan(db, TaskPlan("file-task", "file-plan", {"project_id": "project-a"}, {}, "file fixture", {}, {}),
                         revision=0, verification=VerificationPlan("file-checks", "no extra checks", {}, {}, ()),
                         units=(PlanUnit("file-unit", "required", "not_required", "not_required", {},
                                         (PlanChange("file-change", 0, "modify", {}),)),))
            self.attempt(db, plan="file-plan", task="file-task", unit="file-unit", change="file-change")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO attempt_connections VALUES('apply-a','file-change',3,4,'{}','{\"wiki_path\":\"D:/next\"}')")
