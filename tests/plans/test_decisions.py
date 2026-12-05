"""실제 Windows DB의 확인 이력과 묶음 저장. 최초 설치나 사용자 승인 UI 검사는 아니다."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tests.state.fixtures import empty_handoffs

from oneploom.plans.models import DecisionRequest
from oneploom.plans.store import save_decisions
from oneploom.errors import Problem
from oneploom.state.database import transaction


@unittest.skipUnless(os.name == "nt", "실제 Windows DB의 확인 저장과 프로세스 종료")
class PlanDecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-decisions-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "승인 # 10%.db"
        self.schema = (Path(__file__).resolve().parents[2] / "oneploom/state/sql/plan_decisions.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            # 확인 이력만 고립해 검사하는 부모 fixture다. 전체 결합은 test_task이 검사한다.
            db.executescript("""
                CREATE TABLE metadata(singleton INTEGER PRIMARY KEY, db_id TEXT, schema_version INTEGER);
                INSERT INTO metadata VALUES(1, 'decision-test', 1);
                CREATE TABLE tasks(id TEXT PRIMARY KEY, current_change_plan_id TEXT);
                CREATE TABLE plans(id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id), kind TEXT);
                INSERT INTO tasks VALUES('task-a', 'plan-a'), ('task-b', 'plan-b');
                INSERT INTO plans VALUES('plan-a', 'task-a', 'change'), ('plan-b', 'task-b', 'change');
            """)
            empty_handoffs(db)
            db.executescript(self.schema)
        self.first = DecisionRequest("decision-a", "task-a", "plan-a")
        self.second = DecisionRequest("decision-b", "task-b", "plan-b")

    def tx(self, *, write=False):
        return transaction(self.path, db_id="decision-test", schema_version=1, write=write)

    def save(self, requests=None, **options):
        values = dict(operation="wiki.connect", decision="approved", scope_hash="a" * 64,
                      evidence={"channel": "terminal", "response": "y"})
        values.update(options)
        with self.tx(write=True) as db:
            return save_decisions(db, [self.first] if requests is None else requests, **values)

    def rows(self):
        with self.tx() as db:
            return db.execute("SELECT * FROM plan_decisions ORDER BY plan_id, id").fetchall()

    def test_group_is_committed_and_visible_from_another_connection(self):
        result = self.save([self.first, self.second])
        self.assertEqual(result, {"plan-a": "decision-a", "plan-b": "decision-b"})
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row[3] for row in rows}, {"approved"})
        evidence = json.loads(rows[0][5])
        self.assertEqual(evidence["operation"], "wiki.connect")
        self.assertEqual(evidence["plans"], [{"task_id": "task-a", "plan_id": "plan-a"},
                                            {"task_id": "task-b", "plan_id": "plan-b"}])
        self.assertEqual(rows[0][5:], rows[1][5:])
        self.assertTrue(rows[0][6].endswith("Z"))

    def test_same_delivery_with_reordered_group_does_not_add_records(self):
        self.save([self.first, self.second], evidence={"channel": "agent", "response": "진행", "input_ref": "input-1"})
        before = self.path.read_bytes()
        result = self.save([self.second, self.first], evidence={"input_ref": "input-1", "response": "진행", "channel": "agent"})
        self.assertEqual(result, {"plan-a": "decision-a", "plan-b": "decision-b"})
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(len(self.rows()), 2)

    def test_cancellation_is_appended_and_old_approval_cannot_be_replayed(self):
        self.save()
        cancel = DecisionRequest("cancel-a", "task-a", "plan-a", self.first.id)
        self.save([cancel], decision="cancelled", evidence={"channel": "terminal", "response": "n"})
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.save()
        self.assertEqual(caught.exception.reason, "decision_changed")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({row[3] for row in self.rows()}, {"approved", "cancelled"})

    def test_new_choice_after_cancellation_must_reference_that_cancellation(self):
        self.save()
        cancel = DecisionRequest("cancel-a", "task-a", "plan-a", self.first.id)
        self.save([cancel], decision="cancelled")
        with self.assertRaises(Problem) as caught:
            self.save([DecisionRequest("again-a", "task-a", "plan-a", self.first.id)])
        self.assertEqual(caught.exception.reason, "decision_changed")
        self.save([DecisionRequest("again-a", "task-a", "plan-a", cancel.id)])
        self.assertEqual(len(self.rows()), 3)

    def test_same_id_with_changed_scope_operation_evidence_or_previous_is_rejected(self):
        self.save()
        for options in ({"scope_hash": "b" * 64}, {"operation": "install"}, {"decision": "cancelled"},
                        {"evidence": {"channel": "agent", "response": "y"}},
                        {"evidence": {"channel": "terminal", "response": "yes"}}):
            with self.subTest(options=options), self.assertRaises(Problem) as caught:
                self.save(**options)
            self.assertEqual(caught.exception.reason, "decision_conflict")
        with self.assertRaises(Problem) as caught:
            self.save([DecisionRequest(self.first.id, "task-a", "plan-a", "different")])
        self.assertEqual(caught.exception.reason, "decision_conflict")
        self.assertEqual(len(self.rows()), 1)

    def test_record_cannot_be_borrowed_by_another_task_or_plan(self):
        self.save()
        for request in (DecisionRequest("other", "task-b", "plan-a"),
                        DecisionRequest(self.first.id, "task-b", "plan-b")):
            with self.subTest(request=request), self.assertRaises(Problem):
                self.save([request])
        self.assertEqual(len(self.rows()), 1)

    def test_partial_replay_or_expansion_of_original_group_is_rejected(self):
        self.save([self.first, self.second])
        for group in ([self.first], [self.second]):
            with self.subTest(group=group), self.assertRaises(Problem) as caught:
                self.save(group)
            self.assertEqual(caught.exception.reason, "decision_conflict")
        self.assertEqual(len(self.rows()), 2)

    def test_replaced_plan_and_wrong_plan_kind_do_not_receive_confirmation(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plans VALUES('replacement', 'task-a', 'change')")
            db.execute("UPDATE tasks SET current_change_plan_id='replacement' WHERE id='task-a'")
            db.execute("UPDATE plans SET kind='verification' WHERE id='plan-b'")
        for request, reason in ((self.first, "plan_changed"), (self.second, "plan_mismatch"),
                                (DecisionRequest("x", "task-a", "missing"), "plan_mismatch")):
            with self.subTest(reason=reason), self.assertRaises(Problem) as caught:
                self.save([request])
            self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.rows(), [])

    def test_second_stale_plan_does_not_leave_first_approved(self):
        stale = DecisionRequest("new-b", "task-b", "plan-b", "missing")
        with self.assertRaises(Problem) as caught:
            self.save([self.first, stale])
        self.assertEqual(caught.exception.reason, "decision_changed")
        self.assertEqual(self.rows(), [])

    def test_sql_failure_in_second_insert_rolls_back_entire_group(self):
        with self.tx(write=True) as db:
            db.execute("CREATE TRIGGER reject_second BEFORE INSERT ON plan_decisions "
                       "WHEN NEW.plan_id='plan-b' BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with self.assertRaises(Problem) as caught:
            self.save([self.first, self.second])
        self.assertEqual(caught.exception.reason, "state_constraint_failed")
        self.assertEqual(self.rows(), [])

    def test_keyboard_interrupt_after_saving_rolls_back(self):
        with self.assertRaises(KeyboardInterrupt):
            with self.tx(write=True) as db:
                save_decisions(db, [self.first, self.second], operation="wiki.connect", decision="approved",
                               scope_hash="a" * 64, evidence={"channel": "terminal", "response": "y"})
                raise KeyboardInterrupt()
        self.assertEqual(self.rows(), [])

    def test_process_exit_before_and_after_commit_preserves_group_atomicity(self):
        source = """
