"""공통 변경 계획의 준비와 확인 이력을 보존한다. 실제 확인과 적용은 호출자가 담당한다."""

from dataclasses import dataclass
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
import json
import re

from .project import Problem


@dataclass(frozen=True)
class TaskPlan:
    """첫 작업과 변경 계획의 입력. 단위 구성과 공개, 확인은 별도 단계다."""

    task_id: str
    plan_id: str
    target: dict
    request: dict
    reason: str
    context: dict
    details: dict

    def records(self):
        """쓰기 전에 값을 검증하고 비교 가능한 JSON으로 고정한다."""
        if not all(_identifier(v) for v in (self.task_id, self.plan_id)) or not _text(self.reason):
            raise Problem("invalid_task_request", "작업/계획 식별자와 계획 이유를 확인해 주세요.", 2)
        return (self.task_id, _json_object(self.target), _json_object(self.request),
                self.plan_id, self.reason, _json_object(self.context), _json_object(self.details))


def _json_object(value):
    try:
        if type(value) is not dict:
            raise ValueError
        # 먼저 직렬화해 순환 참조, 과도한 깊이와 비유한 수를 거부한다.
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        encoded.encode("utf-8")
        pending = [value]
        while pending:
            item = pending.pop()
            if type(item) is dict:
                if any(type(key) is not str for key in item):
                    raise ValueError
                pending.extend(item.values())
            elif type(item) is list:
                pending.extend(item)
            elif item is not None and type(item) not in (str, int, float, bool):
                raise ValueError
        return encoded
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise Problem("invalid_task_request", "작업과 계획 상세에는 UTF-8 JSON 객체가 필요합니다. 값과 키 형식을 확인해 주세요.", 2) from error


