"""설정 자료형과 JSON 및 운영 선택의 형식을 확인한다."""

from dataclasses import dataclass
import json
from pathlib import Path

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


def parse_settings(values):
    """프로젝트 연결의 경로만 읽는다. 권한과 실행 설정은 현재 Codex가 소유한다."""
    if not isinstance(values, dict) or set(values) - {"wiki_path", "codex_path"}:
        raise Problem("invalid_config", "운영 연결의 객체 형식 또는 필드를 확인해 주세요. 알 수 없는 값을 버리지 않습니다.")
    paths = []
    for field in ("wiki_path", "codex_path"):
        if field not in values:
            paths.append(None)
            continue
        try:
            windows_path(values[field], absolute=True)
            values[field].encode("utf-8")
        except ValueError as error:
            raise Problem("invalid_config", f"{field}에는 유효한 Windows 절대 경로가 필요합니다.") from error
        paths.append(Path(values[field]))
    return tuple(paths)
