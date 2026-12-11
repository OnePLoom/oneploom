"""등록이 끝난 내부 사본과 이전 환경을 소유 기록으로 정리한다. 복원본은 보존한다."""

from pathlib import Path
import sqlite3
import sys

from ..errors import Problem
from ..platforms.windows.files import FileObservation, directory_identity, prepared_file_removal, protected_directory
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import local_app_data
from .cleanup import remove_environment
from .environment import inspect_environment
from .files import observation
from .planning import find_records
from .registration import read_registration
from .store import CleanupPart, CleanupState, EffectKind


def _reason(error):
    if isinstance(error, Problem):
        return error.reason
    return "cleanup_record_failed" if isinstance(error, sqlite3.Error) else "cleanup_access_failed"


def _owned_before(effect, produced):
    """이전 파일이 실제 생성 결과와 같을 때만 내부 사본이다. 수정된 사용자 본문은 제외한다."""
    value = (effect["progress"] or {}).get("retained")
    if value is None:
        return None
    retained = FileObservation(**value)
    return retained if any(original.matches_after_rename(retained) for original in produced) else None


def _remove_before(root, effect, expected):
    target = root / effect["intent"]["target"]
    if target not in (root / "registration.json", root / "bin/oneploom.exe"):
        raise Problem("invalid_registration_target", "내부 사본의 원래 위치가 등록 범위를 벗어납니다.", 3)
    path = target.with_name(f".oneploom-{effect['id']}.before")
    with protected_directory(path.parent):
        if observation(path) is not None:
            with prepared_file_removal(path, expected=expected) as remove:
                remove()
    return path.relative_to(root).as_posix()


def _current(root, records):
    """현재 등록의 실제 사용과 과거 기록의 같은 루트 소유를 대조한다."""
    registered, receipt = read_registration(root)
    if (registered is not None and "pending" in registered
            or any(record["detached_at"] is None and effects for _, record, effects in records)):
        raise Problem("registration_pending", "이전 등록 작업이 끝나지 않아 내부 자료를 보존합니다.", 3)
    actual_identity = directory_identity(root)
    completed = [(journal, record, effects) for journal, record, effects in records
                 if record["detached_at"] is not None and any(e["kind"] == EffectKind.DIRECTORY
                    and e["intent"]["path"] == str(root) and e["result"] == {"identity": actual_identity} for e in effects)]
    current = registered["current"] if registered else None
    matching = [(journal, record, effects) for journal, record, effects in completed if any(
        e["kind"] == EffectKind.VERIFICATION and e["result"] == {"matched": True} and e["intent"]["current"] == current
        for e in effects)]
    if not matching:
        raise Problem("registration_owner_unknown", "현재 등록의 완료 기록을 대조하지 못해 내부 자료를 보존합니다.", 3)
    active = current["environment"] if current else None
    if active is not None:
        installed = inspect_environment(root / active, version=matching[-1][1]["context"]["version"])
        command = observation(root / "bin/oneploom.exe")
        if command is None or command.sha256 != current["command_sha256"] or command.sha256 != installed.sha256:
            raise Problem("command_verification_failed", "현재 명령의 사용을 확인하지 못해 이전 자료를 보존합니다.", 3)
    elif observation(root / "bin/oneploom.exe") is not None:
        raise Problem("registration_owner_unknown", "등록되지 않은 명령 파일이 있어 이전 자료를 보존합니다.", 3)
    produced = [FileObservation(**e["result"]["observation"]) for _, _, effects in completed for e in effects
                if e["kind"] in (EffectKind.FILE, EffectKind.DETACH) and e["result"] and e["result"].get("observation")]
    if receipt is not None and not any(item == receipt for item in produced):
        raise Problem("registration_changed", "현재 등록 정보가 기록한 결과와 달라 이전 자료를 보존합니다.", 3)
    return completed, active, produced


def _remove(root, effect, part, target, expected):
    try:
        if part == CleanupPart.BEFORE:
            _remove_before(root, effect, expected)
            return {"removed": True}
        if Path(sys.executable).resolve().is_relative_to(root / target):
            return {"removed": False, "reason": "environment_in_use"}
        return remove_environment(root / target, effect["result"]["inventory"])
    except (Problem, OSError) as error:
        return {"removed": False, "reason": _reason(error)}


def _sweep(root, journals, progress):
    records = [(journal, journal.record(), journal.effects()) for journal in journals]
    completed, active, produced = _current(root, records)
    retained, removed = [], 0
    started = False
    for journal, _, effects in completed:
        for effect in effects:
            expected = None
            if effect["kind"] in (EffectKind.FILE, EffectKind.DETACH):
                expected = _owned_before(effect, produced)
                if expected is None:
                    continue
                part = CleanupPart.BEFORE
                target = str(Path(effect["intent"]["target"]).with_name(f".oneploom-{effect['id']}.before"))
            elif effect["kind"] == EffectKind.ENVIRONMENT and effect["intent"]["relative"] != active:
                part, target = CleanupPart.ENVIRONMENT, effect["intent"]["relative"]
                relative = Path(target)
                if relative.is_absolute() or len(relative.parts) != 2 or relative.parts[0] != "envs" or ".." in relative.parts:
                    raise Problem("invalid_environment_inventory", "환경 정리 대상이 등록 범위를 벗어납니다.", 3)
                if not effect["result"] or not effect["result"].get("inventory"):
                    retained.append({"path": target, "reason": "environment_inventory_missing"})
                    continue
            else:
                continue
            previous = journal.cleanup_result(effect["id"], part)
            if previous and previous[0] == CleanupState.REMOVED:
                continue  # 같은 이름에 이후 만들어진 사용자 파일을 다시 지우지 않는다.
            if progress is not None:
                progress("용도가 끝난 내부 자료 정리")
                started = True
            result = _remove(root, effect, part, target, expected)
            state = CleanupState.REMOVED if result["removed"] else CleanupState.RETAINED
            journal.record_cleanup(effect["id"], part, state, result.get("reason"))
            if result["removed"]:
                removed += 1
            else:
                retained.append({"path": target, "reason": result["reason"]})
    if started and not retained:
        progress("용도가 끝난 내부 자료 정리", finished=True)
    return {"status": "pending" if retained else "complete", "removed": removed, "retained": retained}


def cleanup_registration(root, *, progress=None):
    """완료 적용을 반복하지 않는 후처리. 실패해도 설치 결과와 필요한 자료를 보존한다."""
    try:
        with directory_ownership(local_app_data()):
            try:
                root.lstat()
            except FileNotFoundError:
                return {"status": "complete", "removed": 0, "retained": []}
            with protected_directory(root):
                return _sweep(root, find_records(root), progress)
    except (Problem, OSError, sqlite3.Error) as error:
        return {"status": "pending", "removed": 0, "retained": [{"reason": _reason(error)}]}
