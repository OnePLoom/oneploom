"""인계 대상의 파일 생성/검증을 기록한다. 파일 쓰기는 이 짧은 저장 밖에서 수행한다."""

import json

from ..errors import Problem
from ..plans.validation import json_object
from ..platforms.windows.files import FileObservation
from .access import HandoffPhase, connection_location
from .handoff_format import CopyPhase, validate_copy_progress
from .handoff_records import _at_location, _check_frozen_content, _matching_record, read_handoff_record


def record_copy_progress(db, expected, *, path, identity, phase=None, file=None):
    """새 폴더 또는 파일 생성, 같은 파일의 본문 확인만 순서대로 기록한다.

    phase=None은 폴더다. 파일은 CREATED 뒤 VERIFIED로만 이동한다. 실제 열린
    파일/폴더의 보호는 호출자가 유지해야 하며 이 함수는 관측을 받아 저장한다.
    """
    current = _matching_record(db, expected)
    _at_location(db, current.target, connection_location(db))
    if current.phase is not HandoffPhase.PREPARED:
        raise Problem("handoff_wrong_phase", "수신 전 대상에서만 복사 진행을 기록할 수 있습니다.", 3)
    payload = _check_frozen_content(db, current)
    progress = (json.loads(current.copy_progress_json) if current.copy_progress_json is not None
                else {"directories": [], "files": []})
    if phase is not None and not isinstance(phase, CopyPhase):
        raise Problem("invalid_handoff_progress", "지원하는 파일 복사 단계를 지정해 주세요.", 2)
    kind = "directories" if phase is None else "files"
    entry = {"path": path, "identity": identity}
    if phase is not None:
        entry["phase"] = phase.value
    previous = next((item for item in progress[kind] if item["path"] == path), None)
    if previous is not None and previous["identity"] != identity:
        raise Problem("handoff_copy_conflict", "이미 만든 대상의 식별을 바꾸지 않습니다.", 3)
    if phase is CopyPhase.VERIFIED:
        source = next((item for item in payload["files"] if item["path"] == path), None)
        if (previous is None or not isinstance(file, FileObservation) or file.identity != identity
                or source is None or (file.sha256, file.size) != (source.get("sha256"), source.get("size"))):
            raise Problem("handoff_copy_mismatch", "생성 기록과 실제로 확인한 사본의 내용이 맞지 않습니다.", 3)
    elif file is not None:
        raise Problem("invalid_handoff_progress", "본문 관측은 파일 검증 단계에서만 기록합니다.", 2)
    if previous is not None:
        if previous == entry:
            return current
        if previous.get("phase") != CopyPhase.CREATED or phase is not CopyPhase.VERIFIED:
            raise Problem("handoff_copy_conflict", "기존 복사 단계를 되돌리거나 다른 대상으로 바꾸지 않습니다.", 3)
        progress[kind].remove(previous)
    progress[kind].append(entry)
    try:
        progress[kind].sort(key=lambda item: item["path"])
        text = json_object(progress)
        validate_copy_progress(payload, text)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("invalid_handoff_progress", "복사 대상이 확정한 목록 또는 생성 순서와 맞지 않습니다.", 3) from error
    db.execute("UPDATE handoffs SET copy_progress_json=? WHERE attempt_id=?", (text, current.attempt_id))
    return read_handoff_record(db, current.attempt_id)
