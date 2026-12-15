"""저장된 현용 연결과 연결 변경 계획을 해석한다. 생성과 실제 반영은 하지 않는다."""

from dataclasses import dataclass
import json
from pathlib import Path

from .config import parse_settings
from ..errors import Problem
from ..plans.models import ChangeAction, ChangeTarget, PlanDecision, Requirement
from ..plans.store import read_current_decision
from ..platforms.windows.files import directory_identity
from ..platforms.windows.paths import windows_path
from ..state.access import check_moved_database, check_operating_state
from .layout import LOCAL_DIRECTORY


@dataclass
class SavedSettings:
    """같은 DB 조회에서 읽은 변경 번호와 운영 값. 실행 허가나 현재 WIKI 접근 가능성은 아니다."""

    revision: int
    values: dict
    project_id: str


def read_settings(db, *, root: Path, project_id: str | None = None) -> SavedSettings:
    """state.database.transaction 안에서 대상과 값을 대조한다. 빈 설정으로 보충하거나 DB를 고치지 않는다."""
    if not db.in_transaction:
        raise Problem("state_transaction_required", "연결 조회는 확인한 DB 트랜잭션 안에서 실행해야 합니다.")
    if (not isinstance(root, Path) or project_id is not None and
            (not isinstance(project_id, str) or not project_id.strip() or any(ord(c) < 32 for c in project_id))):
        raise Problem("invalid_state_request", "조회할 프로젝트 식별자와 경로를 확인해 주세요.", 2)
    check_operating_state(db)
    saved, previous = _binding(db, root, project_id)
    try:
        if not previous.samefile(root):
            raise ValueError("different working copy")
    except (ValueError, OSError) as error:
        raise Problem("state_mismatch", "저장된 프로젝트 위치와 다릅니다. 같은 폴더를 옮겼다면 새 위치에서 oneploom을 실행해 확인해 주세요.", 3) from error
    return saved


def read_move_source(db, root):
    """일반 조회에서 허용하지 않는 경로 변경은 최초 인계한 실물과 대조한다."""
    saved, previous = _binding(db, root, None)
    check_moved_database(db, previous / LOCAL_DIRECTORY / "state/state.db")
    return saved, previous


def _binding(db, root, project_id):
    rows = db.execute(
        "SELECT singleton, project_id, project_root, revision, wiki_path, codex_path, "
        "project_identity FROM current_connection"
    ).fetchmany(2)
    if not rows:
        raise Problem("connection_state_missing", "상태 DB에 현재 연결 기록이 없습니다. 최초 연결 준비 또는 복구 상태를 확인해 주세요.", 3)
    if len(rows) != 1:
        raise Problem("invalid_connection_state", "상태 DB의 현재 연결이 하나로 정해져 있지 않습니다. 기존 기록을 보존해 주세요.")
    singleton, stored_id, stored_root, revision, wiki, codex, identity = rows[0]
    if (type(singleton) is not int or singleton != 1 or type(revision) is not int
            or not 0 <= revision < 2**63 or not isinstance(stored_id, str) or not stored_id.strip()
            or any(ord(c) < 32 for c in stored_id)
            or not isinstance(identity, str) or len(identity) != 64
            or any(char not in "0123456789abcdef" for char in identity)):
        raise Problem("invalid_connection_state", "현재 연결의 식별 또는 변경 번호 형식이 올바르지 않습니다.")
    if project_id is not None and stored_id != project_id:
        raise Problem("state_mismatch", "상태 DB의 연결이 다른 프로젝트에 속합니다. 기존 기록을 사용하지 않습니다.")
    try:
        windows_path(stored_root, absolute=True)
        windows_path(str(root), absolute=True)
        if not root.is_dir() or ".." in Path(stored_root).parts:
            raise ValueError("different working copy")
    except (ValueError, OSError) as error:
        raise Problem("state_mismatch", "상태 DB의 작업 사본과 현재 프로젝트를 대조할 수 없습니다. 경로 변경 또는 복구가 필요한지 확인해 주세요.") from error
    if directory_identity(root) != identity:
        raise Problem("state_mismatch", "기록을 준비한 실제 작업 폴더와 현재 폴더가 다릅니다. 기존 기록을 보존하고 사본 또는 복구 상태를 확인해 주세요.", 3)

    values = {}
    if wiki is not None:
        values["wiki_path"] = wiki
    if codex is not None:
        values["codex_path"] = codex
    try:
        parse_settings(values)
    except Problem as error:
        raise Problem("invalid_connection_state", "저장된 운영 연결의 형식이 올바르지 않습니다. 원본을 보존하고 확인해 주세요.") from error
    return SavedSettings(revision, values, stored_id), Path(stored_root)


def pending_connection_tasks(db):
    """같은 작업 사본을 확인한 뒤 완료·취소되지 않은 연결만 찾는다."""
    for task_id, plan_id in db.execute(
            "SELECT t.id,t.current_change_plan_id FROM tasks t WHERE "
            "json_extract(t.request_json,'$.operation') ='wiki.connect' AND NOT EXISTS "
            "(SELECT 1 FROM attempts a JOIN attempt_connections c ON c.attempt_id=a.id "
            "WHERE a.plan_id=t.current_change_plan_id AND a.state='ended') AND NOT EXISTS "
            "(SELECT 1 FROM attempts a JOIN handoffs h ON h.attempt_id=a.id "
            "WHERE a.plan_id=t.current_change_plan_id AND h.state='active')"):
        decision = read_current_decision(db, plan_id)
        if decision is None or decision[3] != PlanDecision.CANCELLED:
            yield task_id


def parse_connection_change(scope):
    """공통 계획 중 이 저장기가 지원하는 단일 WIKI 연결 수정만 해석한다."""
    try:
        plan = json.loads(scope)["plans"][0]
        context, details = plan["change"]["context"], plan["change"]["details"]
        before, after, revision = context["before"], details["after"], context["connection_revision"]
        parse_settings(before)
        parse_settings(after)
        change, = plan["changes"]
        unit, = plan["units"]
        windows_path(plan["target"]["project_root"], absolute=True)
        if (type(revision) is not int or not 0 <= revision < 2**63 - 1
                or set(plan["target"]) != {"project_id", "project_root"}
                or set(context) != {"connection_revision", "before", "wiki_identity"}
                or not isinstance(context["wiki_identity"], str) or len(context["wiki_identity"]) != 64
                or any(c not in "0123456789abcdef" for c in context["wiki_identity"])
                or set(details) != {"after"}
                or set(plan["request"]) != {"operation", "wiki_path"}
                or plan["request"]["operation"] != "wiki.connect"
                or after != before | {"wiki_path": plan["request"]["wiki_path"]} or after == before
                or change["target"] != ChangeTarget.CONNECTION or change["action"] != ChangeAction.MODIFY
                or change["candidate_id"] is not None or change["unit_id"] != unit["id"]
                or any(unit[name] != Requirement.REQUIRED for name in ("requirement", "apply_verification", "restore_verification"))
                or unit["dependencies"]
                or change["details"] != {"table": "current_connection", "before": before, "after": after}):
            raise ValueError("unsupported connection change")
        return plan, before, after, revision, change, unit
    except (KeyError, TypeError, ValueError, Problem) as error:
        raise Problem("invalid_connection_plan", "지원하는 WIKI 연결 변경 계획인지 확인해 주세요. 기존 값을 보존합니다.") from error
