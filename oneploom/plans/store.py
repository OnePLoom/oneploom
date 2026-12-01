"""검증한 변경 계획과 확인 이력을 전달받은 DB 트랜잭션에 저장한다."""

from datetime import datetime, timezone
import json
import re

from ..errors import Problem
from .models import PlanDecision, PlanKind, TaskPlan, VerificationKind, VerificationPlan
from .validation import (is_identifier, is_text, json_object, validate_decisions,
                         validate_plan, validate_task)


def task_record(task):
    """첫 작업의 입력을 검사하고 저장/재전달 대조에 사용하는 행으로 변환한다."""
    validate_task(task)
    return (task.task_id, json_object(task.target), json_object(task.request),
            task.plan_id, task.reason, json_object(task.context), json_object(task.details))


def prepare_task(db, task: TaskPlan):
    """같은 트랜잭션에서 첫 작업과 계획을 저장한다. 재전달은 원본만 대조한다.

    현재 계획으로 공개하기 전의 초안이다. 후속 준비가 단위와 변경, 검사 의무를
    채운 뒤 현재 참조를 연결해야 한다. 이 반환은 사용자 확인이나 적용 허가가 아니다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "작업 준비는 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    if not isinstance(task, TaskPlan):
        raise Problem("invalid_task_request", "첫 작업과 계획 입력을 확인해 주세요.", 2)
    task_id, target, request, plan_id, reason, context, details = task_record(task)
    saved_task = db.execute("SELECT target_json, request_json FROM tasks WHERE id = ?", (task_id,)).fetchone()
    saved_plan = db.execute(
        "SELECT task_id, kind, previous_id, reason, context_json, details_json FROM plans WHERE id = ?",
        (plan_id,),
    ).fetchone()
    expected_plan = (task_id, PlanKind.CHANGE.value, None, reason, context, details)
    if saved_task is not None or saved_plan is not None:
        if saved_task != (target, request) or saved_plan != expected_plan:
            raise Problem("task_conflict", "같은 식별자의 작업이나 첫 계획이 다르거나 일부만 있습니다. 기존 기록을 보존합니다.")
        return plan_id
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.execute("INSERT INTO tasks(id, target_json, request_json, created_at) VALUES(?, ?, ?, ?)",
               (task_id, target, request, created_at))
    db.execute(
        "INSERT INTO plans(id, task_id, kind, reason, context_json, details_json, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)", (plan_id, task_id, PlanKind.CHANGE.value, reason, context, details, created_at),
    )
    return plan_id


def _plan_rows(plan_id, verification, units):
    """검증한 값을 기존 DB 열 순서와 문자열 표현으로 변환한다."""
    rows = {name: [] for name in ("checks", "units", "changes", "dependencies", "requirements")}
    for check in verification.checks:
        rows["checks"].append((verification.id, check.id, check.requirement.value, check.reason,
                               check.stage.value, check.execution_policy.value, json_object(check.details)))
    for unit in units:
        rows["units"].append((plan_id, unit.id, unit.requirement.value, unit.apply_verification.value,
                              unit.restore_verification.value, json_object(unit.completion)))
        rows["dependencies"].extend((plan_id, unit.id, d) for d in unit.dependencies)
        for change in unit.changes:
            rows["changes"].append((plan_id, change.id, unit.id, change.position, change.action.value,
                                    json_object(change.details), change.candidate_id, change.target.value))
        for kind, refs in ((VerificationKind.APPLY, unit.apply_checks),
                           (VerificationKind.RESTORE, unit.restore_checks)):
            rows["requirements"].extend((plan_id, unit.id, kind.value, verification.id, ref) for ref in refs)
    return {name: sorted(values) for name, values in rows.items()}


def read_plan_rows(db, plan_id, verification_id):
    """계획 준비와 확인 범위 조회가 같은 관계와 정렬 기준을 사용한다."""
    return {
        "checks": db.execute("SELECT plan_id, check_id, requirement, reason, stage, execution_policy, details_json "
                             "FROM checks WHERE plan_id=? ORDER BY check_id", (verification_id,)).fetchall(),
        "units": db.execute("SELECT plan_id, unit_id, requirement, apply_verification, restore_verification, completion_json "
                            "FROM units WHERE plan_id=? ORDER BY unit_id", (plan_id,)).fetchall(),
        "changes": db.execute("SELECT plan_id, change_id, unit_id, position, action, details_json, candidate_id, target "
                              "FROM changes WHERE plan_id=? ORDER BY change_id", (plan_id,)).fetchall(),
        "dependencies": db.execute("SELECT plan_id, unit_id, predecessor_id FROM unit_dependencies "
                                   "WHERE plan_id=? ORDER BY unit_id, predecessor_id", (plan_id,)).fetchall(),
        "requirements": db.execute("SELECT plan_id, unit_id, kind, verification_plan_id, check_id FROM unit_requirements "
                                   "WHERE plan_id=? ORDER BY unit_id, kind, verification_plan_id, check_id", (plan_id,)).fetchall(),
    }


def prepare_plan(db, task: TaskPlan, *, revision: int, verification: VerificationPlan, units):
    """첫 변경/검증 계획을 저장하고 같은 트랜잭션의 마지막에 현재 참조로 연결한다.

    호출자는 state.database.transaction(..., write=True)를 사용하고 오류를 밖으로 전파한다.
    JSON 상세의 업무 의미/실제 대상과 후보는 호출자가 검증한다. 이 반환은 범위 해시나
    사용자 확인, 파일 적용/검사 완료가 아니다. 같은 현재 계획의 재전달만 재사용한다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "계획 준비는 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    if not isinstance(task, TaskPlan) or type(revision) is not int or not 0 <= revision < 2**63 - 1:
        raise Problem("invalid_plan_request", "작업 입력과 준비 전에 확인한 변경 번호를 확인해 주세요.", 2)
    task_record(task)
    verification, units = validate_plan(task.plan_id, verification, units)
    expected = _plan_rows(task.plan_id, verification, units)
    verification_row = (task.task_id, PlanKind.VERIFICATION.value, None, verification.reason,
                        json_object(verification.context), json_object(verification.details))
    prepare_task(db, task)
    current = db.execute("SELECT current_change_plan_id, current_verification_plan_id, revision "
                         "FROM tasks WHERE id=?", (task.task_id,)).fetchone()
    saved = db.execute("SELECT task_id, kind, previous_id, reason, context_json, details_json FROM plans WHERE id=?",
                       (verification.id,)).fetchone()
    existing = read_plan_rows(db, task.plan_id, verification.id)
    if current[:2] == (task.plan_id, verification.id):
        if saved != verification_row or existing != expected:
            raise Problem("plan_conflict", "같은 계획의 변경 단위 또는 검사 범위가 다릅니다. 기존 계획을 보존합니다.")
        return task.plan_id
    if current[:2] != (None, None) or current[2] != revision:
        raise Problem("plan_changed", "준비 이후 현재 계획 또는 작업 기록이 달라졌습니다. 현재 상태를 다시 확인해 주세요.", 3)
    if (saved is not None or any(existing.values())
            or db.execute("SELECT 1 FROM published_plans WHERE id=?", (task.plan_id,)).fetchone()):
        raise Problem("plan_conflict", "이미 사용했거나 일부만 구성된 계획을 덧붙여 완성하지 않습니다. 기존 기록을 확인해 주세요.")
    for row in expected["changes"]:
        candidate_id = row[6]
        if candidate_id is not None:
            candidate = db.execute("SELECT plan_id, role, attempt_id FROM artifacts WHERE id=?", (candidate_id,)).fetchone()
            if candidate != (task.plan_id, "candidate", None):
                raise Problem("plan_conflict", "같은 변경 계획의 후보 자료를 확인하지 못했습니다.")
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.execute("INSERT INTO plans(id,task_id,kind,previous_id,reason,context_json,details_json,created_at) "
               "VALUES(?,?,?,?,?,?,?,?)", (verification.id, *verification_row, now))
    db.executemany("INSERT INTO checks(plan_id,check_id,requirement,reason,stage,execution_policy,details_json) "
                   "VALUES(?,?,?,?,?,?,?)", expected["checks"])
    db.executemany("INSERT INTO units(plan_id,unit_id,requirement,apply_verification,restore_verification,completion_json) "
                   "VALUES(?,?,?,?,?,?)", expected["units"])
    db.executemany("INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json,candidate_id,target) "
                   "VALUES(?,?,?,?,?,?,?,?)", expected["changes"])
    db.executemany("INSERT INTO unit_dependencies(plan_id,unit_id,predecessor_id) VALUES(?,?,?)", expected["dependencies"])
    # 참조한 검증 계획은 여기서 고정되므로 모든 checks를 먼저 저장한다.
    db.executemany("INSERT INTO unit_requirements(plan_id,unit_id,kind,verification_plan_id,check_id) "
                   "VALUES(?,?,?,?,?)", expected["requirements"])
    updated = db.execute("UPDATE tasks SET current_change_plan_id=?, current_verification_plan_id=?, revision=revision+1 "
                         "WHERE id=? AND revision=? AND current_change_plan_id IS NULL AND current_verification_plan_id IS NULL",
                         (task.plan_id, verification.id, task.task_id, revision))
    if updated.rowcount != 1:
        raise Problem("plan_changed", "현재 계획 연결 전에 작업 기록이 달라졌습니다. 이번 준비를 취소하고 다시 확인해 주세요.", 3)
    return task.plan_id


