"""저장된 현용 연결과 연결 변경 계획을 해석한다. 생성과 실제 반영은 하지 않는다."""

from dataclasses import dataclass
import json
from pathlib import Path

from .config import parse_settings
from ..errors import Problem
from ..plans.models import ChangeAction, ChangeTarget, Requirement
from ..platforms.windows.files import directory_identity
from ..platforms.windows.paths import windows_path
from ..state.access import check_operating_state


@dataclass
class SavedSettings:
    """같은 DB 조회에서 읽은 변경 번호와 운영 값. 실행 허가나 현재 WIKI 접근 가능성은 아니다."""

    revision: int
    values: dict


def read_settings(db, *, project_id: str, root: Path) -> SavedSettings:
    """state.database.transaction 안에서 대상과 값을 대조한다. 빈 설정으로 보충하거나 DB를 고치지 않는다."""
    if not db.in_transaction:
        raise Problem("state_transaction_required", "연결 조회는 확인한 DB 트랜잭션 안에서 실행해야 합니다.")
    if (not isinstance(project_id, str) or not project_id.strip()
            or any(ord(c) < 32 for c in project_id) or not isinstance(root, Path)):
        raise Problem("invalid_state_request", "조회할 프로젝트 식별자와 경로를 확인해 주세요.", 2)
    check_operating_state(db)
    rows = db.execute(
        "SELECT singleton, project_id, project_root, revision, wiki_path, codex_path, "
        "launch_args, launch_context, project_identity FROM current_connection"
    ).fetchmany(2)
    if not rows:
        raise Problem("connection_state_missing", "상태 DB에 현재 연결 기록이 없습니다. 최초 연결 준비 또는 복구 상태를 확인해 주세요.", 3)
    if len(rows) != 1:
        raise Problem("invalid_connection_state", "상태 DB의 현재 연결이 하나로 정해져 있지 않습니다. 기존 기록을 보존해 주세요.")
    singleton, stored_id, stored_root, revision, wiki, codex, args, context, identity = rows[0]
    if (type(singleton) is not int or singleton != 1 or type(revision) is not int
            or not 0 <= revision < 2**63 or not isinstance(stored_id, str) or not stored_id.strip()
            or any(ord(c) < 32 for c in stored_id)
            or not isinstance(identity, str) or len(identity) != 64
            or any(char not in "0123456789abcdef" for char in identity)):
        raise Problem("invalid_connection_state", "현재 연결의 식별 또는 변경 번호 형식이 올바르지 않습니다.")
    if stored_id != project_id:
        raise Problem("state_mismatch", "상태 DB의 연결이 다른 프로젝트에 속합니다. 기존 기록을 사용하지 않습니다.")
    try:
        windows_path(stored_root, absolute=True)
        windows_path(str(root), absolute=True)
        if not root.is_dir() or not Path(stored_root).samefile(root):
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
    if args is not None or context is not None:
        try:
            if not isinstance(args, str):
                raise ValueError("launch_args must be JSON text")
            values["launch"] = {"args": json.loads(args), "context": context}
        except (ValueError, RecursionError) as error:
            raise Problem("invalid_connection_state", "저장된 실행 옵션의 JSON 형식이 올바르지 않습니다.") from error
    try:
        parse_settings(values)
    except Problem as error:
        raise Problem("invalid_connection_state", "저장된 운영 연결의 형식이 올바르지 않습니다. 원본을 보존하고 확인해 주세요.") from error
    return SavedSettings(revision, values)


def parse_connection_change(scope):
    """공통 계획 중 이 저장기가 지원하는 단일 외부 연결 수정만 해석한다."""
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
                or set(plan["target"]) != {"project_id", "project_root", "module_path"}
                or set(context) != {"connection_revision", "before", "wiki", "map"}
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
        raise Problem("invalid_connection_plan", "지원하는 외부 WIKI 연결 변경 계획인지 확인해 주세요. 기존 값을 보존합니다.") from error
