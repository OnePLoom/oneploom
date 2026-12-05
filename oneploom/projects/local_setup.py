"""내부 WIKI의 경로를 복제하지 않고 새 작업 사본의 로컬 상태를 준비한다."""

import json

from ..errors import Problem
from ..plans.models import (ChangeAction, ChangeTarget, CheckStage, ExecutionPolicy, PlanChange, PlanCheck,
                            PlanUnit, Requirement, TaskPlan, VerificationPlan)
from ..plans.review import read_review
from ..plans.store import prepare_plan
from ..platforms.windows.files import directory_identity
from ..platforms.windows.paths import windows_path
from ..state.database import inspect_database
from ..state.initialization import initialize_database
from .connection import read_map_state, resolve_connection
from .discovery import find_module
from .layout import LOCAL_DIRECTORY
from .store import read_settings


OPERATION = "local.prepare"


def local_target(root, module, wiki_path=None):
    """공유 상대 위치만 사용한다. connect를 내부/외부 전환으로 해석하지 않는다."""
    if module.wiki["path"] is None:
        raise Problem("connection_conflict", "내부 WIKI의 공유 위치가 필요합니다.", 3)
    connection = resolve_connection(root, module, {})
    if wiki_path is not None:
        try:
            windows_path(wiki_path)
            candidate = (root / wiki_path).resolve(strict=True)
        except (OSError, ValueError, RuntimeError) as error:
            raise Problem("connection_conflict", "공유 설정과 다른 WIKI로 바꾸려면 별도 전환 계획이 필요합니다.", 3) from error
        if candidate != connection.wiki_root:
            raise Problem("connection_conflict", "내부 WIKI의 공유 위치와 입력한 위치가 다릅니다. 공유 설정을 자동 변경하지 않습니다.", 3)
    return connection


def _task(root, module, task_id, plan_id):
    connection = local_target(root, module)
    return TaskPlan(
        task_id, plan_id,
        {"project_id": module.project_id, "project_root": str(root),
         "module_path": module.path.relative_to(root).as_posix()},
        {"operation": OPERATION}, "내부 WIKI 작업 사본의 첫 로컬 준비",
        {"project_identity": directory_identity(root), "wiki": module.wiki,
         "map": read_map_state(connection.map_path)},
        {"state_path": f"{LOCAL_DIRECTORY}/state/state.db"},
    )


def prepare_local(db, root, *, task_id, plan_id, verification_id):
    """초기 DB의 기준 행과 함께 호출한다. 운영 선택을 가짜 변경으로 기록하지 않는다."""
    module = find_module(root)
    saved = read_settings(db, project_id=module.project_id, root=root)
    if saved.revision != 0 or saved.values:
        raise Problem("local_setup_conflict", "새 로컬 준비의 기준 상태가 아닙니다. 기존 운영 선택을 보존합니다.", 3)
    task = _task(root, module, task_id, plan_id)
    ready = PlanCheck("local-ready", Requirement.REQUIRED, "공유 위치와 실제 작업 사본 재확인",
                      CheckStage.MINIMUM, ExecutionPolicy.FRESH,
                      {"scope": ["project", "wiki", "map", "state_exclusion"], "command": None})
    applied = PlanCheck("local-active", Requirement.REQUIRED, "같은 DB의 인계와 운영 조회 확인",
                        CheckStage.COMPLETION, ExecutionPolicy.FRESH,
                        {"scope": ["handoff", "current_connection"], "command": None})
    verification = VerificationPlan(verification_id, "새 로컬 기록의 보존과 사용 준비 확인", {}, {}, (ready, applied))
    unit = PlanUnit("local-state", Requirement.REQUIRED, Requirement.REQUIRED, Requirement.NOT_REQUIRED,
                    {"apply_reason": "확인받은 최초 DB를 로컬 상태 영역에 인계",
                     "restore_reason": "기존 파일을 교체하지 않으며 생성 기록은 자동 삭제하지 않음"},
                    (PlanChange("local-database", 0, ChangeAction.CREATE,
                                {"root": "code", "path": task.details["state_path"]}),),
                    apply_checks=(ready.id, applied.id))
    prepare_plan(db, task, revision=0, verification=verification, units=(unit,))
    return read_review(db, [task_id], operation=OPERATION)


def prepare_initial_local(path, root, *, db_id, task_id, plan_id, verification_id):
    """호출자가 확보한 최초 보존 폴더에만 준비한다. 프로젝트 잠금은 호출자가 유지한다."""
    module = find_module(root)
    task = _task(root, module, task_id, plan_id)

    def prepare(db):
        db.execute("INSERT INTO current_connection(singleton,project_id,project_root,revision,project_identity) "
                   "VALUES(1,?,?,0,?)", (module.project_id, str(root), task.context["project_identity"]))
        return prepare_local(db, root, task_id=task_id, plan_id=plan_id, verification_id=verification_id)

    review = initialize_database(path, db_id=db_id, task=task, prepare=prepare)
    with inspect_database(path) as db:
        current = read_review(db, [task_id], operation=OPERATION)
        if current != review:
            raise Problem("local_setup_changed", "최초 준비 뒤 계획이 달라졌습니다. 남은 기록을 확인해 주세요.", 3)
        check_local_review(db, root, current)
    return current


def check_local_review(db, root, review):
    """승인/중단 재개에 같은 원래 범위를 대조한다. 인계 중인 DB에도 새 값을 쓰지 않는다."""
    module = find_module(root)
    task_id = review.plans[0].task_id
    plan_id = review.plans[0].plan_id
    task = _task(root, module, task_id, plan_id)
    try:
        plan, = json.loads(review.scope_json)["plans"]
        unit, = plan["units"]
        change, = plan["changes"]
    except (KeyError, TypeError, ValueError) as error:
        raise Problem("local_setup_changed", "지원하는 첫 로컬 준비의 계획 구조가 아닙니다.", 3) from error
    expected = {"root": "code", "path": task.details["state_path"]}
    row = db.execute("SELECT revision,wiki_path,codex_path,launch_args,launch_context FROM current_connection").fetchone()
    if (review.operation != OPERATION or plan["target"] != task.target or plan["request"] != task.request
            or plan["change"]["context"] != task.context or plan["change"]["details"] != task.details
            or row != (0, None, None, None, None)
            or change["action"] != ChangeAction.CREATE or change["target"] != ChangeTarget.FILE
            or change["details"] != expected or change["candidate_id"] is not None
            or change["unit_id"] != unit["id"] or unit["dependencies"]
            or unit["requirement"] != Requirement.REQUIRED
            or unit["apply_verification"] != Requirement.REQUIRED
            or unit["restore_verification"] != Requirement.NOT_REQUIRED):
        raise Problem("local_setup_changed", "최초 준비 뒤 공유 WIKI, 위치표 또는 로컬 기준이 달라졌습니다. 기존 기록을 보존하고 계획을 다시 확인해 주세요.", 3)
    return local_target(root, module)
