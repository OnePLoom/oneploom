"""기기 명령의 계획과 실제 효과를 기존 상태 DB에 저장한다. 파일/레지스트리는 호출자가 변경한다."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum, unique
import json
from pathlib import Path
import uuid

from ..errors import Problem
from ..plans.models import (ChangeAction, ChangeTarget, CheckStage, ExecutionPolicy, PlanChange,
                            PlanCheck, PlanUnit, Requirement, TaskPlan, VerificationPlan)
from ..plans.review import read_review
from ..plans.store import prepare_plan, read_current_decision
from ..plans.validation import json_object
from ..state.database import SCHEMA_VERSION, transaction


@unique
class CommandOperation(StrEnum):
    INSTALL = "install"
    UPDATE = "update"
    REPAIR = "repair"
    REMOVE = "remove"


@unique
class EffectKind(StrEnum):
    DIRECTORY = "directory"
    ENVIRONMENT = "environment"
    FILE = "file"
    PATH = "path"
    CLEANUP = "cleanup"
    VERIFICATION = "verification"
    DETACH = "detach"


@unique
class CleanupPart(StrEnum):
    BEFORE = "before"
    ENVIRONMENT = "environment"


@unique
class CleanupState(StrEnum):
    REMOVED = "removed"
    RETAINED = "retained"


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def registration_task(root, operation, context, *, task_id=None):
    operation = CommandOperation(operation)
    task_id = task_id or uuid.uuid4().hex
    return TaskPlan(task_id, uuid.uuid4().hex,
                    {"kind": "command_registration", "registration_root": str(root)},
                    {"operation": f"command.{operation.value}"}, "사용자 명령 설치/관리 계획", context,
                    {"operation": operation.value})


def prepare_registration(db, task):
    operation = CommandOperation(task.details["operation"])
    checks = (
        PlanCheck("registration-ready", Requirement.REQUIRED, "등록 기준, 승인과 실행 소유 확인",
                  CheckStage.MINIMUM, ExecutionPolicy.FRESH, {}),
        PlanCheck("registration-complete", Requirement.REQUIRED, "실제 명령, PATH와 등록 정보 재조회",
                  CheckStage.COMPLETION, ExecutionPolicy.FRESH, {}),
    )
    verification = VerificationPlan(uuid.uuid4().hex, "기기 등록의 실제 사용과 보존 확인", {}, {}, checks)
    unit = PlanUnit("registration", Requirement.REQUIRED, Requirement.REQUIRED, Requirement.NOT_REQUIRED,
                    {"apply_reason": "사용자 명령의 파일/PATH/등록 정보 확인",
                     "restore_reason": "외부 변경을 전체 롤백하지 않고 같은 기록으로 재개하며 제거는 별도 확인된 작업"},
                    (PlanChange("command-registration", 0, ChangeAction.MODIFY, task.details,
                                target=ChangeTarget.REGISTRATION),),
                    apply_checks=tuple(check.id for check in checks))
    prepare_plan(db, task, revision=0, verification=verification, units=(unit,))
    db.execute("INSERT INTO command_registrations(task_id,plan_id,operation,registration_root) VALUES(?,?,?,?)",
               (task.task_id, task.plan_id, operation.value, task.target["registration_root"]))
    return read_review(db, [task.task_id], operation=task.request["operation"])


@dataclass(frozen=True)
class RegistrationJournal:
    """프로젝트 DB 또는 외부 최초 보존 DB의 같은 작업을 사용한다."""

    state_root: Path
    db_id: str
    task_id: str

    def transaction(self, *, write=False):
        return transaction(self.state_root / "state.db", db_id=self.db_id, schema_version=SCHEMA_VERSION, write=write)

    def record(self):
        with self.transaction() as db:
            row = db.execute("SELECT r.plan_id,r.operation,r.registration_root,r.completed_at,r.detached_at,p.context_json "
                             "FROM command_registrations r JOIN plans p ON p.id=r.plan_id WHERE r.task_id=?",
                             (self.task_id,)).fetchone()
            if row is None:
                raise Problem("registration_record_missing", "참조한 DB에 같은 명령 등록 작업이 없습니다. 기존 기록을 보존해 주세요.", 3)
            return dict(zip(("plan_id", "operation", "root", "completed_at", "detached_at", "context"),
                            (*row[:5], json.loads(row[5]))))

    def start(self, review):
        """같은 현재 승인을 확인한 뒤 단일 적용 시도를 시작하거나 재사용한다."""
        with self.transaction(write=True) as db:
            current = read_review(db, [self.task_id], operation=review.operation)
            if current.db_id != review.db_id or current.scope_json != review.scope_json:
                raise Problem("plan_changed", "현재 등록 계획이 확인한 범위와 다릅니다. 계획을 다시 확인해 주세요.", 3)
            decision = read_current_decision(db, current.plans[0].plan_id)
            if decision is None or decision[3:5] != ("approved", review.sha256):
                raise Problem("registration_not_approved", "현재 등록 범위의 사용자 확인이 필요합니다.", 3)
            row = db.execute("SELECT id,input_json FROM attempts WHERE task_id=? AND kind='apply'", (self.task_id,)).fetchall()
            values = {"scope_hash": review.sha256, "decision_id": decision[0]}
            if row:
                if len(row) != 1 or json.loads(row[0][1]) != values:
                    raise Problem("registration_attempt_conflict", "등록 시도와 확인 범위를 하나로 대조할 수 없습니다.", 3)
                return row[0][0]
            attempt = uuid.uuid4().hex
            plan_id = current.plans[0].plan_id
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,sequence,input_json,state,reason,created_at) "
                       "VALUES(?,?,?,'apply','registration',1,?,'prepared','사용자 명령 등록 반영',?)",
                       (attempt, self.task_id, plan_id, json_object(values), timestamp()))
            db.execute("INSERT INTO attempt_changes VALUES(?,?,'registration','command-registration')", (attempt, plan_id))
            return attempt

    def effects(self):
        with self.transaction() as db:
            rows = db.execute(
                "SELECT e.id,e.kind,e.subject,e.intent_json,e.progress_json,e.result_json, "
                "       p.before_value IS NOT p.after_value OR p.before_type IS NOT p.after_type "
                "FROM command_effects e LEFT JOIN command_path_effects p ON p.effect_id=e.id "
                "WHERE e.task_id=? ORDER BY e.position", (self.task_id,)).fetchall()
        effects = []
        for identifier, kind, subject, intent, progress, result, changed in rows:
            effect = {"id": identifier, "kind": kind, "subject": subject, "intent": json.loads(intent),
                      "progress": json.loads(progress) if progress is not None else None,
                      "result": json.loads(result) if result is not None else None}
            if kind == EffectKind.PATH:
                effect["path_changed"] = bool(changed)
            effects.append(effect)
        return effects

    def prepare_effect(self, attempt, kind, subject, intent, *, path_values=None):
        kind = EffectKind(kind)
        identifier = uuid.uuid4().hex
        with self.transaction(write=True) as db:
            position = db.execute("SELECT coalesce(max(position),0)+1 FROM command_effects WHERE task_id=?", (self.task_id,)).fetchone()[0]
            db.execute("INSERT INTO command_effects(id,task_id,attempt_id,position,kind,subject,intent_json,recorded_at) "
                       "VALUES(?,?,?,?,?,?,?,?)", (identifier, self.task_id, attempt, position, kind.value, subject, json_object(intent), timestamp()))
            if kind == EffectKind.PATH:
                if path_values is None:
                    raise Problem("invalid_registration_effect", "PATH 변경에는 원래 값과 예정 값, 형식이 필요합니다.", 2)
                before, after = path_values
                db.execute("INSERT INTO command_path_effects VALUES(?,?,?,?,?)",
                           (identifier, before.value, before.kind, after.value, after.kind))
            elif path_values is not None:
                raise Problem("invalid_registration_effect", "PATH 관측은 해당 효과에서만 저장합니다.", 2)
        return next(e for e in self.effects() if e["id"] == identifier)

    def observe(self, effect_id, *, progress=None, result=None):
        if progress is None and result is None:
            raise Problem("invalid_registration_effect", "저장할 진행 또는 완료 관측이 필요합니다.", 2)
        with self.transaction(write=True) as db:
            current = db.execute("SELECT progress_json,result_json FROM command_effects WHERE id=? AND task_id=?",
                                 (effect_id, self.task_id)).fetchone()
            if current is None:
                raise Problem("registration_record_missing", "같은 작업의 효과 기록이 없습니다.", 3)
            desired = (json_object(progress) if progress is not None else current[0],
                       json_object(result) if result is not None else current[1])
            if current != desired:
                db.execute("UPDATE command_effects SET progress_json=?,result_json=? WHERE id=?", (*desired, effect_id))

    def path_values(self, effect_id):
        from ..platforms.windows.environment import UserPath

        with self.transaction() as db:
            row = db.execute("SELECT p.before_value,p.before_type,p.after_value,p.after_type FROM command_path_effects p "
                             "JOIN command_effects e ON e.id=p.effect_id WHERE e.id=? AND e.task_id=?",
                             (effect_id, self.task_id)).fetchone()
        if row is None:
            raise Problem("registration_record_missing", "같은 작업의 PATH 원래 값과 예정 값이 없습니다.", 3)
        return UserPath(*row[:2]), UserPath(*row[2:])

    def complete(self, attempt):
        with self.transaction(write=True) as db:
            row = db.execute("SELECT completed_at FROM command_registrations WHERE task_id=?", (self.task_id,)).fetchone()
            if row[0] is not None:
                return
            now = timestamp()
            db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 WHERE id=? AND task_id=? AND state<>'ended'",
                       (now, attempt, self.task_id))
            db.execute("UPDATE command_registrations SET completed_at=? WHERE task_id=?", (now, self.task_id))

    def detach(self):
        with self.transaction(write=True) as db:
            db.execute("UPDATE command_registrations SET detached_at=? WHERE task_id=? AND detached_at IS NULL",
                       (timestamp(), self.task_id))

    def pending(self):
        return {"state_root": str(self.state_root), "db_id": self.db_id, "task_id": self.task_id}

    def cleanup_result(self, effect_id, part):
        with self.transaction() as db:
            return db.execute("SELECT state,reason FROM command_cleanup_observations "
                              "WHERE effect_id=? AND part=? ORDER BY id DESC LIMIT 1",
                              (effect_id, CleanupPart(part).value)).fetchone()

    def has_retained_files(self):
        with self.transaction() as db:
            return db.execute(
                "SELECT 1 FROM command_cleanup_observations o WHERE o.state=? AND NOT EXISTS ("
                "SELECT 1 FROM command_cleanup_observations n WHERE n.effect_id=o.effect_id "
                "AND n.part=o.part AND n.id>o.id) LIMIT 1", (CleanupState.RETAINED.value,)
            ).fetchone() is not None

    def record_cleanup(self, effect_id, part, state, reason=None):
        """같은 보존 결과를 반복 저장하지 않고, 제거 확인 뒤 경로를 재사용하지 않는다."""
        part, state = CleanupPart(part), CleanupState(state)
        with self.transaction(write=True) as db:
            if not db.execute("SELECT 1 FROM command_effects WHERE id=? AND task_id=?", (effect_id, self.task_id)).fetchone():
                raise Problem("registration_record_missing", "같은 등록 작업의 정리 대상 기록이 없습니다.", 3)
            previous = db.execute("SELECT state,reason FROM command_cleanup_observations "
                                  "WHERE effect_id=? AND part=? ORDER BY id DESC LIMIT 1", (effect_id, part.value)).fetchone()
            if previous == (state.value, reason):
                return
            db.execute("INSERT INTO command_cleanup_observations(effect_id,part,state,reason,recorded_at) VALUES(?,?,?,?,?)",
                       (effect_id, part.value, state.value, reason, timestamp()))
