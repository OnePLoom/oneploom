"""Windows npm의 공개 진입을 Node와 package.bin으로 해석한다.

npm cmd-shim 형식의 대조 부분은 ISC 고지를 따른다.
저장소 루트 THIRD_PARTY_NOTICES.md를 함께 보존한다.
"""

import json
import re

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _matches_shim(body, target):
    """관측한 npm 표준 두 형식만 수용한다. batch를 해석하거나 실행하지 않는다."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    prefix = ["@ECHO off", "GOTO start", ":find_dp0", "SET dp0=%~dp0",
              "EXIT /b", ":start", "SETLOCAL", "CALL :find_dp0",
              'IF EXIST "%dp0%\\node.exe" (', 'SET "_prog=%dp0%\\node.exe"',
              ") ELSE (", 'SET "_prog=node"']
    if lines[:len(prefix)] != prefix:
        return False
    tail = lines[len(prefix):]
    path_extension = "SET PATHEXT=%PATHEXT:;.JS;=;%"
    if tail[:2] == [path_extension, ")"]:
        tail = tail[2:]
        extra = ""
    elif tail[:1] == [")"]:
        tail = tail[1:]
        extra = "set PATHEXT=%PATHEXT:;.JS;=;% & "
    else:
        return False
    invocation = ('endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & '
                  + extra + '"%_prog%"')
    return len(tail) == 1 and re.fullmatch(
        re.escape(invocation) + r"\s+" + re.escape('"%dp0%\\' + target + '" %*'), tail[0]
    ) is not None


def read_npm_entry(entry):
    """선택한 cmd 옆의 공식 패키지와 등록 JS를 확인한다. Node 선택은 호출자가 맡는다."""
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
        value = bins.get("codex") if isinstance(bins, dict) else None
        if not isinstance(value, str):
            raise ValueError("codex bin")
        relative = windows_path(value, relative=True)
        # package.bin은 해당 패키지 안의 JS여야 한다. 외부/다른 런타임으로 우회하지 않는다.
        if ".." in relative.parts or relative.suffix.casefold() not in (".js", ".mjs"):
            raise ValueError("codex bin path")
        script = package.joinpath(*relative.parts)
        actual_script = script.resolve(strict=True)
        if not actual_script.is_relative_to(actual_package) or not actual_script.is_file():
            raise ValueError("codex bin boundary")
        with script.open("rb") as stream:
            interpreter = stream.readline().rstrip(b"\r\n")
        if interpreter != b"#!/usr/bin/env node":
            raise ValueError("codex bin interpreter")
        target = str(script.relative_to(entry.parent))
        if not _matches_shim(entry.read_text(encoding="utf-8"), target):
            raise ValueError("unrecognized shim")
        return script
    except (OSError, UnicodeError, ValueError, RuntimeError) as error:
        raise Problem("unsupported_codex_installation",
                      "선택한 npm Codex의 표준 진입 형식을 확인하지 못했습니다. 설치 상태와 codex.cmd 경로를 확인해 주세요.", 5) from error
