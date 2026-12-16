"""별도 분석과 일반 대화에서 실행 조건이 달라지는 프로젝트 훅을 대조한다."""

from collections import Counter
import os
from pathlib import Path
import re

from ..errors import Problem
from ..harness import hooks
from ..platforms.windows.files import observe_stream, protected_file
from ..platforms.windows.paths import windows_path
from ..wiki.screening import MAX_INPUT_BYTES, suspect_text
from ..wiki.sources import private_source_reason


_EVENTS = {event.casefold(): event for event in hooks.HOOKS}
_ANALYSIS = {"SessionStart": {"startup", "compact"}, "PreCompact": {"auto"}, "PostCompact": {"auto"}}
_SCRIPT = re.compile(
    r'(?:(?P<python>python3?(?:\.exe)?|py(?:\.exe)?(?: -3)?)|(?P<node>node(?:\.exe)?)|'
    r'(?:pwsh|powershell)(?:\.exe)? -File) +'
    r'(?:"(?P<quoted>[\w./\\ -]+)"|(?P<plain>[\w./\\-]+))', re.IGNORECASE)


def _unverified():
    return Problem("analysis_policy_unverified", "별도 분석에서 프로젝트 훅의 역할을 확인하지 못해 전송을 멈췄습니다. "
                   "Codex /hooks에서 출처, 신뢰 상태와 실행 조건을 확인하세요. 필수 검사라면 담당자와 "
                   "분석 환경의 적용 방법을 확인하세요. --inspect로 전송 없이 자료를 점검할 수 있습니다.", 3)


def _startup_script(root, item):
    """명령을 실행하지 않고 직접 지정한 파일의 내용을 동의 범위에 묶는다."""
    if (item.get("trustStatus") != "trusted" or item.get("async") is not False
            or not item.get("key") or not item.get("currentHash") or item.get("pluginId")):
        raise _unverified()
    match = _SCRIPT.fullmatch(item["command"])
    if not match:
        raise _unverified()
    name = match["quoted"] or match["plain"]
    relative = windows_path(name, relative=True)
    if match["node"]:
        extensions = {".js", ".cjs", ".mjs"}
    elif match["python"]:
        extensions = {".py"}
    else:
        extensions = {".ps1"}
    if (name.startswith("-") or ".." in relative.parts or relative.suffix.casefold() not in extensions
            or private_source_reason(relative) or suspect_text(name)):
        raise _unverified()
    path = root / relative
    with protected_file(path, read_shared=True) as stream:
        if os.fstat(stream.fileno()).st_size > MAX_INPUT_BYTES:
            raise _unverified()
        observation, _ = observe_stream(stream, path)
    return relative.as_posix(), observation.sha256


def inspect_project(root, project, entries):
    """등록의 출처와 조건을 확인한다. 시작 스크립트가 단순 알림인지는 사용자가 판단한다."""
    inline = Counter()
    toml = root / ".codex/config.toml"
    registered = {}
    scripts = []
    for item in entries:
        # Codex는 사용자가 끈 훅도 TOML 설정과 목록에 남긴다. 등록 대조와 실행 판단을 구분한다.
        if (item.get("source") == "project" and item.get("handlerType") == "command"
                and Path(item["sourcePath"]) == toml):
            inline[item["eventName"].casefold(), item.get("matcher"), item["command"]] += 1
        if item["enabled"] is False:
            continue
        event = _EVENTS.get(item["eventName"].casefold())
        source = Path(item["sourcePath"])
        if (item["enabled"] is not True or item["isManaged"] is not False or not event
                or item["handlerType"] != "command" or item["source"] != "project"
                or source not in (root / ".codex/hooks.json", toml)):
            raise _unverified()
        matcher, command = item.get("matcher"), item["command"]
        if not isinstance(command, str) or not command.strip():
            raise _unverified()
        if command == "oneploom followup " + hooks.HOOKS[event][1] and not item.get("async"):
            registered.setdefault(event, []).append(item)
        elif affected := hooks.matches(event, matcher) & _ANALYSIS[event]:
            if event != "SessionStart" or "startup" not in affected:
                raise _unverified()
            path, digest = _startup_script(root, item)
            label = f"SessionStart ({', '.join(sorted(affected))}) · {source.name} · {path}"
            scripts.append((label, digest))
    # TOML은 config/read에도 나타난다. 실제 등록으로 확인한 항목만 설정 비교에서 분리한다.
    configured, state = hooks.configured_hooks(project)
    for event, groups in configured.items():
        for group in groups:
            for handler in group["hooks"]:
                if handler["type"] != "command":
                    raise _unverified()
                command = handler.get("commandWindows") or handler["command"]
                inline[event.casefold(), group.get("matcher"), command] -= 1
    if any(inline.values()):
        raise _unverified()
    hooks.missing(registered)
    return state, scripts
