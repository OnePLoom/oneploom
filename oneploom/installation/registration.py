"""사용자 명령의 마지막 확인 정보. 작업 진행은 참조한 기존 DB가 소유한다."""

import json
import os
from pathlib import Path
import re

from ..errors import Problem
from ..platforms.windows.files import FileObservation, directory_identity, read_observed_file
from ..platforms.windows.paths import user_program_files, windows_path
from .store import EffectKind


def registration_root() -> Path:
    return user_program_files() / "OnepLoom"


def parse_registration(body: bytes, root: Path) -> dict:
    def pairs(values):
        result = {}
        for name, value in values:
            if name in result:
                raise ValueError("duplicate key")
            result[name] = value
        return result

    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=pairs)
        if (not isinstance(value, dict) or "current" not in value
                or set(value) - {"current", "pending"}):
            raise ValueError("registration fields")
        current = value["current"]
        if current is not None:
            if not isinstance(current, dict) or set(current) != {"environment", "command_sha256", "path"}:
                raise ValueError("current fields")
            environment = windows_path(current["environment"], relative=True)
            if len(environment.parts) != 2 or environment.parts[0] != "envs" or environment.parts[1] in (".", ".."):
                raise ValueError("environment location")
            if not isinstance(current["command_sha256"], str) or not re.fullmatch("[0-9a-f]{64}", current["command_sha256"]):
                raise ValueError("command hash")
            path = current["path"]
            if (not isinstance(path, dict) or set(path) != {"entry", "added"}
                    or type(path["added"]) is not bool):
                raise ValueError("path fields")
            windows_path(path["entry"], absolute=True)
            if os.path.normcase(path["entry"]) != os.path.normcase(str(root / "bin")):
                raise ValueError("path target")
        if "pending" in value:
            pending = value["pending"]
            if not isinstance(pending, dict) or set(pending) != {"state_root", "db_id", "task_id"}:
                raise ValueError("pending fields")
            windows_path(pending["state_root"], absolute=True)
            for name in ("db_id", "task_id"):
                if not isinstance(pending[name], str) or not re.fullmatch("[a-zA-Z0-9_-]+", pending[name]):
                    raise ValueError("pending identity")
        return value
    except (ValueError, TypeError, KeyError, UnicodeError) as error:
        raise Problem("invalid_registration", "명령 등록 정보의 형식이나 연결 위치가 다릅니다. 파일을 보존하고 공식 관리 도구로 확인해 주세요.", 3) from error


def read_registration(root: Path):
    path = root / "registration.json"
    try:
        path.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as error:
        raise Problem("registration_unavailable", "명령 등록 정보에 접근하지 못했습니다. 사용자 프로그램 폴더의 권한을 확인해 주세요.", 3) from error
    observed, body = read_observed_file(path)
    return parse_registration(body, root), observed


def verified_registration(root, registered, receipt, records):
    """동일한 폴더에서 완료한 작업과 등록 파일에 근거해 설치 버전을 확인한다."""
    if (registered is not None and "pending" in registered
            or any(record["detached_at"] is None and effects for _, record, effects in records)):
        raise Problem("registration_pending", "이전 명령 관리 작업을 먼저 재개해 주세요.", 3)
    actual_identity = directory_identity(root)
    completed = [(journal, record, effects) for journal, record, effects in records
                 if record["detached_at"] is not None and any(e["kind"] == EffectKind.DIRECTORY
                    and e["intent"]["path"] == str(root) and e["result"] == {"identity": actual_identity} for e in effects)]
    current = registered["current"] if registered else None
    matching = [(journal, record, effects) for journal, record, effects in completed if any(
        e["kind"] == EffectKind.VERIFICATION and e["result"] == {"matched": True} and e["intent"]["current"] == current
        for e in effects)]
    if not matching:
        raise Problem("registration_owner_unknown", "현재 등록의 완료 기록을 확인할 수 없습니다. 등록 파일과 관리 기록을 보존해 주세요.", 3)
    produced = [FileObservation(**e["result"]["observation"]) for _, _, effects in completed for e in effects
                if e["kind"] in (EffectKind.FILE, EffectKind.DETACH) and e["result"] and e["result"].get("observation")]
    if receipt is not None and not any(item == receipt for item in produced):
        raise Problem("registration_changed", "현재 등록 정보가 완료 기록과 다릅니다. 원본을 보존하고 등록 상태를 확인하세요.", 3)
    return completed, produced, matching[-1][1]["context"]["version"]
