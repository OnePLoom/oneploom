"""선택한 Windows npm 설치의 공개 package.bin을 Node로 실행할 위치를 찾는다."""

import json

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def read_npm_entry(entry):
    """cmd는 prefix 선택에만 쓴다. 본문과 사용자 추가 명령은 읽거나 실행하지 않는다."""
    package = entry.parent / "node_modules" / "@openai" / "codex"
    try:
        actual_package = package.resolve(strict=True)
        check_local_path(actual_package)
        metadata = (package / "package.json").resolve(strict=True)
        if not metadata.is_relative_to(actual_package):
            raise ValueError("package metadata boundary")
        data = json.loads(metadata.read_text(encoding="utf-8"),
                          object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or data.get("name") != "@openai/codex":
            raise ValueError("package name")
        bins = data.get("bin")
        value = bins.get("codex") if isinstance(bins, dict) else bins
        if not isinstance(value, str):
            raise ValueError("codex bin")
        relative = windows_path(value, relative=True)
        # 파일명/확장자를 고정하지 않고 등록 위치와 공개 Node 실행 규약을 확인한다.
        if ".." in relative.parts:
            raise ValueError("codex bin path")
        script = package.joinpath(*relative.parts)
        actual_script = script.resolve(strict=True)
        if not actual_script.is_relative_to(actual_package) or not actual_script.is_file():
            raise ValueError("codex bin boundary")
        with script.open("rb") as stream:
            interpreter = stream.readline().rstrip(b"\r\n")
        if interpreter != b"#!/usr/bin/env node":
            raise ValueError("codex bin interpreter")
        return script
    except (OSError, UnicodeError, ValueError, RuntimeError) as error:
        raise Problem("unsupported_codex_installation",
                      "선택한 npm 설치의 @openai/codex 실행 등록을 확인하지 못했습니다. package.json의 bin과 Node 진입 파일, codex.cmd 위치를 확인해 주세요.", 5) from error
