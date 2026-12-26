"""실행 시점과 Windows 명령을 대조해 복구가 빠지거나 겹치는 경우를 찾는다."""

from pathlib import PureWindowsPath
import re
import tomllib

from ..errors import Problem
from ..projects.config import parse_json


HOOKS = {"SessionStart": ("startup|resume|clear|compact|fork", "session-start"),
         "PreCompact": ("manual|auto", "pre-compact"), "PostCompact": ("manual|auto", "post-compact")}


def conflict(event, detail):
    if event not in HOOKS:
        event = "Codex"
    return Problem("hooks_conflict", f"{event} 복구 훅을 연결할 수 없습니다. {detail} "
                   "Codex /hooks에서 출처와 실행 조건, 명령을 확인하세요. 기존 등록은 변경하지 않습니다.", 3)


def matches(event, matcher):
    """Codex가 필터를 적용하는 이벤트의 알려진 입력만 비교한다."""
    cases = HOOKS[event][0].split("|")
    if matcher in (None, "", "*", ".*", "^.*$"):
        return set(cases)
    # 정규식 엔진마다 해석이 달라지는 표현이나 임의의 반복식을 대신 실행하지 않는다.
    if (not isinstance(matcher, str) or len(matcher) > 256
            or not re.fullmatch(r"[a-zA-Z|^$().]+", matcher.replace("(?:", "("))):
        raise conflict(event, "실행 조건을 안전하게 해석할 수 없습니다.")
    try:
        pattern = re.compile(matcher)
    except re.error as error:
        raise conflict(event, "실행 조건의 형식을 확인하세요.") from error
    return {case for case in cases if pattern.search(case)}


def recovery(event, command):
    """명령을 실행하지 않고 직접 호출하는 처리기인지 확인한다."""
    if not isinstance(command, str):
        raise ValueError("command")
    invocation = re.fullmatch(r'(?:"([^"]+)"|(\S+))\s+followup(?:\s+(.*))?', command.strip(), re.DOTALL)
    if invocation:
        program = PureWindowsPath(invocation[1] or invocation[2])
        if program.name.casefold() in ("oneploom", "oneploom.exe"):
            if event not in HOOKS:
                raise conflict(event, "지원하는 복구 시점과 일치하지 않습니다.")
            if invocation[3] != HOOKS[event][1]:
                raise conflict(event, f"이 시점에는 oneploom followup {HOOKS[event][1]} 명령이 필요합니다.")
            return True
    indirect = r"""(?i)\boneploom(?:\.(?:exe|cmd|bat|ps1|py|cli))?["']?\s+followup\b"""
    if (re.search(indirect, command)
            and not re.fullmatch(r'(?i)echo\s+[^|&;<>$\x60\r\n]+', command.strip())):
        raise conflict(event, "다른 명령을 거쳐 복구를 실행하는지 확인이 필요합니다.")
    return False


def configured_hooks(config):
    """Codex 설정의 실행 그룹과 훅별 신뢰 기록을 분리한다."""
    section = config.get("hooks")
    if section is None:
        return {}, {}
    if not isinstance(section, dict):
        raise ValueError("hooks object")
    groups = section.copy()
    state = groups.pop("state", {})
    if not isinstance(state, dict) or any(not isinstance(entry, dict) for entry in state.values()):
        raise ValueError("hook state")
    if any(not isinstance(entries, list) for entries in groups.values()):
        raise ValueError("hook groups")
    return groups, state


def settings(before, config):
    """두 프로젝트 파일의 유효한 Windows 연결을 원래 그룹과 함께 보관한다."""
    try:
        value = {} if before is None else parse_json(before.decode("utf-8-sig"))
        options = {} if config is None else tomllib.loads(config.decode("utf-8-sig"))
        if not isinstance(value, dict) or not isinstance(options.get("features", {}), dict):
            raise ValueError("settings")
        if options.get("features", {}).get("hooks") is False:
            raise conflict("Codex", "이 프로젝트에서 훅을 꺼 두었습니다.")
        registered = {}
        inline, _ = configured_hooks(options)
        for source in (value.get("hooks", {}), inline):
            if not isinstance(source, dict):
                raise ValueError("hooks object")
            for event, groups in source.items():
                if not isinstance(groups, list):
                    raise ValueError("hook groups")
                for group in groups:
                    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                        raise ValueError("hook group")
                    for handler in group["hooks"]:
                        if not isinstance(handler, dict):
                            raise ValueError("hook handler")
                        if handler.get("type") != "command":
                            continue
                        command = handler.get("commandWindows", handler.get("command_windows", handler.get("command")))
                        if recovery(event, command):
                            if (handler.get("async") or handler.get("enabled") is False
                                    or group.get("enabled") is False):
                                raise conflict(event, "동기 실행이 필요한 복구 처리가 꺼져 있거나 비동기입니다.")
                            registered.setdefault(event, []).append(group)
        return value, registered
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        raise Problem("hooks_invalid", "기존 Codex 훅의 JSON과 TOML 형식을 확인해 주세요. 원본은 유지합니다.", 3) from error


def missing(registered, *, owned=()):
    """각 조건에 대해 하나의 복구 명령만 허용하고, 미등록 조건만 한 그룹으로 묶는다."""
    additions = {}
    for event, (pattern, mode) in HOOKS.items():
        covered = set()
        for group in registered.get(event, []):
            current = matches(event, group.get("matcher"))
            overlap = covered & current
            if overlap:
                raise conflict(event, f"{', '.join(sorted(overlap))}에서 같은 복구가 두 번 실행됩니다.")
            covered.update(current)
        gaps = [case for case in pattern.split("|") if case not in covered]
        # 압축 후 안내는 SessionStart(compact)가 맡는다. 기존 설치나 팀의 PostCompact는 계속 검증한다.
        if gaps and (event != "PostCompact" or event in owned):
            additions[event] = {"matcher": "|".join(gaps),
                                "hooks": [{"type": "command", "command": "oneploom followup " + mode}]}
    return additions
