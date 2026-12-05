"""사용자 선택 또는 현재 PATH에서 Codex를 찾는다. 실행/설정 저장은 하지 않는다."""

from dataclasses import dataclass
from enum import StrEnum, unique
import os
from pathlib import Path
import stat

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path
from .npm import read_npm_entry


@unique
class InstallationKind(StrEnum):
    NPM = "npm"
    NATIVE = "native"


@dataclass(frozen=True)
class CodexInstallation:
    """현재 호출의 발견 결과. entry_path는 갱신 후에도 다시 조회할 공개 진입이다."""

    kind: InstallationKind
    entry_path: Path
    command: tuple[str, ...]


def _entry_path(value):
    try:
        windows_path(os.fspath(value), absolute=True)
        return Path(value)
    except (TypeError, ValueError) as error:
        raise Problem("invalid_codex_path",
                      "Codex 실행 파일의 Windows 절대 경로가 필요합니다. 명령 옵션은 경로에 넣지 마세요.", 2) from error


def _exists(path):
    # exists()가 접근 실패까지 False로 바꾸는 Python 버전에서도 부재와 오류를 구분한다.
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError as error:
        raise Problem("codex_access_failed", "실행 파일의 위치를 확인하지 못했습니다. 다른 설치로 대체하지 않습니다.") from error


def _local_file(path):
    try:
        actual = path.resolve(strict=True)
        check_local_path(actual)
        if not stat.S_ISREG(actual.stat().st_mode):
            raise ValueError("not a file")
    except FileNotFoundError as error:
        raise Problem("codex_not_found", "선택한 실행 파일이 없습니다. 설치 또는 저장한 경로를 확인해 주세요.", 3) from error
    except (OSError, ValueError, RuntimeError) as error:
        raise Problem("unsupported_codex_location", "Codex 실행 파일은 접근 가능한 로컬 파일이어야 합니다.", 5) from error


def _find_on_path(name, environment):
    extensions = []
    for value in environment.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";"):
        extension = value.strip().casefold()
        if (extension.startswith(".") and extension[1:].isascii()
                and extension[1:].isalnum() and extension not in extensions):
            extensions.append(extension)
    # Windows의 암묵적 CWD 탐색을 추가하지 않는다. 상대/빈 PATH도 사용하지 않는다.
    for value in environment.get("PATH", "").split(";"):
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        try:
            windows_path(value, absolute=True)
        except ValueError:
            continue
        directory = Path(value)
        for extension in extensions:
            candidate = directory / (name + extension)
            if _exists(candidate):
                return candidate
    return None


def discover_codex(*, explicit_path=None, saved_path=None, environment=None):
    """명시 경로, 저장 경로, PATH 순으로 고른 한 설치의 공개 실행 인자를 만든다.

    선택한 경로의 실패를 다음 후보로 덮지 않는다. 반환은 설치 출처의 인증이나
    실제 실행/권한 성공의 증명이 아니며, 호출 시점의 발견만 나타낸다.
    """
    if os.name != "nt":
        raise Problem("unsupported_platform", "현재 제품 구현의 지원 대상은 Windows입니다.", 5)
    environment = os.environ if environment is None else environment
    if explicit_path is not None:
        entry = _entry_path(explicit_path)
    elif saved_path is not None:
        entry = _entry_path(saved_path)
    else:
        entry = _find_on_path("codex", environment)
        if entry is None:
            raise Problem("codex_not_found", "PATH에서 Codex를 찾지 못했습니다. 공식 설치를 준비하거나 실행 파일 경로를 지정해 주세요.", 3)
    _local_file(entry)
    name = entry.name.casefold()
    if name == "codex.exe":
        return CodexInstallation(InstallationKind.NATIVE, entry, (str(entry),))
    if name != "codex.cmd":
        raise Problem("unsupported_codex_installation",
                      "공식 설치의 codex.exe 또는 npm의 codex.cmd 경로를 지정해 주세요. 사용자 정의 스크립트는 실행하지 않습니다.", 5)

    script = read_npm_entry(entry)
    _local_file(script)
    node = entry.parent / "node.exe"
    if not _exists(node):
        node = _find_on_path("node", environment)
    if node is None:
        raise Problem("node_not_found", "선택한 npm Codex를 실행할 Node.js가 없습니다. Node 설치와 PATH를 확인해 주세요.", 3)
    if node.name.casefold() != "node.exe":
        raise Problem("unsupported_node_installation", "선택된 Node 명령이 실행 파일이 아닙니다. node.exe가 있는 설치를 확인해 주세요.", 5)
    _local_file(node)
    return CodexInstallation(InstallationKind.NPM, entry, (str(node), str(script)))