def read_current_decision(db, plan_id):
    # 시각이나 문자열 ID 정렬을 최신 순서로 취급하지 않는다.
    rows = db.execute(
        "SELECT d.id, d.plan_id, d.previous_id, d.decision, d.scope_hash, d.evidence_json "
        "FROM plan_decisions d WHERE d.plan_id = ? AND NOT EXISTS "
        "(SELECT 1 FROM plan_decisions n WHERE n.plan_id = d.plan_id AND n.previous_id = d.id)",
        (plan_id,),
    ).fetchmany(2)
    if not rows:
        if db.execute("SELECT 1 FROM plan_decisions WHERE plan_id = ? LIMIT 1", (plan_id,)).fetchone():
            raise Problem("invalid_plan_decisions", "확인 이력의 마지막 기록을 찾을 수 없습니다. 원본을 보존해 주세요.")
        return None
    if len(rows) != 1:
        raise Problem("invalid_plan_decisions", "확인 이력이 하나의 순서로 이어지지 않습니다. 임의 기록을 선택하지 않습니다.")
    row = rows[0]
    if (not is_identifier(row[0]) or row[1] != plan_id
            or (row[2] is not None and not is_identifier(row[2]))
            or row[3] not in PlanDecision
            or not isinstance(row[4], str) or re.fullmatch(r"[0-9a-f]{64}", row[4]) is None
            or not is_text(row[5])):
        raise Problem("invalid_plan_decisions", "저장된 확인 이력의 형식이 올바르지 않습니다.")
    return row


