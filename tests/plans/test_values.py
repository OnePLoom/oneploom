"""고정 값의 DB 계약과 문자열/Enum 재전달, 잘못된 입력의 보존을 확인한다."""

from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from oneploom.errors import Problem
from oneploom.plans.models import (ChangeAction, ChangeTarget, CheckStage, DecisionChannel, DecisionRequest,
                                  ExecutionPolicy, PlanDecision, PlanKind, Requirement,
                                  VerificationKind)
from oneploom.plans.store import prepare_plan, prepare_task, save_decisions
from oneploom.plans.validation import validate_plan
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan
from tests.plans.test_preparation import plan_units, verification_plan


class SchemaValueTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", autocommit=True)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        source = Path(__file__).resolve().parents[2] / "oneploom/state/sql"
        for name in ("schema.sql", "connection.sql", "plan_decisions.sql"):
            self.db.executescript((source / name).read_text(encoding="utf-8"))
        self.db.execute("INSERT INTO tasks(id,target_json,request_json,created_at) VALUES('task','{}','{}','now')")
        for name, kind in (("change", "change"), ("verify", "verification")):
            self.db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                            "VALUES(?,'task',?,'reason','{}','{}','now')", (name, kind))
        self.db.execute("INSERT INTO checks VALUES('verify','check','required','reason','minimum','fresh','{}')")
        self.db.execute("INSERT INTO units VALUES('change','unit','required','required','required','{}')")

    def test_values_keep_the_existing_external_spelling(self):
        contracts = {
            Requirement: {"required", "not_required", "undetermined"},
            CheckStage: {"minimum", "completion", "ci"},
            ExecutionPolicy: {"fresh", "tool_reuse"},
            ChangeAction: {"create", "modify", "delete", "rename"},
            ChangeTarget: {"file", "connection", "registration"},
            VerificationKind: {"apply", "restore"},
            PlanKind: {"change", "verification", "maintenance"},
            PlanDecision: {"approved", "cancelled"},
            DecisionChannel: {"terminal", "agent"},
        }
        for kind, values in contracts.items():
            with self.subTest(kind=kind.__name__):
                self.assertEqual({member.value for member in kind}, values)
                for member in kind:
                    self.assertIs(type(member.value), str)

    def test_product_sql_accepts_every_member_and_rejects_other_values(self):
        cases = [
            (PlanKind, "INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                       "VALUES('extra','task',?,'reason','{}','{}','now')"),
            (Requirement, "INSERT INTO checks VALUES('verify','extra',?,'reason','minimum','fresh','{}')"),
            (CheckStage, "INSERT INTO checks VALUES('verify','extra','required','reason',?,'fresh','{}')"),
            (ExecutionPolicy, "INSERT INTO checks VALUES('verify','extra','required','reason','minimum',?,'{}')"),
            (Requirement, "INSERT INTO units VALUES('change','extra',?,'required','required','{}')"),
            (Requirement, "INSERT INTO units VALUES('change','extra','required',?,'required','{}')"),
            (Requirement, "INSERT INTO units VALUES('change','extra','required','required',?,'{}')"),
            (ChangeAction, "INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json,candidate_id) VALUES('change','extra','unit',0,?,'{}',NULL)"),
            (ChangeTarget, "INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json,candidate_id,target) "
                           "VALUES('change','extra','unit',0,'modify','{}',NULL,?)"),
            (VerificationKind, "INSERT INTO unit_requirements VALUES('change','unit',?,'verify','check')"),
            (PlanDecision, "INSERT INTO plan_decisions VALUES('extra','change',NULL,?,"
                           "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','{}','now')"),
        ]
        for kind, statement in cases:
            for value in [*(member.value for member in kind), "", "INVALID", None, 1, b"required"]:
                with self.subTest(kind=kind.__name__, statement=statement, value=value):
                    self.db.execute("SAVEPOINT value_case")
                    try:
                        if value in {member.value for member in kind}:
                            self.db.execute(statement, (value,))
                        else:
                            with self.assertRaises(sqlite3.IntegrityError) as caught:
                                self.db.execute(statement, (value,))
                            self.assertIn(caught.exception.sqlite_errorcode,
                                          (sqlite3.SQLITE_CONSTRAINT_CHECK, sqlite3.SQLITE_CONSTRAINT_NOTNULL))
                    finally:
                        self.db.execute("ROLLBACK TO value_case")
                        self.db.execute("RELEASE value_case")

    def test_models_and_validation_do_not_load_storage_or_platform_code(self):
        script = """
import sys
import oneploom.plans.models
import oneploom.plans.validation
blocked = ('oneploom.plans.store', 'oneploom.state', 'oneploom.cli', 'oneploom.platforms', 'sqlite3')
assert not any(name == prefix or name.startswith(prefix + '.') for name in sys.modules for prefix in blocked)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_connection_target_rejects_file_actions_candidates_and_duplicate_changes(self):
        verification = verification_plan()
        unit, notice = plan_units()
        connection = replace(unit.changes[0], target=ChangeTarget.CONNECTION)
        actual = validate_plan("plan-a", verification, (replace(unit, changes=(connection,)), notice))
        self.assertIs(actual[1][0].changes[0].target, ChangeTarget.CONNECTION)
        invalid = [(replace(connection, target="unknown"),),
                   (replace(connection, action="create"),),
                   (replace(connection, action="delete"),),
                   (replace(connection, action="rename"),),
                   (replace(connection, candidate_id="candidate"),),
                   (connection, replace(connection, id="another", position=1))]
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(Problem) as caught:
                validate_plan("plan-a", verification, (replace(unit, changes=changes), notice))
            self.assertEqual(caught.exception.reason, "invalid_plan_request")


@unittest.skipUnless(os.name == "nt", "실제 Windows DB의 계획 고정 값")
class PlanValueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-values-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "state.db"
        self.task = task_plan()
        self.verification = verification_plan()
        self.units = plan_units()
        initialize_database(self.path, db_id="values-db", task=self.task)

    def tx(self, *, write=False):
        return transaction(self.path, db_id="values-db", schema_version=SCHEMA_VERSION, write=write)

    def prepare(self, db, **changes):
        return prepare_plan(db, **(dict(task=self.task, revision=0, verification=self.verification,
                                       units=self.units) | changes))

    def enum_inputs(self):
        verification = replace(self.verification, checks=tuple(
            replace(check, requirement=Requirement.REQUIRED, stage=CheckStage.MINIMUM,
                    execution_policy=ExecutionPolicy.FRESH) for check in self.verification.checks))
        first = replace(self.units[0], requirement=Requirement.REQUIRED,
                        apply_verification=Requirement.REQUIRED, restore_verification=Requirement.REQUIRED,
                        changes=(replace(self.units[0].changes[0], action=ChangeAction.MODIFY),))
        second = replace(self.units[1], requirement=Requirement.REQUIRED,
                         apply_verification=Requirement.NOT_REQUIRED,
                         restore_verification=Requirement.NOT_REQUIRED)
        return dict(verification=verification, units=(first, second))

    def test_enum_then_string_delivery_keeps_the_same_rows_and_database_bytes(self):
        with self.tx(write=True) as db:
            self.prepare(db, **self.enum_inputs())
        before = self.path.read_bytes()
        with self.tx(write=True) as db:
            self.prepare(db)
        self.assertEqual(self.path.read_bytes(), before)
        with self.tx() as db:
            row = db.execute("SELECT requirement,stage,execution_policy FROM checks WHERE check_id='apply'").fetchone()
            self.assertEqual(row, ("required", "minimum", "fresh"))
            self.assertTrue(all(type(value) is str for value in row))
            self.assertEqual(db.execute("SELECT action FROM changes").fetchone(), ("modify",))

    def test_string_then_enum_delivery_keeps_the_existing_progress(self):
        with self.tx(write=True) as db:
            self.prepare(db)
            db.execute("UPDATE tasks SET revision=revision+1")
        before = self.path.read_bytes()
        with self.tx(write=True) as db:
            self.prepare(db, **self.enum_inputs())
        self.assertEqual(self.path.read_bytes(), before)

    def test_decision_and_channel_are_serialized_without_changing_evidence(self):
        evidence = {"channel": DecisionChannel.TERMINAL, "response": "y"}
        request = DecisionRequest("decision", "task-a", "plan-a")
        with self.tx(write=True) as db:
            self.prepare(db)
            save_decisions(db, [request], operation="wiki.connect", decision=PlanDecision.APPROVED,
                           scope_hash="a" * 64, evidence=evidence)
        self.assertIs(evidence["channel"], DecisionChannel.TERMINAL)
        before = self.path.read_bytes()
        with self.tx(write=True) as db:
            save_decisions(db, [request], operation="wiki.connect", decision="approved",
                           scope_hash="a" * 64, evidence={"channel": "terminal", "response": "y"})
        self.assertEqual(self.path.read_bytes(), before)
        with self.tx() as db:
            decision, saved = db.execute("SELECT decision,evidence_json FROM plan_decisions").fetchone()
            self.assertEqual(decision, "approved")
            self.assertEqual(json.loads(saved)["input"], {"channel": "terminal", "response": "y"})

    def test_invalid_fixed_fields_leave_no_partial_plan(self):
        before = self.path.read_bytes()
        for value in (None, 1, False, [], {}, "unknown", "REQUIRED", "required "):
            changes = []
            for field in ("requirement", "stage", "execution_policy"):
                checks = (replace(self.verification.checks[0], **{field: value}), self.verification.checks[1])
                changes.append(dict(verification=replace(self.verification, checks=checks)))
            for field in ("requirement", "apply_verification", "restore_verification"):
                changes.append(dict(units=(replace(self.units[0], **{field: value}), self.units[1])))
            changes.append(dict(units=(replace(self.units[0], changes=(
                replace(self.units[0].changes[0], action=value),)), self.units[1])))
            for index, change in enumerate(changes):
                with self.subTest(value=value, field=index):
                    with self.assertRaises(Problem) as caught:
                        with self.tx(write=True) as db:
                            self.prepare(db, **change)
                    self.assertEqual(caught.exception.reason, "invalid_plan_request")
                    self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_decision_or_channel_preserves_existing_plan(self):
        with self.tx(write=True) as db:
            self.prepare(db)
        before = self.path.read_bytes()
        for value in (None, 1, False, [], {}, "unknown", "APPROVED", "approved "):
            for field in ("decision", "channel"):
                with self.subTest(field=field, value=value):
                    decision = value if field == "decision" else PlanDecision.APPROVED
                    channel = value if field == "channel" else DecisionChannel.AGENT
                    with self.assertRaises(Problem) as caught:
                        with self.tx(write=True) as db:
                            save_decisions(db, [DecisionRequest("decision", "task-a", "plan-a")],
                                           operation="wiki.connect", decision=decision, scope_hash="a" * 64,
                                           evidence={"channel": channel, "response": "y"})
                    self.assertEqual(caught.exception.reason, "invalid_decision_request")
                    self.assertEqual(self.path.read_bytes(), before)

    def test_generic_json_does_not_silently_accept_enum_objects(self):
        before = self.path.read_bytes()
        for details in ({"value": Requirement.REQUIRED}, {Requirement.REQUIRED: "value"},
                        {"nested": [ChangeAction.MODIFY]}):
            with self.subTest(details=details):
                with self.assertRaises(Problem) as caught:
                    with self.tx(write=True) as db:
                        prepare_task(db, replace(self.task, task_id="other", plan_id="other", details=details))
                self.assertEqual(caught.exception.reason, "invalid_task_request")
                self.assertEqual(self.path.read_bytes(), before)

    def test_validation_normalizes_values_without_mutating_the_input(self):
        original = self.verification.checks[0]
        verification, units = validate_plan(self.task.plan_id, self.verification, self.units)
        self.assertIs(type(original.requirement), str)
        self.assertIs(verification.checks[0].requirement, Requirement.REQUIRED)
        self.assertIs(units[0].changes[0].action, ChangeAction.MODIFY)
        self.assertIs(type(self.units[0].changes[0].action), str)
