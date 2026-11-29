"""공통 변경 계획의 확인 이력을 보존한다. 실제 확인과 파일 적용은 호출자가 담당한다."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re

from .project import Problem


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
