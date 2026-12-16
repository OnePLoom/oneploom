"""실제 WIKI 입력을 최초 준비 또는 기존 연결의 변경 계획으로 만든다."""

from contextlib import ExitStack
import os
from pathlib import Path
from uuid import uuid4

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_directory
from ..platforms.windows.ownership import directory_ownership
from ..plans.models import (ChangeAction, ChangeTarget, CheckStage, ExecutionPolicy, PlanChange,
                            PlanCheck, PlanUnit, Requirement, TaskPlan, VerificationPlan)
from ..plans.review import read_review
from ..plans.store import prepare_plan
from ..plans.validation import is_identifier, is_text
from ..platforms.windows.paths import windows_path
from ..state.database import SCHEMA_VERSION, transaction
from ..state.initialization import initialize_database
from .connection import resolve_connection
from .discovery import resolve_project
from .exclusion import protected_state_exclusion
from .folders import check_destination, inspect_parent
from .store import SavedSettings, approved_wiki_identity, read_settings
from .layout import LOCAL_DIRECTORY, check_state_layout


def prepare_connection(db, root: Path, wiki_path: str, *, task_id, plan_id, verification_id, create_under=None):
    """기존 DB의 쓰기 트랜잭션에서 계획만 저장한다. 같은 정상 연결이면 None이다.

    호출자는 DB 위치/소유와 쓰기 허용, 기존 미완료 요청과 이번 요청의 관계를 먼저
    확인한다. 같은 요청 재전달에는 같은 ID들을 사용한다. 최초 연결 행 생성은 별도 준비다. 입력 대기는 트랜잭션 정상 종료 뒤에 한다.
    반환은 경로/폴더의 관측과 저장된 계획이며, 권한 확인이나 적용 완료가 아니다.
    """
    if not db.in_transaction:
        raise Problem("state_transaction_required", "연결 계획은 확인한 DB의 쓰기 트랜잭션 안에서 준비해야 합니다.")
    _check_request(root, wiki_path, task_id, plan_id, verification_id)

    check_project(root)
    saved = read_settings(db, root=root)

    values, observed = connection_values(root, wiki_path, saved.values, first=create_under is not None)
    if observed.get("wiki_parent_identity") != create_under or create_under and saved.revision:
        raise Problem("connection_changed", "처음 확인한 WIKI 위치가 바뀌었습니다. 경로를 다시 확인해 주세요.", 3)
    before = saved.values
    if values == before:
        identity = observed["wiki_identity"]
        previous = approved_wiki_identity(db, saved)
        if previous == identity:
            return None
        before = before | {"wiki_identity": previous}
        values["wiki_identity"] = identity
    if saved.revision == 2**63 - 1:
        raise Problem("invalid_connection_state", "현재 연결의 변경 번호를 더 늘릴 수 없습니다. 기록을 보존하고 확인해 주세요.")

    task = _connection_task(root, saved, values, observed, task_id, plan_id, before=before)
    return prepare_connection_plan(db, task, verification_id)


def prepare_connection_plan(db, task, verification_id):
    """폴더 이동과 WIKI 선택은 별도 요청으로 기록하고 연결의 검사·저장 단위는 공유한다."""
    ready = PlanCheck(
        "connection-ready", Requirement.REQUIRED, "현재 대상, 승인과 실행 조건 재확인",
        CheckStage.MINIMUM, ExecutionPolicy.FRESH,
        {"scope": ["project", "current_connection", "plan_decisions", "run_ownership",
                   "wiki_identity"], "command": None},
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
                    {"table": "current_connection", "before": task.context["before"], "after": task.details["after"]},
                    target=ChangeTarget.CONNECTION),),
        apply_checks=(ready.id, applied.id), restore_checks=(restored.id,),
    )
    prepare_plan(db, task, revision=0, verification=verification, units=(unit,))
    return read_review(db, [task.task_id], operation=task.request["operation"])