def prepare_task(db, task: TaskPlan):
    """같은 트랜잭션에서 첫 작업과 계획을 저장한다. 재전달은 원본만 대조한다.

    현재 계획으로 공개하기 전의 초안이다. 후속 준비가 단위와 변경, 검사 의무를
    채운 뒤 현재 참조를 연결해야 한다. 이 반환은 사용자 확인이나 적용 허가가 아니다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "작업 준비는 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    if not isinstance(task, TaskPlan):
        raise Problem("invalid_task_request", "첫 작업과 계획 입력을 확인해 주세요.", 2)
    task_id, target, request, plan_id, reason, context, details = task.records()
    saved_task = db.execute("SELECT target_json, request_json FROM tasks WHERE id = ?", (task_id,)).fetchone()
    saved_plan = db.execute(
        "SELECT task_id, kind, previous_id, reason, context_json, details_json FROM plans WHERE id = ?",
        (plan_id,),
    ).fetchone()
    expected_plan = (task_id, "change", None, reason, context, details)
    if saved_task is not None or saved_plan is not None:
        if saved_task != (target, request) or saved_plan != expected_plan:
            raise Problem("task_conflict", "같은 식별자의 작업이나 첫 계획이 다르거나 일부만 있습니다. 기존 기록을 보존합니다.")
        return plan_id
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.execute("INSERT INTO tasks(id, target_json, request_json, created_at) VALUES(?, ?, ?, ?)",
               (task_id, target, request, created_at))
    db.execute(
        "INSERT INTO plans(id, task_id, kind, reason, context_json, details_json, created_at) "
        "VALUES(?, ?, 'change', ?, ?, ?, ?)", (plan_id, task_id, reason, context, details, created_at),
    )
    return plan_id


@dataclass(frozen=True)
class PlanCheck:
    """검사 의무. 결과나 실행 사실은 포함하지 않는다."""

    id: str
    requirement: str
    reason: str
    stage: str
    execution_policy: str
    details: dict


@dataclass(frozen=True)
class VerificationPlan:
    """첫 변경 계획과 함께 준비할 검사 범위와 의무."""

    id: str
    reason: str
    context: dict
    details: dict
    checks: tuple[PlanCheck, ...]


@dataclass(frozen=True)
class PlanChange:
    """단위 안의 논리 변경. 후보 파일이 있으면 기존 자료 ID로 연결한다."""

    id: str
    position: int
    action: str
    details: dict
    candidate_id: str | None = None


@dataclass(frozen=True)
class PlanUnit:
    """변경 묶음의 완료 조건과 선행 단위, 적용/복원 검사 참조."""

    id: str
    requirement: str
    apply_verification: str
    restore_verification: str
    completion: dict
    changes: tuple[PlanChange, ...]
    dependencies: tuple[str, ...] = ()
    apply_checks: tuple[str, ...] = ()
    restore_checks: tuple[str, ...] = ()


def _sequence(value, item_type):
    if not isinstance(value, (tuple, list)) or any(not isinstance(v, item_type) for v in value):
        raise Problem("invalid_plan_request", "계획 목록과 항목의 형식을 확인해 주세요.", 2)
    return tuple(value)


def _plan_rows(plan_id, verification, units):
    """DB 쓰기 전에 관계/JSON을 검증하고 순서에 무관한 행 묶음으로 고정한다."""
    if (not isinstance(verification, VerificationPlan) or not _identifier(verification.id)
            or verification.id == plan_id or not _text(verification.reason)):
        raise Problem("invalid_plan_request", "별도의 검증 계획 식별자와 이유가 필요합니다.", 2)
    policy = ("required", "not_required", "undetermined")
    checks = _sequence(verification.checks, PlanCheck)
    units = _sequence(units, PlanUnit)
    if not units:
        raise Problem("invalid_plan_request", "변경 계획에는 확인할 단위가 필요합니다.", 2)
    rows = {name: [] for name in ("checks", "units", "changes", "dependencies", "requirements")}
    check_ids, unit_ids, change_ids = set(), set(), set()
    for check in checks:
        if (not _identifier(check.id) or check.id in check_ids or check.requirement not in policy
                or not _text(check.reason) or check.stage not in ("minimum", "completion", "ci")
                or check.execution_policy not in ("fresh", "tool_reuse")):
            raise Problem("invalid_plan_request", "검사 식별자, 필요성, 이유와 실행 조건을 확인해 주세요.", 2)
        check_ids.add(check.id)
        rows["checks"].append((verification.id, check.id, check.requirement, check.reason,
                               check.stage, check.execution_policy, _json_object(check.details)))
    graph = {}
    for unit in units:
        if (not _identifier(unit.id) or unit.id in unit_ids or unit.requirement not in policy
                or unit.apply_verification not in policy or unit.restore_verification not in policy):
            raise Problem("invalid_plan_request", "단위 식별자와 적용/복원 검사 필요성을 확인해 주세요.", 2)
        unit_ids.add(unit.id)
        rows["units"].append((plan_id, unit.id, unit.requirement, unit.apply_verification,
                              unit.restore_verification, _json_object(unit.completion)))
        dependencies = _sequence(unit.dependencies, str)
        if (any(not _identifier(d) or d == unit.id for d in dependencies)
                or len(set(dependencies)) != len(dependencies)):
            raise Problem("invalid_plan_request", "선행 단위의 식별자와 중복/자기 참조를 확인해 주세요.", 2)
        graph[unit.id] = dependencies
        rows["dependencies"].extend((plan_id, unit.id, d) for d in dependencies)
        positions = set()
        for change in _sequence(unit.changes, PlanChange):
            if (not _identifier(change.id) or change.id in change_ids or type(change.position) is not int
                    or not 0 <= change.position < 2**63 or change.position in positions
                    or change.action not in ("create", "modify", "delete", "rename")
                    or (change.candidate_id is not None and not _identifier(change.candidate_id))):
                raise Problem("invalid_plan_request", "변경 식별자, 단위 안의 순서와 후보 참조를 확인해 주세요.", 2)
            change_ids.add(change.id)
            positions.add(change.position)
            rows["changes"].append((plan_id, change.id, unit.id, change.position, change.action,
                                    _json_object(change.details), change.candidate_id))
        for kind, requirement, refs in (("apply", unit.apply_verification, unit.apply_checks),
                                       ("restore", unit.restore_verification, unit.restore_checks)):
            refs = _sequence(refs, str)
            if (any(not _identifier(ref) or ref not in check_ids for ref in refs)
                    or len(set(refs)) != len(refs)
                    or (requirement == "required" and not refs)
                    or (requirement == "not_required" and refs)):
                raise Problem("invalid_plan_request", "단위의 적용/복원 검사 필요성과 실제 의무 목록이 맞지 않습니다.", 2)
            if any(c.requirement != "required" for c in checks if c.id in refs):
                raise Problem("invalid_plan_request", "단위의 필수 검사에 제외 또는 미확정 검사를 대신 연결할 수 없습니다.", 2)
            rows["requirements"].extend((plan_id, unit.id, kind, verification.id, ref) for ref in refs)
    # graphlib는 없는 노드도 자동 추가하므로 소유/존재를 먼저 검사한다.
    if any(d not in unit_ids for dependencies in graph.values() for d in dependencies):
        raise Problem("invalid_plan_request", "같은 계획에 없는 선행 단위가 있습니다.", 2)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise Problem("invalid_plan_request", "변경 단위가 서로를 기다리는 순환 관계입니다. 선행 순서를 확인해 주세요.", 2) from error
    return {name: sorted(values) for name, values in rows.items()}


def _stored_plan_rows(db, plan_id, verification_id):
    return {
        "checks": db.execute("SELECT plan_id, check_id, requirement, reason, stage, execution_policy, details_json "
                             "FROM checks WHERE plan_id=? ORDER BY check_id", (verification_id,)).fetchall(),
        "units": db.execute("SELECT plan_id, unit_id, requirement, apply_verification, restore_verification, completion_json "
                            "FROM units WHERE plan_id=? ORDER BY unit_id", (plan_id,)).fetchall(),
        "changes": db.execute("SELECT plan_id, change_id, unit_id, position, action, details_json, candidate_id "
                              "FROM changes WHERE plan_id=? ORDER BY change_id", (plan_id,)).fetchall(),
        "dependencies": db.execute("SELECT plan_id, unit_id, predecessor_id FROM unit_dependencies "
                                   "WHERE plan_id=? ORDER BY unit_id, predecessor_id", (plan_id,)).fetchall(),
        "requirements": db.execute("SELECT plan_id, unit_id, kind, verification_plan_id, check_id FROM unit_requirements "
                                   "WHERE plan_id=? ORDER BY unit_id, kind, verification_plan_id, check_id", (plan_id,)).fetchall(),
    }


def prepare_plan(db, task: TaskPlan, *, revision: int, verification: VerificationPlan, units):
    """첫 변경/검증 계획을 저장하고 같은 트랜잭션의 마지막에 현재 참조로 연결한다.

    호출자는 storage.transaction(..., write=True)를 사용하고 오류를 밖으로 전파한다.
    JSON 상세의 업무 의미/실제 대상과 후보는 호출자가 검증한다. 이 반환은 범위 해시나
    사용자 확인, 파일 적용/검사 완료가 아니다. 같은 현재 계획의 재전달만 재사용한다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "계획 준비는 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    if not isinstance(task, TaskPlan) or type(revision) is not int or not 0 <= revision < 2**63 - 1:
        raise Problem("invalid_plan_request", "작업 입력과 준비 전에 확인한 변경 번호를 확인해 주세요.", 2)
    task.records()
    expected = _plan_rows(task.plan_id, verification, units)
    verification_row = (task.task_id, "verification", None, verification.reason,
                        _json_object(verification.context), _json_object(verification.details))
    prepare_task(db, task)
    current = db.execute("SELECT current_change_plan_id, current_verification_plan_id, revision "
                         "FROM tasks WHERE id=?", (task.task_id,)).fetchone()
    saved = db.execute("SELECT task_id, kind, previous_id, reason, context_json, details_json FROM plans WHERE id=?",
                       (verification.id,)).fetchone()
    existing = _stored_plan_rows(db, task.plan_id, verification.id)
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
        candidate_id = row[-1]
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
    db.executemany("INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json,candidate_id) "
                   "VALUES(?,?,?,?,?,?,?)", expected["changes"])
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


