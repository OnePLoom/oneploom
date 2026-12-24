"""갱신 범위·승인은 공통 계획에 연결하고, 직전 사본과 실행 순서는 프로젝트 DB가 소유한다."""

from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import uuid4

from ..errors import Problem
from ..plans.models import (DecisionRequest, PlanChange, PlanCheck, PlanDecision, PlanUnit,
                            TaskPlan, VerificationPlan)
from ..plans.review import read_review, save_review
from ..plans.store import prepare_plan, read_current_decision
from ..plans.validation import json_object, validate_decisions
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from .comparison import Comparison, DETACH, OPERATION


UNITS = ("harness", "git", "explainers")


@dataclass(frozen=True)
class Pending:
    task: str
    details: dict
    images: dict
    revision: int
    steps: dict
    created: dict
    restoring: bool
    cleaning: bool


def read_pending(path, *, operation=OPERATION):
    with inspect_database(path) as db:
        row = db.execute("SELECT u.task_id,json_extract(t.request_json,'$.operation') FROM harness_updates u "
                         "JOIN tasks t ON t.id=u.task_id WHERE u.outcome IS NULL").fetchone()
        if row is None:
            return None
        task, saved_operation = row
        if saved_operation != operation:
            command = "oneploom detach --check" if saved_operation == DETACH else "같은 배포본의 oneploom.py update --check"
            raise Problem("harness_change_pending", f"현재 프로젝트에 미완료 작업이 있습니다. {command}로 먼저 확인하세요.", 3)
        review = read_review(db, [task], operation=operation)
        decision = read_current_decision(db, review.plans[0].plan_id)
        scope = json.loads(review.scope_json)["plans"][0]
        details = scope["change"]["context"]
        images = dict(db.execute("SELECT path,original FROM harness_images WHERE task_id=?", (task,)))
        if (not decision or decision[3:5] != (PlanDecision.APPROVED, review.sha256)
                or scope["request"].get("operation") != operation or set(images) != set(details["outputs"])):
            raise Problem("update_record_invalid", "기록된 승인 또는 변경 사본을 확인할 수 없습니다. 현재 자료를 보존하세요.", 3)
        steps, created = {}, {}
        revision = 0
        restoring = cleaning = False
        for revision, event, data in db.execute("SELECT id,event,details FROM harness_events WHERE task_id=? ORDER BY id", (task,)):
            if event == "cleaning":
                cleaning = True
            if event == "restore":
                restoring = True
            if event in ("writing", "written", "undoing", "undone"):
                item = json.loads(data)
                steps[item["path"]] = event
                if "created" in item:
                    created[item["path"]] = item["created"]
                if event == "undone":
                    created.pop(item["path"], None)
        return Pending(task, details, images, revision, steps, created, restoring, cleaning)


def _record(db, task, event, details):
    db.execute("INSERT INTO harness_events(task_id,event,details) VALUES(?,?,?)", (task, event, json_object(details)))


def _units(plan):
    for group in UNITS:
        names = plan.paths(group)
        if names:
            changes = tuple(PlanChange(name, i, "delete" if plan.after[name] is None else
                                       "create" if plan.observed[name] is None else "modify",
                                       {"path": name, "before": plan.observed[name],
                                        "after_sha256": sha256(plan.after[name]).hexdigest() if plan.after[name] is not None else None})
                            for i, name in enumerate(names))
            yield PlanUnit(group, "required", "required", "required", {"scope": group}, changes,
                           apply_checks=("files", "host"), restore_checks=("files", "host"))


