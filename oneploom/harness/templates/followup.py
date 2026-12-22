"""현재 작업의 짧은 active와 파일 관측을 대조한다. 프로젝트에서 편집할 수 있다."""

from dataclasses import asdict
from contextlib import ExitStack
import json
import os
from pathlib import Path
import time

from oneploom.errors import Problem
from oneploom.platforms.windows.files import (candidate_file, directory_identity, observe_file,
                                              protected_directory, protected_file, protected_root, read_observed_file)
from oneploom.platforms.windows.ownership import directory_ownership
from oneploom.platforms.windows.paths import windows_path
from oneploom.projects.config import parse_json
from oneploom.projects.exclusion import protected_state_exclusion
from oneploom.projects.loading import load_connection


FOLLOWUP = Path(".oneploom/followup")
MARKER_LIFETIME_SECONDS = 15 * 60
EVENTS = {"pre-compact": "PreCompact", "post-compact": "PostCompact", "session-start": "SessionStart"}


def _read(path, *, with_body=False):
    try:
        if with_body:
            return read_observed_file(path)
        return observe_file(path), None
    except Problem as error:
        if error.reason == "file_not_found":
            return None, None
        raise


def _json(body):
    try:
        value = parse_json(body.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("object required")
        return value
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        raise Problem("followup_invalid", "복구 JSON 형식이 올바르지 않습니다. active와 scope를 확인해 주세요.", 3) from error


def _observe(root):
    with ExitStack() as roots:
        roots.enter_context(protected_root(root))
        folder = root / FOLLOWUP
        active, _ = _read(folder / "active.md")
        if active is None:
            return None
        scope, body = _read(folder / "scope.json", with_body=True)
        files = {"active.md": asdict(active), "scope.json": asdict(scope) if scope else None}
        sources = {"code": root}
        if scope:
            data = _json(body)
            if set(data) - {"code", "wiki"} or any(not isinstance(v, list) for v in data.values()):
                raise Problem("followup_scope_invalid", "scope.json에는 code/wiki별 상대 파일 경로 배열을 사용해 주세요.", 3)
            if data.get("wiki"):
                sources["wiki"] = load_connection(root).wiki_root
                roots.enter_context(protected_root(sources["wiki"]))
            for source, paths in data.items():
                for relative in paths:
                    try:
                        parsed = windows_path(relative, relative=True)
                        if any(p.casefold() in (".git", ".oneploom") for p in parsed.parts):
                            raise ValueError("internal path")
                    except (TypeError, ValueError) as error:
                        raise Problem("followup_scope_invalid", "scope는 원본 내부의 일반 파일만 지정해야 합니다.", 3) from error
                    actual, _ = _read(sources[source] / Path(*parsed.parts))
                    files[source + ":" + parsed.as_posix()] = asdict(actual) if actual else None
        # 본문을 수집하지 않는다. 조회 중 active/scope 변경도 오래된 표시로 확정하지 않는다.
        if _read(folder / "active.md")[0] != active or _read(folder / "scope.json")[0] != scope:
            raise Problem("followup_changed", "확인 도중 active 또는 scope가 변경됐습니다. 현재 상태로 다시 확인해 주세요.", 3)
        return {"project_identity": directory_identity(root),
                "roots": {key: directory_identity(path) for key, path in sources.items()}, "files": files}


def _write(path, value):
    body = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    before, _ = _read(path)
    opening = candidate_file(path) if before is None else protected_file(path, write=True)
    with opening as stream:
        stream.seek(0)
        remaining = memoryview(body)
        while remaining:
            count = stream.write(remaining)
            if not count:
                raise OSError("incomplete write")
            remaining = remaining[count:]
        stream.truncate(len(body))
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        if stream.read() != body:
            raise Problem("followup_write_failed", "복구 확인 기록을 다시 읽지 못했습니다. 완료로 표시하지 않습니다.", 3)


def _marker(folder, current):
    _, body = _read(folder / "marker.json", with_body=True)
    if body is None:
        return False
    try:
        saved = _json(body)
    except Problem:
        return False
    recorded = saved.get("recorded_at")
    return (type(recorded) in (int, float) and 0 <= time.time() - recorded <= MARKER_LIFETIME_SECONDS
            and saved.get("observation") == current)


def _reminder(mode, root):
    # 안내는 검증 결과를 사용하지 않는다. 작업 파일이나 WIKI를 열지 않는다.
    folder = root / FOLLOWUP
    with ExitStack() as stack:
        try:
            stack.enter_context(protected_file(folder / "active.md", read_shared=True))
        except Problem as error:
            if error.reason == "file_not_found":
                return {"continue": True}
            raise
        stack.enter_context(protected_state_exclusion(root))
        stack.enter_context(protected_directory(folder))
        message = ("이전 작업을 이어갈 때 .oneploom/followup/active.md의 목표와 승인 범위, 남은 검사를 현재 요청과 "
                   "대조하세요. precompact.json은 시각과 실제 변경을 확인한 뒤에만 참고하세요. "
                   "이미 확인한 상태는 재사용하세요. 실패한 검사나 남은 일이 바뀌면 멈추기 전에 허용된 진행 기록을 갱신하세요.")
        result = {"continue": True, "systemMessage": message}
        if mode == "session-start":
            result["hookSpecificOutput"] = {"hookEventName": EVENTS[mode], "additionalContext": message}
        return result


def main(mode, root):
    """등록된 이벤트 또는 명시한 mark/status만 처리한다. active 본문은 수정하지 않는다."""
    if mode not in EVENTS and mode not in ("status", "mark"):
        raise Problem("followup_invalid", "지원하지 않는 작업입니다. oneploom followup --help를 확인해 주세요.", 2)
    with directory_ownership(root):
        if mode in ("post-compact", "session-start"):
            print(json.dumps(_reminder(mode, root), ensure_ascii=False))
            return 0
        current = _observe(root)
        if current is None:
            print(json.dumps({"continue": True} if mode in EVENTS else {"status": "inactive"}))
            return 0
        folder = root / FOLLOWUP
        # 생성 시 보안 목록을 운영 중 고정하지 않는다. Codex가 부여한 현재 접근권을
        # 그대로 사용하되 실제 폴더/부모 교체와 Git 노출은 계속 차단한다.
        with protected_state_exclusion(root), protected_directory(folder):
            if mode == "status":
                print(json.dumps({"status": "current" if _marker(folder, current) else "stale"}))
                return 0
            if mode == "mark":
                if _observe(root) != current:
                    raise Problem("followup_changed", "관측 중 파일이 변경됐습니다. active를 대조한 뒤 mark를 다시 실행해 주세요.", 3)
                _write(folder / "marker.json", {"recorded_at": time.time(), "observation": current})
                print(json.dumps({"status": "marked"}))
                return 0
            if _marker(folder, current):
                print(json.dumps({"continue": True}))
                return 0
            _write(folder / "precompact.json", {"recorded_at": time.time(), "observation": current})
            message = "압축 전 파일 관측을 .oneploom/followup/precompact.json에 남겼습니다. 압축 후 active와 실제 변경을 대조하세요."
            print(json.dumps({"continue": True, "systemMessage": message}, ensure_ascii=False))
            return 0