import os, sys
from pathlib import Path
from oneploom.plans.models import DecisionRequest
from oneploom.plans.store import save_decisions
from oneploom.state.database import transaction
with transaction(Path(sys.argv[1]), db_id='decision-test', schema_version=1, write=True) as db:
    save_decisions(db, [DecisionRequest('decision-a','task-a','plan-a'),
                       DecisionRequest('decision-b','task-b','plan-b')], operation='wiki.connect',
                   decision='approved', scope_hash='a'*64, evidence={'channel':'terminal','response':'y'})
    if sys.argv[2] == 'before': os._exit(23)
os._exit(24)
"""
        for when, code, count in (("before", 23, 0), ("after", 24, 2)):
            with self.subTest(when=when):
                result = subprocess.run([sys.executable, "-B", "-c", source, str(self.path), when],
                                        cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=30)
                self.assertEqual(result.returncode, code, result.stderr.decode(errors="replace"))
                # 소유가 확인된 시험 DB다. 제품의 자동 복구 허가를 증명하는 검사는 아니다.
                with self.tx(write=True) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM plan_decisions").fetchone()[0], count)
        self.save([self.first, self.second])
        self.assertEqual(len(self.rows()), 2)

    def test_separate_connection_lock_and_late_choice_do_not_overwrite(self):
        source = """
import sys
from pathlib import Path
from oneploom.plans.models import DecisionRequest
from oneploom.plans.store import save_decisions
from oneploom.errors import Problem
from oneploom.state.database import transaction
try:
    with transaction(Path(sys.argv[1]), db_id='decision-test', schema_version=1, write=True) as db:
        save_decisions(db, [DecisionRequest('other-a','task-a','plan-a')], operation='wiki.connect',
                       decision='cancelled', scope_hash='a'*64, evidence={'channel':'terminal','response':'n'})
except Problem as e:
    print(e.reason)
    sys.exit(3)
