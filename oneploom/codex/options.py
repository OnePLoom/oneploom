"""Codex에 넘길 사용자 옵션과 OnepLoom의 대상 경로를 함께 확인한다."""

from dataclasses import dataclass
from pathlib import Path
import tomllib

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path


# 공개 CLI의 실행 옵션이다. 새 옵션을 모르는 상태에서 위치 인자를 추정하지 않는다.
_VALUES = {"--model", "--profile", "--sandbox", "--ask-for-approval", "--local-provider",
           "--config", "--enable", "--disable", "--cd", "--add-dir"}
_FLAGS = {"--oss", "--search", "--no-alt-screen", "--no-daemon", "--strict-config",
          "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox",
          "--dangerously-bypass-hook-trust", "--include-non-interactive"}
_SHORT = {"-m": "--model", "-p": "--profile", "-s": "--sandbox",
          "-a": "--ask-for-approval", "-c": "--config", "-C": "--cd", "-i": "--image"}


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


def parse_options(arguments, *, root, wiki_root, cwd, resume=False):
    """프롬프트/별도 하위 명령을 만들지 않고 지원하는 옵션만 정확히 전달한다."""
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
    index = 0

    while index < len(arguments):
        original = arguments[index]
        name, separator, attached = original.partition("=")
        if original[:2] in _SHORT and len(original) > 2 and not original.startswith("--"):
            name, separator, attached = original[:2], "=", original[2:].removeprefix("=")
        name = _SHORT.get(name, name)
        if name in {"--all", "--last", "--remote", "--remote-auth-token-env", "--cloud", "--env", "--worktree"}:
            raise Problem("unsupported_codex_arguments", "자동 대상 선택, 다른 실행 서버 또는 새 worktree 옵션은 이 프로젝트 연결과 함께 사용할 수 없습니다.", 5)
        if name not in _VALUES | _FLAGS | {"--image"}:
            raise Problem("unsupported_codex_arguments", "현재 연결기가 확인하지 못하는 Codex 옵션입니다. 입력을 보존하고 지원 조건을 확인해 주세요.", 5)
        if name == "--include-non-interactive" and not resume:
            raise Problem("invalid_codex_arguments", "재개 목록 옵션은 resume에서만 사용할 수 있습니다.", 2)
        if name in _FLAGS:
            if separator:
                raise Problem("invalid_codex_arguments", "값을 받지 않는 Codex 옵션에 값이 지정됐습니다.", 2)
            value = True
            consumed = 1
        else:
            consumed = 1 if separator else 2
            if not separator and (index + 1 == len(arguments) or arguments[index + 1].startswith("-")):
                raise Problem("invalid_codex_arguments", "Codex 옵션의 값이 빠졌습니다.", 2)
            value = attached if separator else arguments[index + 1]
            if not value:
                raise Problem("invalid_codex_arguments", "Codex 옵션의 값이 비어 있습니다.", 2)
        if name == "--image":
            images = [value]
            while index + consumed < len(arguments) and not arguments[index + consumed].startswith("-"):
                images.append(arguments[index + consumed])
                consumed += 1
            # 이미지 경로도 작업 디렉토리 변경으로 뜻이 달라지지 않게 보존한다.
            for image in images:
                try:
                    windows_path(image)
                    path = (cwd / image).resolve(strict=True)
                    check_local_path(path)
                    if not path.is_file():
                        raise ValueError("not file")
                except (OSError, ValueError, RuntimeError) as error:
                    raise Problem("invalid_codex_image", "첨부 이미지의 실제 로컬 파일을 확인해 주세요.", 3) from error
                result.extend(("--image", str(path)))
            index += consumed
            continue
        if name in {"--cd", "--add-dir"}:
            path = local_directory(value, cwd)
            if name == "--cd" and path != root:
                raise Problem("project_mismatch", "Codex의 작업 위치와 선택한 OnepLoom 프로젝트가 다릅니다.", 3)
            if name == "--add-dir" and path != root and path not in extras:
                extras.append(path)
        else:
            if name == "--config":
                # 작업 대상을 바꾸는 입력만 검사한다. 권한/모델의 값과 우선순위는 Codex가 해석한다.
                key, marker, _ = value.partition("=")
                try:
                    keys = tomllib.loads(key + "=0") if marker else {}
                except ValueError:
                    keys = {}  # 잘못된 Codex 설정의 진단도 Codex에 맡긴다.
                if set(keys) & {"cwd", "worktree", "remote", "cloud"}:
                    raise Problem("conflicting_codex_arguments", "작업 대상을 바꾸는 config는 프로젝트 연결에서 지원하지 않습니다.", 3)
            elif name == "--profile":
                profile = value
            tokens = list(arguments[index:index + consumed])
            result.extend(tokens)
            if name in {"--config", "--enable", "--disable", "--strict-config"}:
                queries.extend(tokens)
        index += consumed
    if wiki_root != root and not wiki_root.is_relative_to(root) and wiki_root not in extras:
        extras.append(wiki_root)
    result.extend(("--cd", str(root)))
    for path in extras:
        result.extend(("--add-dir", str(path)))
    return RuntimeOptions(tuple(result), tuple(queries), profile)
