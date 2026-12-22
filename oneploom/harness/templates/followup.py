"""현재 작업의 짧은 active와 파일 관측을 대조한다. 프로젝트에서 편집할 수 있다."""

from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import time
from uuid import uuid4

from oneploom.errors import Problem
from oneploom.platforms.windows.files import (candidate_file, directory_identity, observe_file, observe_stream,
                                              prepared_file_removal, protected_directory, protected_file,
                                              protected_root, read_observed_file, write_verified)
from oneploom.platforms.windows.metadata import check_transfer_metadata
from oneploom.platforms.windows.ownership import directory_ownership
from oneploom.platforms.windows.paths import windows_path
from oneploom.platforms.windows.security import file_access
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


def _scope(body):
    data = _json(body)
    if set(data) - {"code", "wiki"} or any(not isinstance(paths, list) for paths in data.values()):
        raise Problem("followup_scope_invalid", "scope.json에는 code/wiki별 상대 파일 경로 배열을 사용해 주세요.", 3)
    try:
        paths = {source: [windows_path(p, relative=True) for p in names] for source, names in data.items()}
        if any(part.casefold() in ("..", ".git", ".oneploom")
               for group in paths.values() for path in group for part in path.parts):
            raise ValueError("internal path")
        return paths
    except (TypeError, ValueError) as error:
        raise Problem("followup_scope_invalid", "scope는 원본 내부의 일반 파일만 지정해야 합니다.", 3) from error


def _observe(root):
    # Git 제외와 작업 폴더를 보호한 뒤에만 호출한다. 경로 형식을 모두 확인한 뒤 파일을 연다.
    folder = root / FOLLOWUP
    active = observe_file(folder / "active.md")
    scope, body = _read(folder / "scope.json", with_body=True)
    files = {"active.md": asdict(active), "scope.json": asdict(scope) if scope else None}
    sources = {"code": root}
    data = _scope(body) if scope else {}
    with ExitStack() as roots:
        roots.enter_context(protected_root(root))
        if data.get("wiki"):
            sources["wiki"] = load_connection(root).wiki_root
            roots.enter_context(protected_root(sources["wiki"]))
        for source, paths in data.items():
            for relative in paths:
                actual, _ = _read(sources[source] / relative)
                files[source + ":" + relative.as_posix()] = asdict(actual) if actual else None
        if _read(folder / "active.md")[0] != active or _read(folder / "scope.json")[0] != scope:
            raise Problem("followup_changed", "확인 도중 active 또는 scope가 변경됐습니다. 현재 상태로 다시 확인해 주세요.", 3)
        return {"project_identity": directory_identity(root),
                "roots": {key: directory_identity(path) for key, path in sources.items()}, "files": files}


def _record(path):
    try:
        with protected_file(path) as stream:
            return observe_stream(stream, path)[0], file_access(stream)
    except Problem as error:
        if error.reason == "file_not_found":
            return None
        raise


def _write(path, observation):
    # 같은 폴더에 새 기록을 완성한 뒤 교체해야 쓰기가 끊겨도 이전 기록이 남는다.
    value = {"recorded_at": time.time(), "observation": observation}
    body = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    before = _record(path)
    candidate = path.with_name(uuid4().hex + ".tmp")
    pending = None
    try:
        with candidate_file(candidate) as stream:
            access = file_access(stream)
            expected = None
            try:
                if before and before[1] != access:
                    raise Problem("followup_write_failed", "기존 기록과 접근 권한이 달라 교체하지 않았습니다.", 3)
                expected = write_verified(stream, candidate, body)
            finally:
                # 일부만 쓴 경우에도 핸들을 닫기 전에 이번 실행이 남긴 내용을 확인한다.
                pending = (expected or observe_stream(stream, candidate)[0], access)
        if before:
            check_transfer_metadata(path)
        if _record(candidate) != pending or _record(path) != before:
            raise Problem("followup_changed", "저장 중 기록이 바뀌어 교체하지 않았습니다. 현재 상태를 확인해 주세요.", 3)
        if before:
            os.replace(candidate, path)
        else:
            os.rename(candidate, path)  # Windows에서 그사이 생긴 파일은 교체하지 않는다.
        pending = None
        actual = _record(path)
        if not actual or actual[1] != access or not expected.matches_after_rename(actual[0]):
            raise Problem("followup_write_failed", "교체한 기록을 확인하지 못했습니다. 현재 상태를 다시 대조해 주세요.", 3)
    except OSError as error:
        raise Problem("followup_write_failed", "복구 기록의 저장을 확인하지 못했습니다. 현재 파일과 기록을 대조해 주세요.") from error
    finally:
        if pending and _record(candidate) == pending:
            with prepared_file_removal(candidate, expected=pending[0]) as remove:
                remove()


def _marker(folder, current):
    _, body = _read(folder / "marker.json", with_body=True)
    if body is None:
        return False
    try:
        saved = _json(body)
    except Problem:
        return False
    recorded = saved.get("recorded_at")
    now = time.time()
    return (type(recorded) in (int, float) and now - MARKER_LIFETIME_SECONDS <= recorded <= now
            and saved.get("observation") == current)


def _reminder(mode):
    message = ("WIKI 복원은 일반 재개 절차를 건너뛰고 oneploom-reconstruct 지침부터 따르세요. "
               "현재 요청에서 허용한 기록만 사용하세요. 이전 개발 작업을 이어갈 때는 "
               ".oneploom/followup/active.md에서 목표와 승인 범위, 남은 검사를 대조하세요. "
               "precompact.json은 시각과 실제 변경을 확인한 뒤 참고하세요. 실패나 남은 일이 바뀌면 기록을 갱신하세요.")
    result = {"continue": True, "systemMessage": message}
    if mode == "session-start":
        result["hookSpecificOutput"] = {"hookEventName": EVENTS[mode], "additionalContext": message}
    return result


def _result(mode, root):
    folder = root / FOLLOWUP
    active = folder / "active.md"
    with directory_ownership(root), ExitStack() as guard:
        # 기록이 없으면 Git과 작업 파일을 조회하지 않는다. 제외를 확인하기 전에는 존재 여부만 본다.
        inactive = {"continue": True} if mode in EVENTS else {"status": "inactive"}
        try:
            guard.enter_context(protected_directory(folder))
            active.lstat()
        except FileNotFoundError:
            return inactive
        except Problem as error:
            if error.reason == "file_not_found":
                return inactive
            raise
        guard.enter_context(protected_state_exclusion(root))
        if mode in ("post-compact", "session-start"):
            with protected_file(active, read_shared=True):
                return _reminder(mode)
        current = _observe(root)
        if mode == "status":
            return {"status": "current" if _marker(folder, current) else "stale"}
        if mode == "mark":
            if _observe(root) != current:
                raise Problem("followup_changed", "관측 중 파일이 변경됐습니다. active를 대조한 뒤 mark를 다시 실행해 주세요.", 3)
            _write(folder / "marker.json", current)
            return {"status": "marked"}
        if _marker(folder, current):
            return {"continue": True}
        _write(folder / "precompact.json", current)
        message = "압축 전 파일 관측을 .oneploom/followup/precompact.json에 남겼습니다."
        return {"continue": True, "systemMessage": message}


def main(mode, root):
    """등록된 이벤트 또는 명시한 mark/status만 처리한다. active 본문은 수정하지 않는다."""
    if mode not in EVENTS and mode not in ("status", "mark"):
        raise Problem("followup_invalid", "지원하지 않는 작업입니다. oneploom followup --help를 확인해 주세요.", 2)
    result = _result(mode, root)
    print(json.dumps(result, ensure_ascii=False))
    return 0