def _prepare(db, plan, task, evidence, operation):
    purpose = "프로젝트 하네스 적용 해제" if operation == DETACH else "프로젝트 하네스 갱신"
    basis = plan.origin
    header = TaskPlan(task, str(uuid4()), {"project_id": basis.binding["project_id"],
                                          "project_root": basis.binding["project_root"]},
                      {"operation": operation}, purpose + " 및 직전 구성 복원", plan.details(), {})
    verification = VerificationPlan(str(uuid4()), "직전 구성과 변경 결과 확인", {}, {}, (
        PlanCheck("files", "required", "파일 식별과 원문 대조", "completion", "fresh", {}),
        PlanCheck("host", "required", "Codex의 스킬과 훅 발견 확인", "completion", "fresh", {})))
    units = tuple(_units(plan))
    if not units:
        units = (PlanUnit("harness", "required", "required", "required", {"scope": "release"}, (),
                          apply_checks=("files", "host"), restore_checks=("files", "host")),)
    prepare_plan(db, header, revision=0, verification=verification, units=units)
    review = read_review(db, [task], operation=operation)
    save_review(db, review, (DecisionRequest(str(uuid4()), task, header.plan_id),),
                decision=PlanDecision.APPROVED, evidence=evidence)
    db.execute("INSERT INTO harness_updates(task_id) VALUES(?)", (task,))
    db.executemany("INSERT INTO harness_images(task_id,path,original) VALUES(?,?,?)",
                   ((task, name, body) for name, body in plan.before.items()))


@dataclass(frozen=True)
class Journal:
    task: str
    plan: Comparison
    created: dict

    def write(self):
        basis = self.plan.origin
        return transaction(basis.database, db_id=basis.binding["db_id"], schema_version=SCHEMA_VERSION, write=True)

    def event(self, event, **details):
        with self.write() as db:
            _record(db, self.task, event, details)

    def finish(self, *, restore):
        outcome = "restored" if restore else "applied"
        with self.write() as db:
            if not restore and self.plan.operation == DETACH:
                db.executemany("INSERT INTO harness_detachments(installation_id,task_id) VALUES(?,?)",
                               ((key, self.task) for key in self.plan.origin.binding["installations"]))
                # 이 해제가 끝낸 설치의 전용 보호만 해제한다. 다른 기능의 보존 요청은 유지한다.
                db.execute("UPDATE resource_holds SET released_at=CURRENT_TIMESTAMP,release_reason='하네스 해제 완료' "
                           "WHERE released_at IS NULL AND id='edit:' || artifact_id AND task_id IN "
                           "(SELECT installation_id FROM harness_detachments WHERE task_id=?)", (self.task,))
                db.execute("DELETE FROM harness_release WHERE singleton=1")
                db.execute("UPDATE git_settings SET enabled=0 WHERE singleton=1")
            elif not restore:
                source = json_object(self.plan.source)
                db.execute("INSERT INTO harness_release(singleton,task_id,version,source_json,sha256) VALUES(1,?,?,?,?) "
                           "ON CONFLICT(singleton) DO UPDATE SET task_id=excluded.task_id, version=excluded.version,"
                           "source_json=excluded.source_json, sha256=excluded.sha256",
                           (self.task, self.plan.release["version"], source, sha256(source.encode()).hexdigest()))
            result = {"verified": ["files", "host"]}
            if self.created and not restore:
                result["created"] = self.created
            _record(db, self.task, outcome, result)
            db.execute("DELETE FROM harness_images WHERE task_id=?", (self.task,))
            if db.execute("UPDATE harness_updates SET outcome=? WHERE task_id=? AND outcome IS NULL",
                          (outcome, self.task)).rowcount != 1:
                raise Problem("update_record_invalid", "이미 종료된 요청입니다. 변경 상태를 다시 확인하세요.", 3)


def begin(plan, pending, action, evidence, reference):
    operation = plan.operation
    journal = Journal(pending.task if pending else str(uuid4()), plan, dict(pending.created) if pending else {})
    with journal.write() as db:
        if not pending:
            _prepare(db, plan, journal.task, evidence, operation)
        else:
            review = read_review(db, [pending.task], operation=operation)
            request = DecisionRequest(str(uuid4()), pending.task, review.plans[0].plan_id)
            validate_decisions([request], operation=operation, decision=PlanDecision.APPROVED,
                               scope_hash=reference, evidence=evidence)
        _record(db, journal.task, action, {"plan_ref": reference, "channel": evidence["channel"]})
    return journal