"""
        with self.tx(write=True) as db:
            save_decisions(db, [self.first], operation="wiki.connect", decision="approved",
                           scope_hash="a" * 64, evidence={"channel": "terminal", "response": "y"})
            result = subprocess.run([sys.executable, "-B", "-c", source, str(self.path)],
                                    cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 3)
            self.assertEqual(result.stdout.strip(), b"state_busy")
        with self.assertRaises(Problem) as caught:
            self.save([DecisionRequest("other-a", "task-a", "plan-a")], decision="cancelled")
        self.assertEqual(caught.exception.reason, "decision_changed")
        self.assertEqual(len(self.rows()), 1)

    def test_invalid_input_creates_no_decision_and_does_not_echo_values(self):
        options = [{"requests": []}, {"requests": None}, {"requests": [None]},
                   {"requests": [self.first, self.first]}, {"operation": ""}, {"operation": "bad\nvalue"},
                   {"decision": "yes"}, {"scope_hash": "F" * 64}, {"scope_hash": "a" * 63},
                   {"evidence": {}}, {"evidence": {"channel": "terminal", "response": ""}},
                   {"evidence": {"channel": "terminal", "response": "x", "unknown": "PRIVATE-MARKER"}},
                   {"evidence": {"channel": "agent", "response": "\ud800"}},
                   {"evidence": {"channel": "agent", "response": "y", "input_ref": None}},
                   {"requests": [DecisionRequest("x", "task-a", "plan-a", "x")]},
                   {"requests": [DecisionRequest("\ud800", "task-a", "plan-a")]},
                   {"requests": [self.first, DecisionRequest("decision-a", "task-b", "plan-b")]}]
        for changed in options:
            values = dict(requests=[self.first], operation="wiki.connect", decision="approved",
                          scope_hash="a" * 64, evidence={"channel": "terminal", "response": "y"})
            values.update(changed)
            with self.subTest(changed=changed), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    save_decisions(db, **values)
            self.assertEqual(caught.exception.reason, "invalid_decision_request")
            self.assertNotIn("PRIVATE-MARKER", str(caught.exception))
        self.assertEqual(self.rows(), [])

    def test_no_transaction_or_read_only_connection_cannot_save(self):
        options = dict(operation="wiki.connect", decision="approved", scope_hash="a" * 64,
                       evidence={"channel": "terminal", "response": "y"})
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                save_decisions(db, [self.first], **options)
            self.assertEqual(caught.exception.reason, "state_transaction_required")
        with self.assertRaises(Problem):
            with self.tx() as db:
                save_decisions(db, [self.first], **options)
        self.assertEqual(self.rows(), [])

    def test_sql_prevents_forks_cross_plan_parents_and_history_edits(self):
        self.save([self.first, self.second])
        self.save([DecisionRequest("cancel-a", "task-a", "plan-a", self.first.id)], decision="cancelled")
        statements = [
            ("INSERT INTO plan_decisions VALUES(?, ?, ?, ?, ?, ?, ?)",
             ("second-root", "plan-a", None, "approved", "a" * 64, "{}", "now")),
            ("INSERT INTO plan_decisions VALUES(?, ?, ?, ?, ?, ?, ?)",
             ("fork", "plan-a", "decision-a", "approved", "a" * 64, "{}", "now")),
            ("INSERT INTO plan_decisions VALUES(?, ?, ?, ?, ?, ?, ?)",
             ("cross-plan", "plan-a", "decision-b", "approved", "a" * 64, "{}", "now")),
            ("UPDATE plan_decisions SET decision='approved' WHERE id='cancel-a'", ()),
            ("DELETE FROM plan_decisions WHERE id='cancel-a'", ()),
        ]
        for sql, params in statements:
            with self.subTest(sql=sql, params=params), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    db.execute(sql, params)
            self.assertEqual(caught.exception.reason, "state_constraint_failed")
        self.assertEqual(len(self.rows()), 3)

    def test_incomplete_group_is_not_silently_repaired(self):
        payload = json.dumps({"operation": "wiki.connect", "plans": [
            {"task_id": "task-a", "plan_id": "plan-a"}, {"task_id": "task-b", "plan_id": "plan-b"}],
            "input": {"channel": "terminal", "response": "y"}},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.tx(write=True) as db:
            db.execute("INSERT INTO plan_decisions VALUES(?, ?, ?, ?, ?, ?, ?)",
                       ("decision-a", "plan-a", None, "approved", "a" * 64, payload, "2026-01-01T00:00:00Z"))
        with self.assertRaises(Problem) as caught:
            self.save([self.first, self.second])
        self.assertEqual(caught.exception.reason, "incomplete_decision_group")
        self.assertEqual(len(self.rows()), 1)

    def test_bound_parameters_preserve_literal_identifiers(self):
        task = "task '; -- 한글"
        plan = "plan '; -- 한글"
        with self.tx(write=True) as db:
            db.execute("INSERT INTO tasks VALUES(?, ?)", (task, plan))
            db.execute("INSERT INTO plans VALUES(?, ?, 'change')", (plan, task))
        request = DecisionRequest("id '; -- 한글", task, plan)
        self.assertEqual(self.save([request]), {plan: request.id})
        self.assertEqual(len(self.rows()), 1)
