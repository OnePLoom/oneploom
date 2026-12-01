"""변경 단위/검사 의무의 원자적 준비, 재전달과 실패 보존을 Windows에서 확인한다."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.plans.models import DecisionRequest, PlanChange, PlanCheck, PlanUnit, VerificationPlan
from oneploom.plans.store import prepare_plan, prepare_task, save_decisions
from oneploom.errors import Problem
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


def verification_plan(**changes):
    def check(name):
        return PlanCheck(name, "required", "연결 값 재조회", "minimum", "fresh",
                         {"scope": ["state/current_connection"], "selection": {},
                          "exclusions": [], "command": None})
    values = dict(id="verify-a", reason="연결 적용/복원 확인", context={"revision": 0},
                  details={"change_kind": "wiki.connect"}, checks=(check("apply"), check("restore")))
    return VerificationPlan(**(values | changes))


def plan_units():
    connection = PlanUnit("connection", "required", "required", "required",
                          {"apply_reason": "새 연결 확인", "restore_reason": "이전 연결 확인"},
                          (PlanChange("wiki", 0, "modify", {"field": "wiki_path", "before": None, "after": "D:\\wiki"}),),
                          apply_checks=("apply",), restore_checks=("restore",))
    notice = PlanUnit("notice", "required", "not_required", "not_required",
                     {"apply_reason": "추가 변경 없음", "restore_reason": "변경 없음"}, (),
                     dependencies=("connection",))
    return (connection, notice)


@unittest.skipUnless(os.name == "nt", "실제 Windows 제품 DB의 계획 준비")
class PlanPreparationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-plan-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "state.db"
        self.task = task_plan()
        self.verification = verification_plan()
        self.units = plan_units()
        initialize_database(self.path, db_id="preparation-db", task=self.task)

    def tx(self, *, write=False):
        return transaction(self.path, db_id="preparation-db", schema_version=SCHEMA_VERSION, write=write)

    def prepare(self, db, **options):
        return prepare_plan(db, **(dict(task=self.task, revision=0, verification=self.verification,
                                       units=self.units) | options))

    def test_full_plan_publishes_only_after_all_units_and_checks_are_stored(self):
        with self.tx(write=True) as db:
            self.assertEqual(self.prepare(db), "plan-a")
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT current_change_plan_id,current_verification_plan_id,revision FROM tasks").fetchone(),
                             ("plan-a", "verify-a", 1))
            self.assertEqual(db.execute("SELECT id,kind FROM plans ORDER BY id").fetchall(),
                             [("plan-a", "change"), ("verify-a", "verification")])
            self.assertEqual(db.execute("SELECT unit_id,predecessor_id FROM unit_dependencies").fetchall(), [("notice", "connection")])
            self.assertEqual(db.execute("SELECT kind,verification_plan_id,check_id FROM unit_requirements ORDER BY kind").fetchall(),
                             [("apply", "verify-a", "apply"), ("restore", "verify-a", "restore")])
            self.assertEqual(json.loads(db.execute("SELECT details_json FROM changes").fetchone()[0]), self.units[0].changes[0].details)
            for name in ("plan_decisions", "attempts", "results", "current_connection"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {name}").fetchone(), (0,))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_another_first_plan_uses_existing_database(self):
        other = task_plan(task_id="task-b", plan_id="plan-b")
        with self.tx(write=True) as db:
            self.prepare(db)
            self.prepare(db, task=other, verification=verification_plan(id="verify-b"))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT id,current_change_plan_id FROM tasks ORDER BY id").fetchall(),
                             [("task-a", "plan-a"), ("task-b", "plan-b")])

    def test_same_delivery_and_reordered_lists_do_not_write_or_reset_progress(self):
        with self.tx(write=True) as db:
            self.prepare(db)
            save_decisions(db, [DecisionRequest("approved", "task-a", "plan-a")], operation="wiki.connect",
                           decision="approved", scope_hash="a" * 64, evidence={"channel": "terminal", "response": "y"})
            db.execute("UPDATE tasks SET revision=revision+1")
        before = self.path.read_bytes()
        with self.tx(write=True) as db:
            self.prepare(db, units=tuple(reversed(self.units)),
                         verification=replace(self.verification, checks=tuple(reversed(self.verification.checks))))
        self.assertEqual(self.path.read_bytes(), before)

    def test_changed_saved_content_is_rejected_without_new_rows(self):
        with self.tx(write=True) as db:
            self.prepare(db)
        before = self.path.read_bytes()
        changes = [dict(units=(replace(self.units[0], requirement="undetermined"), self.units[1])),
                   dict(units=(replace(self.units[0], completion={"reason": "different"}), self.units[1])),
                   dict(units=(replace(self.units[0], changes=(replace(self.units[0].changes[0], details={"field": "other"}),)), self.units[1])),
                   dict(units=(self.units[0], replace(self.units[1], dependencies=()))),
                   dict(verification=replace(self.verification, reason="different")),
                   dict(verification=replace(self.verification, context={"revision": 1})),
                   dict(verification=replace(self.verification, details={"change_kind": "other"})),
                   dict(verification=replace(self.verification, checks=(*self.verification.checks,
                        replace(self.verification.checks[0], id="extra"))))]
        for options in changes:
            with self.subTest(options=options), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    self.prepare(db, **options)
            self.assertEqual(caught.exception.reason, "plan_conflict")
            self.assertEqual(self.path.read_bytes(), before)

    def test_old_delivery_never_restores_current_references(self):
        with self.tx(write=True) as db:
            self.prepare(db)
            db.execute("UPDATE tasks SET current_change_plan_id=NULL,current_verification_plan_id=NULL,revision=revision+1")
        before = self.path.read_bytes()
        for revision in (0, 2):
            with self.subTest(revision=revision), self.assertRaises(Problem):
                with self.tx(write=True) as db:
                    self.prepare(db, revision=revision)
            self.assertEqual(self.path.read_bytes(), before)

    def test_stale_revision_rejects_initial_publication(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE tasks SET revision=revision+1")
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            with self.tx(write=True) as db:
                self.prepare(db)
        self.assertEqual(caught.exception.reason, "plan_changed")
        self.assertEqual(self.path.read_bytes(), before)

    def test_existing_partial_units_are_not_filled(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO units VALUES('plan-a','partial','required','undetermined','undetermined','{}')")
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            with self.tx(write=True) as db:
                self.prepare(db)
        self.assertEqual(caught.exception.reason, "plan_conflict")
        self.assertEqual(self.path.read_bytes(), before)

    def test_verification_id_owned_by_another_task_is_not_reused(self):
        with self.tx(write=True) as db:
            prepare_task(db, task_plan(task_id="other", plan_id="other"))
            db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('verify-a','other','verification','owned','{}','{}','observed')")
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            with self.tx(write=True) as db:
                self.prepare(db)
        self.assertEqual(caught.exception.reason, "plan_conflict")
        self.assertEqual(self.path.read_bytes(), before)

    def assert_invalid(self, options, reason="invalid_plan_request"):
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            with self.tx(write=True) as db:
                self.prepare(db, **options)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_requests_and_revision_are_rejected(self):
        for options in (dict(task={}), dict(verification={}), dict(units=[]), dict(units="connection"),
                        dict(units=[None]), dict(verification=replace(self.verification, id="plan-a")),
                        dict(verification=replace(self.verification, reason=" "))):
            with self.subTest(options=options):
                self.assert_invalid(options)
        for revision in (True, -1, 2**63 - 1, 0.0, "0", None):
            with self.subTest(revision=revision):
                self.assert_invalid(dict(revision=revision))

    def test_bad_or_duplicate_check_definitions_are_rejected(self):
        for changes in (dict(id=""), dict(id="bad\0id"), dict(requirement="skip"), dict(reason=""),
                        dict(stage="local"), dict(execution_policy="cached")):
            with self.subTest(changes=changes):
                self.assert_invalid(dict(verification=replace(self.verification,
                    checks=(replace(self.verification.checks[0], **changes), self.verification.checks[1]))))
        self.assert_invalid(dict(verification=replace(self.verification, checks=(self.verification.checks[0],)*2)))

    def test_duplicate_unit_ids_and_unknown_policies_are_rejected(self):
        self.assert_invalid(dict(units=(self.units[0], self.units[0])))
        for field in ("requirement", "apply_verification", "restore_verification"):
            with self.subTest(field=field):
                self.assert_invalid(dict(units=(replace(self.units[0], **{field: "skip"}), self.units[1])))

    def test_missing_self_duplicate_and_cyclic_dependencies_are_rejected(self):
        for dependencies in (("missing",), ("notice",), ("connection", "connection"), ("",)):
            with self.subTest(dependencies=dependencies):
                self.assert_invalid(dict(units=(self.units[0], replace(self.units[1], dependencies=dependencies))))
        self.assert_invalid(dict(units=(replace(self.units[0], dependencies=("notice",)), self.units[1])))

    def test_deep_acyclic_dependencies_use_standard_graph_validation(self):
        units = tuple(PlanUnit(f"unit-{i}", "required", "not_required", "not_required",
                              {"reason": "실행 없는 순서 검사"}, (),
                              dependencies=(f"unit-{i-1}",) if i else ()) for i in range(1100))
        with self.tx(write=True) as db:
            self.prepare(db, units=units, verification=replace(self.verification, checks=()))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM unit_dependencies").fetchone(), (1099,))

    def test_change_ids_positions_and_action_are_validated(self):
        original = self.units[0].changes[0]
        for changes in (dict(id=""), dict(position=True), dict(position=-1), dict(position=2**63),
                        dict(position="0"), dict(action="update"), dict(candidate_id="")):
            with self.subTest(changes=changes):
                self.assert_invalid(dict(units=(replace(self.units[0], changes=(replace(original, **changes),)), self.units[1])))
        for second in (original, replace(original, id="second")):
            self.assert_invalid(dict(units=(replace(self.units[0], changes=(original, second)), self.units[1])))
        self.assert_invalid(dict(units=(self.units[0], replace(self.units[1], changes=(original,)))))

    def test_missing_duplicate_excluded_and_unknown_check_links_are_rejected(self):
        for field in ("apply_checks", "restore_checks"):
            for refs in ((), ("missing",), ("apply", "apply"), (None,)):
                with self.subTest(field=field, refs=refs):
                    self.assert_invalid(dict(units=(replace(self.units[0], **{field: refs}), self.units[1])))
        self.assert_invalid(dict(units=(replace(self.units[0], apply_verification="not_required"), self.units[1])))
        for requirement in ("not_required", "undetermined"):
            self.assert_invalid(dict(verification=replace(self.verification, checks=(
                replace(self.verification.checks[0], requirement=requirement), self.verification.checks[1]))))

    def test_undetermined_is_preserved_and_never_written_as_success(self):
        unit = replace(self.units[0], requirement="undetermined", apply_verification="undetermined", apply_checks=())
        with self.tx(write=True) as db:
            self.prepare(db, units=(unit, self.units[1]))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT requirement,apply_verification FROM units WHERE unit_id='connection'").fetchone(),
                             ("undetermined", "undetermined"))
            self.assertEqual(db.execute("SELECT count(*) FROM unit_outcomes").fetchone(), (0,))

    def test_invalid_json_in_every_payload_is_rejected_before_publication(self):
        for invalid in ([], {"value": float("nan")}, {"value": b"bytes"}, {1: "key"}, {"value": "\ud800"}):
            for options in (dict(verification=replace(self.verification, context=invalid)),
                            dict(verification=replace(self.verification, details=invalid)),
                            dict(verification=replace(self.verification, checks=(replace(self.verification.checks[0], details=invalid), self.verification.checks[1]))),
                            dict(units=(replace(self.units[0], completion=invalid), self.units[1])),
                            dict(units=(replace(self.units[0], changes=(replace(self.units[0].changes[0], details=invalid),)), self.units[1]))):
                with self.subTest(invalid=repr(invalid), options=list(options)):
                    self.assert_invalid(options, "invalid_task_request")

    def test_candidate_must_exist_and_belong_to_same_plan_with_candidate_role(self):
        units = (replace(self.units[0], changes=(replace(self.units[0].changes[0], candidate_id="candidate"),)), self.units[1])
        self.assert_invalid(dict(units=units), "plan_conflict")
        with self.tx(write=True) as db:
            prepare_task(db, task_plan(task_id="other", plan_id="other"))
            db.execute("INSERT INTO artifacts(id,plan_id,role,root,path,sha256) VALUES('candidate','other','candidate','state','candidate',?)", ("a"*64,))
        self.assert_invalid(dict(units=units), "plan_conflict")
        with self.tx(write=True) as db:
            db.execute("INSERT INTO artifacts(id,plan_id,role,root,path,sha256) VALUES('own','plan-a','assessment','state','report',?)", ("a"*64,))
        units = (replace(self.units[0], changes=(replace(self.units[0].changes[0], candidate_id="own"),)), self.units[1])
        self.assert_invalid(dict(units=units), "plan_conflict")

    def test_existing_candidate_reference_is_preserved(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO artifacts(id,plan_id,role,root,path,sha256) VALUES('candidate','plan-a','candidate','state','candidate',?)", ("a"*64,))
            units = (replace(self.units[0], changes=(replace(self.units[0].changes[0], candidate_id="candidate"),)), self.units[1])
            self.prepare(db, units=units)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT candidate_id FROM changes").fetchone(), ("candidate",))

    def test_explicit_transaction_is_required(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                self.prepare(db)
        self.assertEqual(caught.exception.reason, "state_transaction_required")

    def test_read_only_transaction_cannot_publish(self):
        before = self.path.read_bytes()
        with self.assertRaises(Problem):
            with self.tx() as db:
                self.prepare(db)
        self.assertEqual(self.path.read_bytes(), before)

    def test_failure_at_each_write_stage_rolls_back_entire_preparation(self):
        original = sqlite3.connect
        for target in ("INSERT INTO plans", "INSERT INTO checks", "INSERT INTO units", "INSERT INTO changes",
                       "INSERT INTO unit_dependencies", "INSERT INTO unit_requirements", "UPDATE tasks", "COMMIT"):
            class Failing(sqlite3.Connection):
                def execute(self, sql, parameters=()):
                    if sql.startswith(target):
                        raise sqlite3.OperationalError("injected")
                    return super().execute(sql, parameters)

                def executemany(self, sql, parameters):
                    if sql.startswith(target):
                        raise sqlite3.OperationalError("injected")
                    return super().executemany(sql, parameters)
            before = self.path.read_bytes()
            with self.subTest(target=target), patch("sqlite3.connect", side_effect=lambda *a, **kw: original(*a, factory=Failing, **kw)):
                with self.assertRaises(Problem):
                    with self.tx(write=True) as db:
                        self.prepare(db)
            self.assertEqual(self.path.read_bytes(), before)

    def test_cancel_and_failed_revision_compare_roll_back_children(self):
        original = sqlite3.connect
        for failure in (KeyboardInterrupt, SystemExit, None):
            class Interrupted(sqlite3.Connection):
                def execute(self, sql, parameters=()):
                    if sql.startswith("UPDATE tasks SET current_change_plan_id"):
                        if failure is not None:
                            raise failure()
                        # 작성자 경쟁 자체는 BEGIN IMMEDIATE가 차단한다. CAS 실패 분기는 주입한다.
                        super().execute("UPDATE tasks SET revision=revision+1")
                    return super().execute(sql, parameters)
            before = self.path.read_bytes()
            with self.subTest(failure=failure), patch("sqlite3.connect", side_effect=lambda *a, **kw: original(*a, factory=Interrupted, **kw)):
                with self.assertRaises(failure or Problem):
                    with self.tx(write=True) as db:
                        self.prepare(db)
            self.assertEqual(self.path.read_bytes(), before)

    def test_failed_new_task_preparation_rolls_back_task_as_well(self):
        original = sqlite3.connect
        class Failing(sqlite3.Connection):
            def executemany(self, sql, parameters):
                raise sqlite3.OperationalError("injected")
        before = self.path.read_bytes()
        with patch("sqlite3.connect", side_effect=lambda *a, **kw: original(*a, factory=Failing, **kw)):
            with self.assertRaises(Problem):
                with self.tx(write=True) as db:
                    self.prepare(db, task=task_plan(task_id="other", plan_id="other"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_published_plan_and_verification_cannot_be_extended(self):
        with self.tx(write=True) as db:
            self.prepare(db)
        statements = ["INSERT INTO units VALUES('plan-a','late','required','undetermined','undetermined','{}')",
                      "INSERT INTO checks VALUES('verify-a','late','required','late','minimum','fresh','{}')",
                      "INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json,candidate_id) VALUES('plan-a','late','connection',1,'modify','{}',NULL)"]
        before = self.path.read_bytes()
        for sql in statements:
            with self.subTest(sql=sql), self.assertRaises(Problem):
                with self.tx(write=True) as db:
                    db.execute(sql)
            self.assertEqual(self.path.read_bytes(), before)

    def test_response_lost_after_commit_can_reuse_same_plan(self):
        original = sqlite3.connect
        class FailingClose(sqlite3.Connection):
            def close(self):
                super().close()
                raise sqlite3.OperationalError("injected")
        with patch("sqlite3.connect", side_effect=lambda *a, **kw: original(*a, factory=FailingClose, **kw)):
            with self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    self.prepare(db)
        self.assertEqual(caught.exception.reason, "state_close_failed")
        before = self.path.read_bytes()
        with self.tx(write=True) as db:
            self.prepare(db)
        self.assertEqual(self.path.read_bytes(), before)

    def test_actual_other_writer_is_reported_without_partial_preparation(self):
        before = self.path.read_bytes()
        with self.tx(write=True):
            with self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    self.prepare(db)
        self.assertEqual(caught.exception.reason, "state_busy")
        self.assertEqual(self.path.read_bytes(), before)

    def test_actual_process_exit_before_publication_and_after_commit(self):
        script = """
