"""설정 자료형과 JSON 및 운영 선택의 형식을 확인한다."""

from dataclasses import dataclass
import json
from pathlib import Path
import re

from ..errors import Problem
from ..platforms.windows.paths import windows_path


@dataclass
class Module:
    """발견한 위치와 읽은 설정. 설치 소유나 실행 권한의 증명은 아니다."""

    path: Path
    project_id: str
    wiki: dict
    local: dict | None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("non-JSON number")


def parse_json(text):
    """파일과 표준 입력에 같은 JSON 규칙을 적용한다. 오류 원문은 호출자가 가린다."""
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


def read_json(path, reason="invalid_config"):
    try:
        return parse_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        # 설정 본문이나 오류에 포함된 입력값은 진단에 복사하지 않는다.
        detail = "파일 접근 실패" if isinstance(error, OSError) else "UTF-8 JSON 형식 오류"
        raise Problem(reason, f"{path.name}: {detail}. 원본을 보존하고 확인해 주세요.") from error


def _execution_settings(local):
    """저장된 실행 선택의 형식만 검사한다. 옵션의 적용 가능성은 호스트가 확인한다."""
    codex = None
    if "codex_path" in local:
        try:
            windows_path(local["codex_path"], absolute=True)
            local["codex_path"].encode("utf-8")
        except ValueError as error:
            raise Problem("invalid_config", "codex_path에는 선택한 실행 파일의 Windows 절대 경로가 필요합니다.") from error
        codex = Path(local["codex_path"])

    launch = local.get("launch")
    if "launch" in local:
        if not isinstance(launch, dict) or set(launch) != {"args", "context"}:
            raise Problem("invalid_config", "launch에는 args와 context가 모두 필요합니다. 기본값을 상속하려면 launch를 생략해 주세요.")
        args = launch["args"]
        if (not isinstance(args, list) or not args
                or any(not isinstance(arg, str) or not arg.strip() or any(ord(c) < 32 for c in arg) for arg in args)):
            raise Problem("invalid_config", "launch.args에는 비어 있지 않은 실행 옵션 문자열 배열이 필요합니다.")
        try:
            for arg in args:
                arg.encode("utf-8")
        except UnicodeError as error:
            raise Problem("invalid_config", "실행 옵션에 UTF-8로 표현할 수 없는 문자가 있습니다.") from error
        if not isinstance(launch["context"], str) or re.fullmatch(r"[0-9a-f]{64}", launch["context"]) is None:
            raise Problem("invalid_config", "launch.context의 비교 값 형식을 확인해 주세요.")
    return codex, launch


def parse_settings(values):
    """운영 연결의 허용 필드와 형식을 검사한다. 저장 위치나 실제 접근 가능 여부와 무관하다."""
    if not isinstance(values, dict) or set(values) - {"wiki_path", "codex_path", "launch"}:
        raise Problem("invalid_config", "운영 연결의 객체 형식 또는 필드를 확인해 주세요. 알 수 없는 값을 버리지 않습니다.")
    wiki = None
    if "wiki_path" in values:
        try:
            windows_path(values["wiki_path"], absolute=True)
            values["wiki_path"].encode("utf-8")
        except ValueError as error:
            raise Problem("invalid_config", "wiki_path에는 WIKI의 Windows 절대 경로가 필요합니다.") from error
        wiki = Path(values["wiki_path"])
    codex, launch = _execution_settings(values)
    return wiki, codex, launch