@dataclass(frozen=True)
class DecisionRequest:
    """새 기록 ID와 준비 때 확인한 작업/계획/직전 결정. ID 자체는 허가 증명이 아니다."""

    id: str
    task_id: str
    plan_id: str
    previous_id: str | None = None


def _text(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _identifier(value):
    return _text(value) and not any(ord(c) < 32 for c in value)


def _current_decision(db, plan_id):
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
    if (not _identifier(row[0]) or row[1] != plan_id
            or (row[2] is not None and not _identifier(row[2]))
            or row[3] not in ("approved", "cancelled")
            or not isinstance(row[4], str) or re.fullmatch(r"[0-9a-f]{64}", row[4]) is None
            or not _text(row[5])):
        raise Problem("invalid_plan_decisions", "저장된 확인 이력의 형식이 올바르지 않습니다.")
    return row


def save_decisions(db, requests, *, operation, decision, scope_hash, evidence):
    """한 화면에서 확인한 변경 계획들을 같은 트랜잭션에 추가하거나 동일 재전달을 반환한다.

    호출자는 실제 대상/고정 계획/범위 해시를 재대조하고 확인을 받은 뒤,
    storage.transaction(..., write=True) 안에서 호출한다. evidence는 비밀값을
    제거한 최소 확인 근거다. 여기서 사람의 신원, 범위 해시나 OS 권한을 인증하지 않는다.
    오류를 트랜잭션 밖으로 전달해야 전체 묶음이 취소된다. 반환도 COMMIT 완료는 아니다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "확인 저장은 확인한 DB의 쓰기 트랜잭션 안에서 실행해야 합니다.")
    if (not isinstance(requests, (list, tuple)) or not requests
            or not _identifier(operation) or decision not in ("approved", "cancelled")
            or not isinstance(scope_hash, str) or re.fullmatch(r"[0-9a-f]{64}", scope_hash) is None):
        raise Problem("invalid_decision_request", "확인할 계획, 동작, 결정과 범위 형식을 확인해 주세요.", 2)
    requests = tuple(requests)
    for request in requests:
        if (not isinstance(request, DecisionRequest)
                or not all(_identifier(v) for v in (request.id, request.task_id, request.plan_id))
                or (request.previous_id is not None and not _identifier(request.previous_id))
                or request.id == request.previous_id):
            raise Problem("invalid_decision_request", "확인 기록의 식별자와 이전 참조를 확인해 주세요.", 2)
    if len({r.id for r in requests}) != len(requests) or len({r.plan_id for r in requests}) != len(requests):
        raise Problem("invalid_decision_request", "확인 묶음의 기록 또는 계획이 중복되어 있습니다.", 2)
    if (not isinstance(evidence, dict) or set(evidence) - {"channel", "response", "input_ref"}
            or not {"channel", "response"} <= set(evidence)
            or evidence["channel"] not in ("terminal", "agent")
            or not _text(evidence["response"])
            or ("input_ref" in evidence and not _text(evidence["input_ref"]))):
        raise Problem("invalid_decision_request", "확인을 받은 경로와 실제 응답 근거를 확인해 주세요.", 2)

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
        if len(plans) != 1 or plans[0][0] != request.task_id or plans[0][1] != "change":
            raise Problem("plan_mismatch", "같은 작업의 변경 계획을 확인하지 못했습니다. 다른 계획에 확인을 적용하지 않습니다.", 3)
        if plans[0][2] != request.plan_id:
            raise Problem("plan_changed", "준비 이후 현재 변경 계획이 달라졌습니다. 현재 계획을 다시 확인해 주세요.", 3)

        current = _current_decision(db, request.plan_id)
        expected = (request.id, request.plan_id, request.previous_id, decision, scope_hash, evidence_json)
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
