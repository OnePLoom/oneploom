"""변경 계획과 검사, 확인의 입력 자료형과 의미별 고정 값."""

from dataclasses import dataclass
from enum import StrEnum, unique


@unique
class Requirement(StrEnum):
    REQUIRED = "required"
    NOT_REQUIRED = "not_required"
    UNDETERMINED = "undetermined"


@unique
class CheckStage(StrEnum):
    MINIMUM = "minimum"
    COMPLETION = "completion"
    CI = "ci"


@unique
class ExecutionPolicy(StrEnum):
    FRESH = "fresh"
    TOOL_REUSE = "tool_reuse"


@unique
class ChangeAction(StrEnum):
    CREATE = "create"
    MODIFY = "modify"
    DELETE = "delete"
    RENAME = "rename"


@unique
class VerificationKind(StrEnum):
    APPLY = "apply"
    RESTORE = "restore"


@unique
class PlanKind(StrEnum):
    CHANGE = "change"
    VERIFICATION = "verification"
    MAINTENANCE = "maintenance"


@unique
class PlanDecision(StrEnum):
    APPROVED = "approved"
    CANCELLED = "cancelled"


@unique
class DecisionChannel(StrEnum):
    TERMINAL = "terminal"
    AGENT = "agent"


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


@dataclass(frozen=True)
class PlanCheck:
    """검사 의무. 결과나 실행 사실은 포함하지 않는다."""

    id: str
    requirement: Requirement | str
    reason: str
    stage: CheckStage | str
    execution_policy: ExecutionPolicy | str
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
    action: ChangeAction | str
    details: dict
    candidate_id: str | None = None


@dataclass(frozen=True)
class PlanUnit:
    """변경 묶음의 완료 조건과 선행 단위, 적용/복원 검사 참조."""

    id: str
    requirement: Requirement | str
    apply_verification: Requirement | str
    restore_verification: Requirement | str
    completion: dict
    changes: tuple[PlanChange, ...]
    dependencies: tuple[str, ...] = ()
    apply_checks: tuple[str, ...] = ()
    restore_checks: tuple[str, ...] = ()


@dataclass(frozen=True)
class DecisionRequest:
    """새 기록 ID와 준비 때 확인한 작업/계획/직전 결정. ID 자체는 허가 증명이 아니다."""

    id: str
    task_id: str
    plan_id: str
    previous_id: str | None = None
