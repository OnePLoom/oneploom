"""인계 상태에 따른 운영 DB 접근 경계. 계획이나 프로젝트 기능을 불러오지 않는다."""

from dataclasses import asdict, dataclass
from enum import StrEnum, unique
import json
from pathlib import Path, PureWindowsPath
import re

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_database
from ..platforms.windows.paths import windows_path
from .handoff_format import confirmation_json


@unique
class HandoffPhase(StrEnum):
    PREPARED = "prepared"
    RECEIVED = "received"
    RELEASED = "released"
    ACTIVE = "active"


@dataclass(frozen=True)
class HandoffLocation:
    path: str
    root_identity: str
    database_identity: str


def validate_location(value):
    if not isinstance(value, HandoffLocation) or not all(
            isinstance(item, str) and item.strip() and not any(ord(c) < 32 for c in item)
            for item in (value.path, value.root_identity, value.database_identity)):
        raise Problem("invalid_handoff_location", "실제 확인한 DB 위치와 폴더/파일 식별이 필요합니다.", 2)
    try:
        for item in asdict(value).values():
            item.encode("utf-8")
        path = windows_path(value.path, absolute=True)
        if path.name.casefold() != "state.db" or any(part in (".", "..") for part in value.path.replace("\\", "/").split("/")):
            raise ValueError("state.db required")
    except ValueError as error:
        raise Problem("invalid_handoff_location", "인계 위치에는 검증한 상태 폴더의 state.db 절대 경로가 필요합니다.", 2) from error
    return value


def connection_path(db):
    """SQLite 내부의 확장 경로 표기를 기존 기록과 비교하는 로컬 절대 경로로 돌린다."""
    paths = [path for _, name, path in db.execute("PRAGMA database_list") if name == "main"]
    if len(paths) != 1 or not paths[0]:
        raise Problem("handoff_wrong_database", "실제 상태 DB 연결 위치가 필요합니다.", 3)
    value = paths[0].removeprefix("\\\\?\\")
    try:
        windows_path(value, absolute=True)
    except ValueError as error:
        raise Problem("handoff_wrong_database", "실제 상태 DB의 로컬 절대 경로를 확인하지 못했습니다.", 3) from error
    return Path(value)


def connection_location(db):
    """열린 DB 경로의 현재 파일/부모 식별을 확인한다. 본문 전체를 읽거나 복사하지 않는다."""
    path = connection_path(db)
    with protected_database(path) as identity:
        return HandoffLocation(str(path), directory_identity(path.parent), identity)


def same_location(expected, observed):
    return (PureWindowsPath(expected.path) == PureWindowsPath(observed.path)
            and expected.root_identity == observed.root_identity
            and expected.database_identity == observed.database_identity)


def _active_target(db):
    """최초 활성화의 근거는 보존하고 확인한 이동이 있으면 경로만 그 위치로 대조한다."""
    if not db.in_transaction:
        raise Problem("state_transaction_required", "운영 가능 여부는 같은 DB 트랜잭션에서 확인해야 합니다.", 3)
    rows = db.execute("SELECT attempt_id,state,target_json,payload_json,payload_sha256,receipt_id,receipt_json,"
                      "source_confirmation_json,activated_at FROM main.handoffs").fetchmany(2)
    if not rows:
        return
    if len(rows) != 1:
        raise Problem("invalid_handoff_record", "현재 DB의 최초 인계를 하나로 확인할 수 없습니다.", 3)
    attempt, phase, target_json, payload, digest, receipt, received_files, confirmation, activated = rows[0]
    try:
        phase = HandoffPhase(phase)
    except ValueError as error:
        raise Problem("invalid_handoff_record", "지원하는 인계 상태가 아닙니다.", 3) from error
    if phase is not HandoffPhase.ACTIVE:
        raise Problem("handoff_pending", "최초 기록 인계가 끝나지 않았습니다. 일반 변경이나 시작 전에 기존 인계를 확인하고 재개해 주세요.", 3)
    try:
        target = validate_location(HandoffLocation(**json.loads(target_json)))
        expected = confirmation_json(payload_json=payload, payload_sha256=digest, receipt_id=receipt,
                                     receipt_json=received_files, target=asdict(target))
        if (target_json != json.dumps(asdict(target), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or not isinstance(receipt, str) or not receipt.strip()
                or not isinstance(activated, str) or not activated.strip()
                or confirmation != expected):
            raise ValueError("confirmation mismatch")
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("invalid_handoff_record", "활성화한 대상과 원본 확인 기록을 대조하지 못했습니다.", 3) from error
    if db.execute("SELECT kind,state,cancel_requested_at,unresolved_reason FROM main.attempts WHERE id=?",
                  (attempt,)).fetchone() != ("handoff", "ended", None, None):
        raise Problem("handoff_attempt_changed", "활성화 기록과 인계 시도의 종료가 일치하지 않습니다.", 3)
    moved = db.execute("SELECT state_path FROM project_moves ORDER BY revision DESC LIMIT 1").fetchone()
    if moved:
        return validate_location(HandoffLocation(moved[0], target.root_identity, target.database_identity))
    return target


def check_operating_state(db):
    """일반 저장과 운영 설정 소비 전에 현재 인계 상태를 대조한다. 인계 없는 DB도 허용한다."""
    target = _active_target(db)
    if target and not same_location(target, connection_location(db)):
        raise Problem("handoff_location_changed", "활성화한 실제 상태 폴더/DB와 현재 연결이 다릅니다. 사본을 운영 위치로 사용하지 않습니다.", 3)


def check_moved_database(db, previous_path):
    """이동 직전의 경로와 현재의 실제 상태 폴더·DB를 모두 증명할 때만 재연결을 준비한다."""
    target = _active_target(db)
    actual = connection_location(db)
    if (not target or Path(target.path) != previous_path
            or actual.root_identity != target.root_identity or actual.database_identity != target.database_identity):
        raise Problem("handoff_location_changed", "기존 상태 폴더와 DB의 이동을 확인할 수 없습니다. 복사본에 원래 연결을 적용하지 않습니다. 원래 작업 폴더와 상태 파일을 확인해 주세요.", 3)