import os, sqlite3, sys
from pathlib import Path
from unittest.mock import patch
from oneploom.plans.store import prepare_plan
from oneploom.state.database import transaction, SCHEMA_VERSION
from tests.state.test_initialization import task_plan
from tests.plans.test_preparation import verification_plan, plan_units
original = sqlite3.connect
class Interrupted(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if sys.argv[2] == 'before' and sql.startswith('UPDATE tasks SET current_change_plan_id'):
            super().execute('CREATE TABLE interrupted_payload(value)')
            super().execute('INSERT INTO interrupted_payload VALUES(zeroblob(?))', (4 * 1024 * 1024,))
            os._exit(17)
        result = super().execute(sql, parameters)
        if sys.argv[2] == 'after' and sql == 'COMMIT':
            os._exit(18)
        return result
with patch('sqlite3.connect', side_effect=lambda *a, **kw: original(*a, factory=Interrupted, **kw)):
    with transaction(Path(sys.argv[1]), db_id='preparation-db', schema_version=SCHEMA_VERSION, write=True) as db:
        prepare_plan(db, task_plan(), revision=0, verification=verification_plan(), units=plan_units())
"""
        before = self.path.read_bytes()
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.path), "before"], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 17, result.stderr.decode(errors="replace"))
        self.assertTrue(Path(str(self.path) + "-journal").exists())
        # 시험 소유 DB를 다시 열어 실제 SQLite journal 복구를 확인한다. 제품 자동 재개 검증은 아니다.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assertEqual(db.execute("SELECT current_change_plan_id FROM tasks").fetchone(), (None,))
            self.assertEqual(db.execute("SELECT count(*) FROM units").fetchone(), (0,))
        self.assertEqual(self.path.read_bytes(), before)
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.path), "after"], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 18, result.stderr.decode(errors="replace"))
        committed = self.path.read_bytes()
        with self.tx(write=True) as db:
            self.prepare(db)
        self.assertEqual(self.path.read_bytes(), committed)


if __name__ == "__main__":
    unittest.main()
