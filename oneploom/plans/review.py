"""저장된 계획의 확인 범위를 읽고, 같은 범위인지 다시 대조한 뒤 확인 이력을 저장한다."""

import json
import re

from ..errors import Problem
from .models import (PlanChange, PlanCheck, PlanKind, PlanReference, PlanReview, PlanUnit,
                     TaskPlan, VerificationKind, VerificationPlan)
from .store import read_current_decision, read_plan_rows, save_decisions
from .validation import is_identifier, json_object, validate_decisions, validate_plan, validate_task


def _object(text):
    """저장된 JSON의 중복 키/비유한 수/비객체를 정상 범위로 정규화하지 않는다."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(text, object_pairs_hook=unique_object)
        json_object(value)
        return value
    except (Problem, TypeError, ValueError, RecursionError) as error:
        raise Problem("invalid_plan_state", "저장된 계획의 JSON 형식이 올바르지 않습니다. 원본을 보존해 주세요.") from error


def _read_scope(db, task_id):
    task = db.execute("SELECT target_json,request_json,current_change_plan_id,current_verification_plan_id "
                      "FROM tasks WHERE id=?", (task_id,)).fetchone()
    if task is None or task[2] is None or task[3] is None:
        raise Problem("plan_not_ready", "변경 계획과 검증 계획이 모두 준비된 작업인지 확인해 주세요.", 3)
    target, request, plan_id, verification_id = task
    plans = []
    for ident, kind in ((plan_id, PlanKind.CHANGE), (verification_id, PlanKind.VERIFICATION)):
        row = db.execute("SELECT task_id,kind,previous_id,reason,context_json,details_json FROM plans WHERE id=?",
                         (ident,)).fetchone()
        if row is None or row[:2] != (task_id, kind.value):
            raise Problem("plan_mismatch", "현재 계획의 종류 또는 작업 소유가 일치하지 않습니다.", 3)
        plans.append(dict(id=ident, kind=row[1], previous_id=row[2], reason=row[3],
                          context=_object(row[4]), details=_object(row[5])))
    change, verification = plans
    target, request = _object(target), _object(request)
    rows = read_plan_rows(db, plan_id, verification_id)
    checks = [dict(id=r[1], requirement=r[2], reason=r[3], stage=r[4], execution_policy=r[5],
                   details=_object(r[6])) for r in rows["checks"]]
    changes = [dict(id=r[1], unit_id=r[2], position=r[3], action=r[4], details=_object(r[5]),
                    candidate_id=r[6], target=r[7]) for r in rows["changes"]]
    units = [dict(id=r[1], requirement=r[2], apply_verification=r[3], restore_verification=r[4],
                  completion=_object(r[5]), dependencies=[d[2] for d in rows["dependencies"] if d[1] == r[1]],
                  apply_checks=[d[4] for d in rows["requirements"] if d[1:3] == (r[1], VerificationKind.APPLY.value)],
                  restore_checks=[d[4] for d in rows["requirements"] if d[1:3] == (r[1], VerificationKind.RESTORE.value)])
             for r in rows["units"]]
    try:
        validate_task(TaskPlan(task_id, plan_id, target, request, change["reason"], change["context"], change["details"]))
        verification_model = VerificationPlan(verification_id, verification["reason"], verification["context"],
                                               verification["details"], tuple(PlanCheck(**c) for c in checks))
        unit_models = []
        for unit in units:
            unit_changes = tuple(PlanChange(c["id"], c["position"], c["action"], c["details"], c["candidate_id"], c["target"])
                                 for c in changes if c["unit_id"] == unit["id"])
            unit_models.append(PlanUnit(**unit, changes=unit_changes))
        validate_plan(plan_id, verification_model, tuple(unit_models))
        unit_ids = {u["id"] for u in units}
        if (any(r[3] != verification_id or r[2] not in VerificationKind or r[1] not in unit_ids
                for r in rows["requirements"])
                or any(r[1] not in unit_ids for r in rows["dependencies"])
                or any(c["unit_id"] not in unit_ids for c in changes)):
            raise ValueError("references outside the current plan")
    except (Problem, TypeError, ValueError) as error:
        raise Problem("invalid_plan_state", "저장된 계획의 단위와 검사 관계를 확인하지 못했습니다. 기존 기록을 보존합니다.") from error

    candidates = []
    for ident in sorted({c["candidate_id"] for c in changes if c["candidate_id"] is not None}):
        row = db.execute("SELECT plan_id,attempt_id,role,root,path,sha256 FROM artifacts WHERE id=?", (ident,)).fetchone()
        if (row is None or row[:3] != (plan_id, None, "candidate")
                or row[3] not in ("code", "wiki", "state") or not is_identifier(row[4])
                or not isinstance(row[5], str) or re.fullmatch(r"[0-9a-f]{64}", row[5]) is None
                or db.execute("SELECT 1 FROM retired_artifacts WHERE id=?", (ident,)).fetchone()):
            raise Problem("plan_material_missing", "계획에 연결한 후보 기록을 확인할 수 없습니다. 정리 또는 복구 상태를 확인해 주세요.", 3)
        candidates.append(dict(id=ident, root=row[3], path=row[4], sha256=row[5]))
    decision = read_current_decision(db, plan_id)
    return (PlanReference(task_id, plan_id, decision[0] if decision else None),
            dict(task_id=task_id, target=target, request=request, change=change, verification=verification,
                 checks=checks, units=units, changes=changes, candidates=candidates))


def read_review(db, task_ids, *, operation):
    """같은 트랜잭션에서 현재 계획 전체를 읽는다. 정상 종료를 확인한 뒤 사용자 확인을 받는다.

    호출자는 실제 상태 위치/작업 소유와 같은 화면에 묶을 작업을 먼저 확인한다.
    미커밋 초안을 읽은 반환만으로 보존이 완료되지는 않는다. JSON 상세의 업무 의미,
    실제 원본/후보 파일, 권한/비용의 유효성은 여기서 인증하지 않는다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "확인 범위 조회는 확인한 DB 트랜잭션 안에서 실행해야 합니다.")
    if (not isinstance(task_ids, (list, tuple)) or not task_ids or not is_identifier(operation)
            or any(not is_identifier(v) for v in task_ids) or len(set(task_ids)) != len(task_ids)):
        raise Problem("invalid_plan_review", "확인할 동작과 중복 없는 작업 목록을 확인해 주세요.", 2)
    identity = db.execute("SELECT singleton,db_id FROM metadata").fetchmany(2)
    if len(identity) != 1 or identity[0][0] != 1 or not is_identifier(identity[0][1]):
        raise Problem("invalid_state_identity", "확인 범위의 DB 식별을 확인하지 못했습니다.")
    references, scopes = [], []
    for task_id in sorted(task_ids):
        reference, scope = _read_scope(db, task_id)
        references.append(reference)
        scopes.append(scope)
    db_id = identity[0][1]
    return PlanReview(db_id, operation, tuple(references),
                      json_object(dict(db_id=db_id, operation=operation, plans=scopes)))


