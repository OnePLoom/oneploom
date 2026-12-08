"""계획 입력의 형식과 관계를 검사한다. DB와 실제 파일은 사용하지 않는다."""

from dataclasses import replace
from graphlib import CycleError, TopologicalSorter
import json
import re

from ..errors import Problem
from .models import (ChangeAction, ChangeTarget, CheckStage, DecisionChannel, DecisionRequest,
                     ExecutionPolicy, PlanChange, PlanCheck, PlanDecision, PlanUnit,
                     Requirement, TaskPlan, VerificationPlan)


def json_object(value):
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


def is_text(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def is_identifier(value):
    return is_text(value) and not any(ord(c) < 32 for c in value)


def _sequence(value, item_type):
    if not isinstance(value, (tuple, list)) or any(not isinstance(v, item_type) for v in value):
        raise Problem("invalid_plan_request", "계획 목록과 항목의 형식을 확인해 주세요.", 2)
    return tuple(value)


def validate_task(task):
    if not isinstance(task, TaskPlan):
        raise Problem("invalid_task_request", "첫 작업과 계획 입력을 확인해 주세요.", 2)
    if not all(is_identifier(v) for v in (task.task_id, task.plan_id)) or not is_text(task.reason):
        raise Problem("invalid_task_request", "작업/계획 식별자와 계획 이유를 확인해 주세요.", 2)


def validate_plan(plan_id, verification, units):
    """고정 값을 정규화하고 선행/검사 관계를 확인한다. 입력 객체는 변경하지 않는다."""
    if (not isinstance(verification, VerificationPlan) or not is_identifier(verification.id)
            or verification.id == plan_id or not is_text(verification.reason)):
        raise Problem("invalid_plan_request", "별도의 검증 계획 식별자와 이유가 필요합니다.", 2)
    checks = _sequence(verification.checks, PlanCheck)
    units = _sequence(units, PlanUnit)
    if not units:
        raise Problem("invalid_plan_request", "변경 계획에는 확인할 단위가 필요합니다.", 2)
    normalized_checks, normalized_units = [], []
    check_ids, unit_ids, change_ids = set(), set(), set()
    for check in checks:
        if not is_identifier(check.id) or check.id in check_ids or not is_text(check.reason):
            raise Problem("invalid_plan_request", "검사 식별자, 필요성, 이유와 실행 조건을 확인해 주세요.", 2)
        try:
            check = replace(check, requirement=Requirement(check.requirement), stage=CheckStage(check.stage),
                            execution_policy=ExecutionPolicy(check.execution_policy))
        except (ValueError, TypeError) as error:
            raise Problem("invalid_plan_request", "검사 식별자, 필요성, 이유와 실행 조건을 확인해 주세요.", 2) from error
        check_ids.add(check.id)
        normalized_checks.append(check)
    graph = {}
    for unit in units:
        if not is_identifier(unit.id) or unit.id in unit_ids:
            raise Problem("invalid_plan_request", "단위 식별자와 적용/복원 검사 필요성을 확인해 주세요.", 2)
        try:
            unit = replace(unit, requirement=Requirement(unit.requirement),
                           apply_verification=Requirement(unit.apply_verification),
                           restore_verification=Requirement(unit.restore_verification))
        except (ValueError, TypeError) as error:
            raise Problem("invalid_plan_request", "단위 식별자와 적용/복원 검사 필요성을 확인해 주세요.", 2) from error
        unit_ids.add(unit.id)
        dependencies = _sequence(unit.dependencies, str)
        if (any(not is_identifier(d) or d == unit.id for d in dependencies)
                or len(set(dependencies)) != len(dependencies)):
            raise Problem("invalid_plan_request", "선행 단위의 식별자와 중복/자기 참조를 확인해 주세요.", 2)
        graph[unit.id] = dependencies
        positions, changes = set(), []
        for change in _sequence(unit.changes, PlanChange):
            if (not is_identifier(change.id) or change.id in change_ids or type(change.position) is not int
                    or not 0 <= change.position < 2**63 or change.position in positions
                    or (change.candidate_id is not None and not is_identifier(change.candidate_id))):
                raise Problem("invalid_plan_request", "변경 식별자, 단위 안의 순서와 후보 참조를 확인해 주세요.", 2)
            try:
                change = replace(change, action=ChangeAction(change.action), target=ChangeTarget(change.target))
            except (ValueError, TypeError) as error:
                raise Problem("invalid_plan_request", "변경 식별자, 단위 안의 순서와 후보 참조를 확인해 주세요.", 2) from error
            change_ids.add(change.id)
            positions.add(change.position)
            if change.target in (ChangeTarget.CONNECTION, ChangeTarget.REGISTRATION) and (
                    change.action != ChangeAction.MODIFY or change.candidate_id is not None
                    or any(c.target == change.target for c in changes)):
                raise Problem("invalid_plan_request", "한 단위의 연결/명령 등록 변경은 후보 파일 없이 한 번의 논리 변경으로 묶어야 합니다.", 2)
            changes.append(change)
        normalized_refs = []
        for requirement, refs in ((unit.apply_verification, unit.apply_checks),
                                  (unit.restore_verification, unit.restore_checks)):
            refs = _sequence(refs, str)
            if (any(not is_identifier(ref) or ref not in check_ids for ref in refs)
                    or len(set(refs)) != len(refs)
                    or (requirement == Requirement.REQUIRED and not refs)
                    or (requirement == Requirement.NOT_REQUIRED and refs)):
                raise Problem("invalid_plan_request", "단위의 적용/복원 검사 필요성과 실제 의무 목록이 맞지 않습니다.", 2)
            if any(c.requirement != Requirement.REQUIRED for c in normalized_checks if c.id in refs):
                raise Problem("invalid_plan_request", "단위의 필수 검사에 제외 또는 미확정 검사를 대신 연결할 수 없습니다.", 2)
            normalized_refs.append(refs)
        normalized_units.append(replace(unit, changes=tuple(changes), dependencies=dependencies,
                                        apply_checks=normalized_refs[0], restore_checks=normalized_refs[1]))
    # graphlib는 없는 노드도 자동 추가하므로 소유/존재를 먼저 검사한다.
    if any(d not in unit_ids for dependencies in graph.values() for d in dependencies):
        raise Problem("invalid_plan_request", "같은 계획에 없는 선행 단위가 있습니다.", 2)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise Problem("invalid_plan_request", "변경 단위가 서로를 기다리는 순환 관계입니다. 선행 순서를 확인해 주세요.", 2) from error
    return replace(verification, checks=tuple(normalized_checks)), tuple(normalized_units)


def validate_decisions(requests, *, operation, decision, scope_hash, evidence):
    """확인 요청과 근거를 검사하고 외부 저장값을 정규화한다. 실제 승인을 대신하지 않는다."""
    if (not isinstance(requests, (list, tuple)) or not requests
            or not is_identifier(operation)
            or not isinstance(scope_hash, str) or re.fullmatch(r"[0-9a-f]{64}", scope_hash) is None):
        raise Problem("invalid_decision_request", "확인할 계획, 동작, 결정과 범위 형식을 확인해 주세요.", 2)
    try:
        decision = PlanDecision(decision)
    except (ValueError, TypeError) as error:
        raise Problem("invalid_decision_request", "확인할 계획, 동작, 결정과 범위 형식을 확인해 주세요.", 2) from error
    requests = tuple(requests)
    for request in requests:
        if (not isinstance(request, DecisionRequest)
                or not all(is_identifier(v) for v in (request.id, request.task_id, request.plan_id))
                or (request.previous_id is not None and not is_identifier(request.previous_id))
                or request.id == request.previous_id):
            raise Problem("invalid_decision_request", "확인 기록의 식별자와 이전 참조를 확인해 주세요.", 2)
    if len({r.id for r in requests}) != len(requests) or len({r.plan_id for r in requests}) != len(requests):
        raise Problem("invalid_decision_request", "확인 묶음의 기록 또는 계획이 중복되어 있습니다.", 2)
    if (not isinstance(evidence, dict) or set(evidence) - {"channel", "response", "input_ref"}
            or not {"channel", "response"} <= set(evidence)
            or not is_text(evidence["response"])
            or ("input_ref" in evidence and not is_text(evidence["input_ref"]))):
        raise Problem("invalid_decision_request", "확인을 받은 경로와 실제 응답 근거를 확인해 주세요.", 2)
    try:
        channel = DecisionChannel(evidence["channel"])
    except (ValueError, TypeError) as error:
        raise Problem("invalid_decision_request", "확인을 받은 경로와 실제 응답 근거를 확인해 주세요.", 2) from error
    return requests, decision, evidence | {"channel": channel.value}
