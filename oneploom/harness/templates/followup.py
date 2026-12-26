"""프로젝트의 복구 안내와 Codex 이벤트를 연결한다. 대화 내용으로 작업을 고르지 않는다."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys

from oneploom.errors import Problem
from oneploom.followup import requests
from oneploom.followup.catalog import command_session, invalid, session_key
from oneploom.followup.observation import observe
from oneploom.followup.workspace import Workspace
from oneploom.platforms.windows.files import protected_directory
from oneploom.platforms.windows.ownership import directory_ownership
from oneploom.projects.config import parse_json
from oneploom.projects.exclusion import protected_state_exclusion


TASK_RESUME = 1
EVENTS = {"pre-compact", "post-compact", "session-start"}


def _input():
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        value = stream.read()
        if isinstance(value, bytes):
            value = value.decode("utf-8-sig")
        data = parse_json(value) if value.strip() else {}
        if not isinstance(data, dict):
            raise invalid()
        return data
    except (ValueError, TypeError, RecursionError) as error:
        raise invalid() from error


def _event_session(event, root):
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or event.get("agent_type") or event.get("agent_id"):
        return None
    folder = Path(cwd)
    if ".." in folder.parts or not folder.is_relative_to(root):
        return None
    return session_key(event.get("session_id"))


def _reminder():
    return {"continue": True, "hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": "이전 개발 작업을 이어 가거나 진행을 기록할 때 oneploom-followup을 따르세요."}}


def _result(mode, root, data):
    event = mode in EVENTS
    inactive = {"continue": True} if event else {"status": "inactive"}
    if mode == "post-compact" or event and (data.get("agent_id") or data.get("agent_type")):
        return inactive  # 다음 모델 입력은 SessionStart(compact)에서 한 번만 안내한다.
    session = _event_session(data, root) if event else command_session(os.environ)
    with directory_ownership(root), ExitStack() as guard:
        try:
            guard.enter_context(protected_directory(root / ".oneploom/followup"))
        except Problem as error:
            if error.reason == "file_not_found" and mode not in requests.MODES:
                return inactive
            raise
        store = Workspace(root)
        if mode == "session-start":
            return _reminder() if store.needs_reminder(session, guard) else inactive
        if mode not in requests.MODES and not any(store.exists(n) for n in ("active.md", "tasks", "scope.json")):
            return inactive
        guard.enter_context(protected_state_exclusion(root))
        if mode in requests.MODES:
            return requests.run(store, session, mode, data)
        catalog = store.load(session, selected_only=True)
        if not catalog.current or catalog.pending:
            if event:
                return inactive
            if catalog.pending or catalog.revision:
                return {"status": "pending" if catalog.pending else "unselected"}
            return inactive
        if mode == "pre-compact" and not catalog.selection.accepts(data):
            return inactive
        return observe(store, catalog, mode, None if event else data)


def main(mode, root):
    if mode not in EVENTS | requests.MODES | {"status", "mark"}:
        raise invalid()
    data = {} if mode in {"list", "post-compact"} else _input()
    result = _result(mode, root, data)
    print(json.dumps(result, ensure_ascii=False))
    return 0
