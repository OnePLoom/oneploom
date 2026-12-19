"""Codex에 넘길 사용자 옵션과 OnepLoom의 대상 경로를 함께 확인한다."""

from dataclasses import dataclass
from pathlib import Path
import tomllib

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path


# OnepLoom이 연결하는 실행 대상을 바꾸는 옵션만 제한한다.
# 일반 Codex 옵션의 존재/자료형/값/충돌은 현재 Codex가 판단한다.
_TARGET_OPTIONS = {"--all", "--last", "--remote", "--remote-auth-token-env",
                   "--cloud", "--env", "--worktree"}


@dataclass(frozen=True)
class RuntimeOptions:
    arguments: tuple[str, ...]
    query_arguments: tuple[str, ...]
    profile: str | None


def local_directory(value, base):
    """호출자가 입력한 상대 경로는 호출 위치에서 한 번만 해석한다."""
    try:
        windows_path(value)
        path = Path(value)
        path = (base / path).resolve(strict=True) if not path.is_absolute() else path.resolve(strict=True)
        check_local_path(path)
        if not path.is_dir():
            raise ValueError("not directory")
        return path
    except (OSError, ValueError, RuntimeError) as error:
        raise Problem("invalid_runtime_path", "Codex에 전달할 경로는 접근 가능한 Windows 로컬 폴더여야 합니다.", 3) from error


def _image_argument(value, cwd):
    """Codex의 쉼표 구분을 유지하며 이미지 경로를 호출 위치에서 해석한다."""
    paths = []
    for image in value.split(","):
        try:
            windows_path(image)
            path = (cwd / image).resolve(strict=True)
            check_local_path(path)
            if not path.is_file():
                raise ValueError("not file")
        except (OSError, ValueError, RuntimeError) as error:
            raise Problem("invalid_codex_image", "첨부 이미지의 실제 로컬 파일을 확인해 주세요.", 3) from error
        paths.append(str(path))
    return "--image=" + ",".join(paths)


def parse_options(arguments, *, root, wiki_root, cwd, state_directories=(), resume=False):
    """긴 옵션만 받아 위치 인자와 구분한다. 값은 --name=value로 함께 전달한다."""
    if not isinstance(arguments, (list, tuple)) or any(
            not isinstance(value, str) or not value or any(ord(c) < 32 for c in value)
            for value in arguments):
        raise Problem("invalid_codex_arguments", "Codex 옵션에는 유효한 문자열 배열이 필요합니다.", 2)
    try:
        for value in arguments:
            value.encode("utf-8")
    except UnicodeError as error:
        raise Problem("invalid_codex_arguments", "Codex 옵션에 UTF-8로 표현할 수 없는 문자가 있습니다.", 2) from error
    result, queries, extras = [], [], []
    profile = None
    for original in arguments:
        name, separator, value = original.partition("=")
        if not name.startswith("--") or len(name) <= 2:
            raise Problem("invalid_codex_arguments",
                          "Codex 전달 인자는 긴 옵션을 사용해 주세요. 값은 --model=NAME처럼 붙이고, 별도 명령이나 초기 요청문은 전달하지 마세요.", 2)
        if name in _TARGET_OPTIONS:
            raise Problem("unsupported_codex_arguments", "자동 대상 선택, 다른 실행 서버 또는 새 worktree 옵션은 이 프로젝트 연결과 함께 사용할 수 없습니다.", 5)
        if name in {"--cd", "--add-dir", "--image"}:
            if not separator or not value:
                raise Problem("invalid_codex_arguments", "경로 옵션은 --cd=PATH, --add-dir=PATH 또는 --image=FILE 형식으로 입력해 주세요.", 2)
            if name == "--image":
                result.append(_image_argument(value, cwd))
                continue
            path = local_directory(value, cwd)
            if name == "--cd" and path != root:
                raise Problem("project_mismatch", "Codex의 작업 위치와 선택한 OnepLoom 프로젝트가 다릅니다.", 3)
            if name == "--add-dir" and path != root and path not in extras:
                extras.append(path)
            continue
        if name == "--config" and separator:
            # 프로젝트를 바꾸는 키만 확인한다. 나머지 TOML 진단도 Codex에 맡긴다.
            key, marker, _ = value.partition("=")
            try:
                keys = tomllib.loads(key + "=0") if marker else {}
            except ValueError:
                keys = {}
            if set(keys) & {"cwd", "worktree", "remote", "cloud"}:
                raise Problem("conflicting_codex_arguments", "작업 대상을 바꾸는 config는 프로젝트 연결에서 지원하지 않습니다.", 3)
        elif name == "--profile" and separator:
            profile = value
        result.append(original)
        if name in {"--config", "--enable", "--disable", "--strict-config"}:
            queries.append(original)
    # 재개 시 작업 범위는 Codex가 복원한다. 같은 경로를 다시 추가해도 재개를 거부할 수 있다.
    if not resume:
        if not wiki_root.is_relative_to(root) and wiki_root not in extras:
            extras.append(wiki_root)
        for path in state_directories:
            if path not in extras:
                extras.append(path)
    result.extend(("--cd", str(root)))
    for path in extras:
        result.extend(("--add-dir", str(path)))
    return RuntimeOptions(tuple(result), tuple(queries), profile)
