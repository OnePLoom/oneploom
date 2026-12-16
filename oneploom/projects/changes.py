"""승인한 WIKI 변경을 현용 연결과 같은 DB 기록에 반영한다."""

from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4

from ..errors import Problem
from ..plans.models import DecisionRequest, PlanDecision, PlanReference, PlanReview, TaskPlan
from ..plans.review import read_review, save_review
from ..plans.store import read_current_decision
from ..plans.validation import is_identifier, json_object
from .connection import resolve_connection
from .discovery import resolve_project
from .folders import check_created_folder
from ..platforms.windows.files import directory_identity
from .planning import prepare_connection_plan
from .store import approved_wiki_identity, parse_connection_change, read_settings


def apply_connection(db, root: Path, review: PlanReview, *, decision_id: str, attempt_id: str):
    """기존 쓰기 트랜잭션에서 현용 값과 적용 관측을 함께 저장한다. 반환은 COMMIT 전이다.

    호출자는 상태 위치/소유, 실행 조정, 위치표 의미와 권한 조건을 먼저 확인한다.
    사용자 대기와 Codex 실행은 포함하지 않는다. 같은 시도 재전달은 이력만 대조하며
    이후의 연결 값을 되돌리지 않는다. 검사 결과나 단위 전체의 완료는 만들지 않는다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "연결 적용은 확인한 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    if (not isinstance(root, Path) or not isinstance(review, PlanReview)
            or review.operation != "wiki.connect" or not isinstance(review.plans, tuple) or len(review.plans) != 1
            or not isinstance(review.plans[0], PlanReference)
            or not all(is_identifier(v) for v in (decision_id, attempt_id))):
        raise Problem("invalid_connection_request", "적용할 프로젝트, 단일 연결 계획과 확인/시도 식별자가 필요합니다.", 2)
    reference = review.plans[0]
    current = read_review(db, [reference.task_id], operation=review.operation)
    if current.db_id != review.db_id or current.scope_json != review.scope_json or current.plans[0].plan_id != reference.plan_id:
        raise Problem("plan_changed", "확인한 범위와 현재 계획이 다릅니다. 옛 계획을 적용하지 않습니다.", 3)
    plan, before, after, revision, change, unit = parse_connection_change(current.scope_json)
    target = plan["target"]
    if Path(target["project_root"]) != root:
        raise Problem("project_mismatch", "계획을 준비한 프로젝트 루트와 적용 대상이 다릅니다.", 3)
    saved = read_settings(db, project_id=target["project_id"], root=root)
    input_json = json_object({"scope_hash": review.sha256, "decision_id": decision_id})
    existing = db.execute("SELECT task_id,plan_id,unit_id,kind,input_json,state,unresolved_reason,ended_at "
                          "FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if existing is not None:
        before_json, after_json = json_object(change["details"]["before"]), json_object(change["details"]["after"])
        observed = db.execute("SELECT change_id,before_revision,after_revision,before_json,after_json "
                              "FROM attempt_connections WHERE attempt_id=?", (attempt_id,)).fetchone()
        if (existing[:7] != (reference.task_id, reference.plan_id, unit["id"], "apply", input_json, "ended", None)
                or existing[7] is None or observed != (change["id"], revision, revision + 1, before_json, after_json)):
            raise Problem("connection_attempt_conflict", "같은 시도의 저장 내용이 다르거나 적용 완료를 확인하지 못했습니다.", 3)
        return

    decision = read_current_decision(db, reference.plan_id)
    if decision is None or (decision[0], decision[3], decision[4]) != (decision_id, PlanDecision.APPROVED, review.sha256):
        raise Problem("connection_not_approved", "현재 계획의 유효한 확인이 없습니다. 취소되거나 바뀐 확인을 재사용하지 않습니다.", 3)
    if (saved.revision != revision or saved.values != before
            or before == after and approved_wiki_identity(db, saved) != change["details"]["before"]["wiki_identity"]):
        raise Problem("connection_changed", "계획 준비 뒤 현재 연결이 달라졌습니다. 새 변경을 덮지 않습니다.", 3)
    if db.execute("SELECT 1 FROM attempts WHERE task_id=? AND state<>'ended' LIMIT 1", (reference.task_id,)).fetchone():
        raise Problem("connection_attempt_unfinished", "이 작업의 이전 실행이 끝났는지 먼저 확인해야 합니다.", 3)
    if db.execute("SELECT 1 FROM attempts a JOIN attempt_connections c ON c.attempt_id=a.id "
                  "WHERE a.plan_id=? AND a.unit_id=? LIMIT 1", (reference.plan_id, unit["id"])).fetchone():
        raise Problem("connection_already_applied", "이미 적용 기록이 있는 계획입니다. 원래 시도 식별자로 결과를 확인해 주세요.", 3)

    # DB 값이 같아도 설치 대상이나 WIKI 폴더가 바뀌었으면 옛 확인으로 진행하지 않는다.
    if resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "현재 프로젝트의 경계를 확인하지 못했습니다.", 3)
    context = plan["change"]["context"]
    if "wiki_parent_identity" in context:
        check_created_folder(db, reference.plan_id, decision_id, Path(after["wiki_path"]), context["wiki_parent_identity"])
    else:
        check_planned_wiki(root, after, context["wiki_identity"])
    _record_application(db, reference, attempt_id, input_json, plan)


def check_planned_wiki(root, after, identity):
    """계획한 위치와 실제 폴더를 함께 대조한다. 원래 폴더의 문서 편집은 허용한다."""
    try:
        connection = resolve_connection(root, after)
    except Problem as error:
        if error.reason not in ("wiki_not_found", "invalid_wiki"):
            raise
        raise Problem(error.reason, "계획한 WIKI 폴더가 없습니다. 원래 폴더를 되돌리거나 "
                      "oneploom connect --cancel로 남은 계획을 취소하고 다시 연결해 주세요.", 3) from error
    if str(connection.wiki_root) != after["wiki_path"] or directory_identity(connection.wiki_root, operating_root=True) != identity:
        raise Problem("connection_changed", "확인한 WIKI와 다른 폴더입니다. 기존 연결을 보존했습니다. "
                      "oneploom connect --cancel로 남은 계획을 취소하고 다시 연결해 주세요.", 3)


def record_move(db, plan, *, evidence):
    """재대조한 두 위치와 실제 응답을 공통 계획·승인·시도에 묶는다. 호출자가 전부 함께 커밋한다."""
    before = {"project_root": str(plan.previous), "wiki_path": str(plan.previous_wiki)}
    if plan.codex:
        before["codex_path"] = str(plan.codex)
    after = before | {"project_root": str(plan.root), "wiki_path": str(plan.wiki)}
    task = TaskPlan(str(uuid4()), str(uuid4()),
                    {"project_id": plan.project_id, "project_root": str(plan.root)},
                    {"operation": "projects.reconnect", "update_catalog": plan.registered},
                    "이동한 작업 사본의 WIKI 재연결",
                    {"connection_revision": plan.revision, "before": before, "wiki_identity": plan.wiki_identity},
                    {"after": after})
    review = prepare_connection_plan(db, task, str(uuid4()))
    reference, = review.plans
    decision = DecisionRequest(str(uuid4()), task.task_id, task.plan_id, None)
    save_review(db, review, [decision], decision=PlanDecision.APPROVED, evidence=evidence)
    request = json_object({"scope_hash": review.sha256, "decision_id": decision.id})
    _record_application(db, reference, str(uuid4()), request, json.loads(review.scope_json)["plans"][0])


def _record_application(db, reference, attempt_id, input_json, plan):
    change, = plan["changes"]
    change_id, unit_id = change["id"], change["unit_id"]
    revision = plan["change"]["context"]["connection_revision"]
    before, after = change["details"]["before"], change["details"]["after"]
    sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM attempts WHERE task_id=?", (reference.task_id,)).fetchone()[0]
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,sequence,input_json,state,reason,created_at) "
               "VALUES(?,?,?,'apply',?,?,?,'prepared',?,?)",
               (attempt_id, reference.task_id, reference.plan_id, unit_id, sequence, input_json, "승인한 WIKI 연결 적용", now))
    db.execute("INSERT INTO attempt_changes(attempt_id,plan_id,unit_id,change_id) VALUES(?,?,?,?)",
               (attempt_id, reference.plan_id, unit_id, change_id))
    updated = db.execute("UPDATE current_connection SET project_root=coalesce(?,project_root),wiki_path=?,"
                         "revision=revision+1 WHERE singleton=1 AND revision=?",
                         (after.get("project_root"), after["wiki_path"], revision))
    if updated.rowcount != 1:
        raise Problem("connection_changed", "현용 연결을 갱신하지 못했습니다. 이번 저장을 취소하고 상태를 확인해 주세요.", 3)
    db.execute("INSERT INTO attempt_connections(attempt_id,change_id,before_revision,after_revision,before_json,after_json) "
               "VALUES(?,?,?,?,?,?)", (attempt_id, change_id, revision, revision + 1, json_object(before), json_object(after)))
    db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 WHERE id=? AND revision=0",
               (now, attempt_id))
