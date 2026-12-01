"""기존 작업 사본의 외부 WIKI 변경을 실제 입력에서 계획으로 준비한다."""

from dataclasses import asdict
from pathlib import Path

from ..errors import Problem
from ..plans.models import (ChangeAction, CheckStage, ExecutionPolicy, PlanChange,
                            PlanCheck, PlanUnit, Requirement, TaskPlan, VerificationPlan)
from ..plans.review import read_review
from ..plans.store import prepare_plan
from ..plans.validation import is_identifier
from ..platforms.windows.files import file_state, protected_file
from ..platforms.windows.paths import windows_path
from .connection import resolve_connection
from .discovery import find_module, resolve_project
from .store import read_settings


def prepare_connection(db, root: Path, wiki_path: str, *, task_id, plan_id, verification_id):
    """기존 DB의 쓰기 트랜잭션에서 계획만 저장한다. 같은 정상 연결이면 None이다.

    호출자는 DB 위치/소유와 쓰기 허용, 기존 미완료 요청과 이번 요청의 관계를 먼저
    확인한다. 같은 요청 재전달에는 같은 ID들을 사용한다. 최초 연결 행 생성, 이전
    JSON 정리, 내부/외부 전환은 별도 준비다. 입력 대기는 트랜잭션 정상 종료 뒤에 한다.
    반환은 경로/위치표의 관측과 저장된 계획이며, 권한 확인이나 적용 완료가 아니다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "연결 계획은 확인한 DB의 쓰기 트랜잭션 안에서 준비해야 합니다.")
    if (not isinstance(root, Path)
            or not all(is_identifier(value) for value in (task_id, plan_id, verification_id))
            or plan_id == verification_id):
        raise Problem("invalid_connection_request", "프로젝트 루트와 작업/변경/검증 계획 식별자를 확인해 주세요.", 2)
    try:
        windows_path(str(root), absolute=True)
        windows_path(wiki_path)
        wiki_path.encode("utf-8")
    except (ValueError, UnicodeError) as error:
        raise Problem("invalid_connection_request", "프로젝트 절대 경로와 지원하는 Windows WIKI 경로가 필요합니다.", 2) from error

    actual_root = resolve_project(str(root), root)
    if actual_root != root:
        raise Problem("project_mismatch", "발견한 프로젝트 루트를 그대로 전달해 주세요. 상위 프로젝트로 대체하지 않습니다.", 3)
    module = find_module(root)
    if module.local is not None and set(module.local) & {"wiki_path", "codex_path", "launch"}:
        raise Problem("connection_migration_required", "기존 JSON의 운영 설정이 남아 있습니다. 이전 상태를 확인한 뒤 연결을 변경해 주세요.", 3)
    if module.wiki["path"] is not None:
        raise Problem("connection_conflict", "내부 WIKI를 외부 경로로 바꾸려면 공유 설정의 전환 계획이 필요합니다.", 3)
    saved = read_settings(db, project_id=module.project_id, root=root)

    # 사용자 상대 입력은 터미널의 CWD가 아닌 확인한 프로젝트 루트에서 해석한다.
    candidate = Path(wiki_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    values = saved.values | {"wiki_path": str(candidate)}
    connection = resolve_connection(root, module, values)
    values["wiki_path"] = str(connection.wiki_root)
    # 위치표의 내용/식별은 승인 뒤 변경 감지에 쓴다. 문서 본문을 DB에 복제하지 않는다.
    try:
        with protected_file(connection.map_path) as stream:
            mapping = {"path": str(connection.map_path), **asdict(file_state(stream))}
    except OSError as error:
        raise Problem("wiki_map_access_failed", "위치표 본문을 끝까지 읽지 못했습니다. 기존 연결을 보존합니다.") from error
    if values == saved.values:
        return None
    if saved.revision == 2**63 - 1:
        raise Problem("invalid_connection_state", "현재 연결의 변경 번호를 더 늘릴 수 없습니다. 기록을 보존하고 확인해 주세요.")

    operation = "wiki.connect"
    task = TaskPlan(
        task_id, plan_id,
        {"project_id": module.project_id, "project_root": str(root),
         "module_path": module.path.relative_to(root).as_posix()},
        {"operation": operation, "wiki_path": str(connection.wiki_root)},
        "외부 WIKI 연결 변경",
        {"connection_revision": saved.revision, "before": saved.values,
         "wiki": module.wiki, "map": mapping},
        {"after": values},
    )
    ready = PlanCheck(
        "connection-ready", Requirement.REQUIRED, "현재 대상, 승인과 실행 조건 재확인",
        CheckStage.MINIMUM, ExecutionPolicy.FRESH,
        {"scope": ["project", "current_connection", "plan_decisions", "run_ownership",
                   "wiki", "map", "host_permissions"], "command": None},
    )
    applied = PlanCheck(
        "connection-applied", Requirement.REQUIRED, "반영한 연결과 완료 기록 재조회",
        CheckStage.COMPLETION, ExecutionPolicy.FRESH,
        {"scope": ["current_connection", "results"], "command": None},
    )
    restored = PlanCheck(
        "connection-restored", Requirement.REQUIRED, "이후 변경을 보존한 복원 결과 확인",
        CheckStage.COMPLETION, ExecutionPolicy.FRESH,
        {"scope": ["current_connection", "results"], "command": None},
    )
    verification = VerificationPlan(
        verification_id, "연결 변경 전후와 허용한 복원의 검증", {}, {},
        (ready, applied, restored),
    )
    unit = PlanUnit(
        "connection", Requirement.REQUIRED, Requirement.REQUIRED, Requirement.REQUIRED,
        {"apply_reason": "현용 연결과 적용 완료 기록을 같은 트랜잭션으로 저장",
         "restore_reason": "이번 적용 뒤 다른 변경이 없고 복원이 허용된 경우에만 이전 값 복원"},
        (PlanChange("connection-settings", 0, ChangeAction.MODIFY,
                    {"table": "current_connection", "before": saved.values, "after": values}),),
        apply_checks=(ready.id, applied.id), restore_checks=(restored.id,),
    )
    prepare_plan(db, task, revision=0, verification=verification, units=(unit,))
    return read_review(db, [task_id], operation=operation)