def save_decisions(db, requests, *, operation, decision, scope_hash, evidence):
    """한 화면에서 확인한 변경 계획들을 같은 트랜잭션에 추가하거나 동일 재전달을 반환한다.

    호출자는 실제 대상/고정 계획/범위 해시를 재대조하고 확인을 받은 뒤,
    state.database.transaction(..., write=True) 안에서 호출한다. evidence는 비밀값을
    제거한 최소 확인 근거다. 여기서 사람의 신원, 범위 해시나 OS 권한을 인증하지 않는다.
    오류를 트랜잭션 밖으로 전달해야 전체 묶음이 취소된다. 반환도 COMMIT 완료는 아니다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "확인 저장은 확인한 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    requests, decision, evidence = validate_decisions(
        requests, operation=operation, decision=decision, scope_hash=scope_hash, evidence=evidence,
    )

    # 전체 묶음도 재전달 대조에 포함한다. 한 묶음의 일부만 다른 승인에 재사용하지 않는다.
    evidence_json = json.dumps(
        {"operation": operation,
         "plans": [{"task_id": r.task_id, "plan_id": r.plan_id}
                   for r in sorted(requests, key=lambda r: (r.task_id, r.plan_id))],
         "input": evidence}, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    )
    pending = []
    for request in requests:
        plans = db.execute(
            "SELECT p.task_id, p.kind, t.current_change_plan_id FROM plans p "
            "JOIN tasks t ON t.id = p.task_id WHERE p.id = ?", (request.plan_id,),
        ).fetchmany(2)
        if len(plans) != 1 or plans[0][0] != request.task_id or plans[0][1] != PlanKind.CHANGE.value:
            raise Problem("plan_mismatch", "같은 작업의 변경 계획을 확인하지 못했습니다. 다른 계획에 확인을 적용하지 않습니다.", 3)
        if plans[0][2] != request.plan_id:
            raise Problem("plan_changed", "준비 이후 현재 변경 계획이 달라졌습니다. 현재 계획을 다시 확인해 주세요.", 3)

        current = read_current_decision(db, request.plan_id)
        expected = (request.id, request.plan_id, request.previous_id, decision.value, scope_hash, evidence_json)
        existing = db.execute(
            "SELECT id, plan_id, previous_id, decision, scope_hash, evidence_json "
            "FROM plan_decisions WHERE id = ?", (request.id,),
        ).fetchmany(2)
        if existing:
            if len(existing) != 1 or existing[0] != expected:
                raise Problem("decision_conflict", "같은 확인 기록 ID에 다른 내용이 전달됐습니다. 기존 기록을 보존합니다.")
            if current is None or current[0] != request.id:
                raise Problem("decision_changed", "이 확인 뒤에 다른 선택이 기록됐습니다. 과거 승인을 다시 적용하지 않습니다.", 3)
        else:
            if (current[0] if current is not None else None) != request.previous_id:
                raise Problem("decision_changed", "준비 이후 마지막 확인 기록이 달라졌습니다. 현재 선택을 다시 확인해 주세요.", 3)
            pending.append(expected)

    if pending and len(pending) != len(requests):
        raise Problem("incomplete_decision_group", "확인 묶음의 일부 기록만 존재합니다. 원인을 확인하기 전 나머지를 임의 보충하지 않습니다.")
    if pending:
        created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        db.executemany(
            "INSERT INTO plan_decisions(id, plan_id, previous_id, decision, scope_hash, evidence_json, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)", [row + (created_at,) for row in pending],
        )
    return {request.plan_id: request.id for request in requests}