def save_review(db, review, requests, *, decision, evidence):
    """보여준 범위를 DB에서 다시 읽은 뒤 기존 확인 저장기로 연결한다. 파일을 적용하지 않는다.

    입력 대기 후 새 쓰기 트랜잭션에서 호출하며 오류는 밖으로 전파한다. requests의 새 기록 ID는
    동일 입력 재전달에도 보존한다. 범위는 같아도 이후 취소가 있으면 기존 승인을 되살리지 않는다.
    """
    if (not isinstance(review, PlanReview) or not isinstance(review.scope_json, str)
            or not isinstance(review.plans, tuple) or not review.plans
            or any(not isinstance(p, PlanReference) for p in review.plans)):
        raise Problem("invalid_plan_review", "원래 준비 결과의 확인 범위와 계획 참조가 필요합니다.", 2)
    # 임의로 바꾼 참조/본문을 추정 보정하지 않는다. 해시는 인증 토큰이 아니다.
    current = read_review(db, [p.task_id for p in review.plans], operation=review.operation)
    if (current.db_id != review.db_id or current.scope_json != review.scope_json
            or [(p.task_id, p.plan_id) for p in current.plans] != [(p.task_id, p.plan_id) for p in review.plans]):
        raise Problem("plan_changed", "보여준 계획과 현재 확인 범위가 다릅니다. 변경 내용을 다시 확인해 주세요.", 3)
    requests, decision, evidence = validate_decisions(
        requests, operation=review.operation, decision=decision, scope_hash=review.sha256, evidence=evidence)
    expected = {(p.task_id, p.plan_id): p.decision_id for p in review.plans}
    if {(r.task_id, r.plan_id): r.previous_id for r in requests} != expected:
        raise Problem("plan_mismatch", "확인 입력의 계획 묶음 또는 직전 결정이 원래 준비 결과와 다릅니다.", 3)
    return save_decisions(db, requests, operation=review.operation, decision=decision,
                          scope_hash=review.sha256, evidence=evidence)
