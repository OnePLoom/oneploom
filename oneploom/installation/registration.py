"""사용자 명령의 마지막 확인 정보. 작업 진행은 참조한 기존 DB가 소유한다."""

import json
import os
from pathlib import Path
import re

from ..errors import Problem
from ..platforms.windows.files import read_observed_file
from ..platforms.windows.paths import user_program_files, windows_path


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