def prepare_initial_connection(path: Path, root: Path, wiki_path: str, *, db_id, task_id, plan_id, verification_id,
                               create_under=None):
    """명시적으로 허용된 새 DB에 연결 기준과 첫 변경 계획을 함께 준비한다.

    호출자가 새 clone/기록 유실/이전 중단, 상태 위치와 생성 허용을 먼저 구분한다.
    같은 실제 루트의 실행 소유 안에서 설치/입력을 다시 대조하며, 프로젝트 내부
    생성은 로컬 제외 규칙을 먼저 준비/확인한다. 소유 획득은 생성 허가가 아니다.
    파일 부재만으로 호출하지 않는다. 기존 DB의 변환이나 자동 재개는
    수행하지 않는다. 새 WIKI 선택은 아직 계획이며 승인/실제 적용은 별도다.
    """
    _check_request(root, wiki_path, task_id, plan_id, verification_id)
    if not isinstance(path, Path) or not is_text(db_id):
        raise Problem("invalid_connection_request", "새 DB의 절대 파일 경로와 UTF-8 식별자를 전달해 주세요.", 2)
    with ExitStack() as protection:
        abandoned = protection.enter_context(directory_ownership(root))
        if abandoned:
            raise Problem("state_recovery_required", "이전 반영 작업의 비정상 종료가 관측됐습니다. 남은 기록을 확인한 뒤 재개해 주세요.", 3)
        # 실행 소유를 얻은 뒤 현재 설치와 입력을 다시 확인한다.
        check_project(root)
        project_identity = directory_identity(root)
        initial = SavedSettings(0, {}, str(uuid4()))
        values, observed = connection_values(root, wiki_path, initial.values, first=create_under is not None)
        if observed.get("wiki_parent_identity") != create_under:
            raise Problem("connection_changed", "첫 WIKI 위치가 달라졌습니다. 경로를 다시 확인해 주세요.", 3)
        task = _connection_task(root, initial, values, observed, task_id, plan_id)

        def prepare(db):
            db.execute("INSERT INTO current_connection(singleton,project_id,project_root,revision,project_identity) "
                       "VALUES(1,?,?,0,?)", (initial.project_id, str(root), project_identity))
            # 파일 생성 전 관측과 같은 요청인지 기존 prepare_task가 대조한다.
            # 작업 사본/WIKI 폴더가 바뀌면 구조와 연결 기준까지 같은 트랜잭션에서 취소된다.
            return prepare_connection(db, root, wiki_path, task_id=task_id, plan_id=plan_id,
                                      verification_id=verification_id, create_under=create_under)

        if path.is_relative_to(root):
            if not path.is_relative_to(root / LOCAL_DIRECTORY):
                raise Problem("unsupported_state_location", "프로젝트 내부의 새 DB는 로컬 상태 영역에만 준비할 수 있습니다.", 5)
            protection.enter_context(protected_state_exclusion(root, prepare=True))
            # 제외 확인 뒤에만 실제 DB 부모를 준비한다. 외부 최초 보존 폴더는 호출자가 확보한다.
            protection.enter_context(protected_directory(path.parent, create=True))
        review = initialize_database(path, db_id=db_id, task=task, prepare=prepare)
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
            current = read_review(db, [task_id], operation="wiki.connect")
            saved = read_settings(db, root=root)
            if current != review or saved != initial:
                raise Problem("connection_changed", "최초 준비 뒤 연결 또는 계획이 달라졌습니다. 남은 기록을 확인해 주세요.", 3)
    return current


def _check_request(root, wiki_path, task_id, plan_id, verification_id):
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


def check_project(root):
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "발견한 프로젝트 루트를 그대로 전달해 주세요. 상위 프로젝트로 대체하지 않습니다.", 3)
    check_state_layout(root)


def connection_values(root, wiki_path, settings, *, first=False):
    # 사용자 상대 입력은 터미널의 CWD가 아닌 확인한 프로젝트 루트에서 해석한다.
    try:
        windows_path(wiki_path)
    except (ValueError, TypeError) as error:
        raise Problem("invalid_connection_request", "지원하는 Windows WIKI 경로가 필요합니다.", 2) from error
    candidate = Path(wiki_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = Path(os.path.abspath(candidate))
    check_destination(root, candidate)
    values = settings | {"wiki_path": str(candidate)}
    try:
        connection = resolve_connection(root, values)
    except Problem as error:
        if error.reason != "wiki_not_found" or not first or settings:
            raise
        return values, {"wiki_parent_identity": inspect_parent(root, candidate)}
    if connection.wiki_root != candidate:
        raise Problem("unsupported_wiki_location", "링크나 별칭 대신 WIKI의 실제 폴더를 지정해 주세요.", 5)
    values["wiki_path"] = str(connection.wiki_root)
    # 문서 연결표가 아닌 실제 WIKI 폴더를 확인한 대상으로 고정한다.
    return values, {"wiki_identity": directory_identity(connection.wiki_root, operating_root=True)}


def _connection_task(root, saved, values, observed, task_id, plan_id, *, before=None):
    return TaskPlan(
        task_id, plan_id,
        {"project_id": saved.project_id, "project_root": str(root)},
        {"operation": "wiki.connect", "wiki_path": values["wiki_path"]},
        "WIKI 연결 변경",
        {"connection_revision": saved.revision, "before": saved.values if before is None else before,
         **observed},
        {"after": values},
    )
