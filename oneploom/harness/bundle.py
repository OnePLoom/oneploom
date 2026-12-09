"""배포 자산과 Codex의 실제 발견 위치를 연결한다. 사용자 원문은 생성 입력과 구분한다."""

from importlib.resources import files
import json
import tomllib

from ..errors import Problem
from ..projects.config import parse_json


SKILLS = ("docs", "verify", "retry", "runbook", "followup")
BEGIN = "<!-- oneploom:begin -->"
END = "<!-- oneploom:end -->"
HOOKS = {"SessionStart": ("startup|resume|clear|compact|fork", "session-start"),
         "PreCompact": ("manual|auto", "pre-compact"), "PostCompact": ("manual|auto", "post-compact")}


def assets():
    source = files(__package__) / "templates"
    result = {f".agents/skills/oneploom-{name}/SKILL.md": (source / "skills" / (name + ".md")).read_bytes()
              for name in SKILLS}
    result["oneploom/followup.py"] = (source / "followup.py").read_bytes()
    return result


def instructions(before):
    """기존 본문을 바이트 그대로 앞에 보존한다. 이미 연결된 사용자 구역은 수정하지 않는다."""
    try:
        text = before.decode("utf-8-sig") if before is not None else ""
    except UnicodeError as error:
        raise Problem("instructions_encoding", "기존 AGENTS의 UTF-8 형식을 확인해 주세요. 인코딩을 자동 변경하지 않습니다.", 3) from error
    if BEGIN in text or END in text:
        if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
            raise Problem("instructions_conflict", "AGENTS의 OnepLoom 구역이 중복되거나 불완전합니다. 기존 내용을 확인해 주세요.", 3)
        return before
    block = (files(__package__) / "templates/instructions.md").read_bytes()
    if before is None or not before:
        return block
    newline = b"\r\n" if b"\r\n" in before else b"\n"
    if newline == b"\r\n":
        block = block.replace(b"\n", newline)
    return before + (newline if before.endswith(newline) else newline * 2) + block


def hooks(before, config):
    """공식 JSON에 누락된 전용 이벤트만 더한다. 기존 TOML/JSON 등록은 중복 실행하지 않는다."""
    try:
        value = {} if before is None else parse_json(before.decode("utf-8-sig"))
        settings = {} if config is None else tomllib.loads(config.decode("utf-8-sig"))
        if not isinstance(value, dict) or not isinstance(value.get("hooks", {}), dict):
            raise ValueError("hooks object")
        inline = settings.get("hooks", {})
        if not isinstance(inline, dict):
            raise ValueError("inline hooks object")
        registered = {}
        for source in (value.get("hooks", {}), inline):
            for event, groups in source.items():
                if not isinstance(groups, list):
                    raise ValueError("hook groups")
                for group in groups:
                    if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                        raise ValueError("hook group")
                    for handler in group.get("hooks", []):
                        if not isinstance(handler, dict):
                            raise ValueError("hook handler")
                        command = handler.get("commandWindows", handler.get("command_windows", handler.get("command", "")))
                        if not isinstance(command, str):
                            raise ValueError("hook command")
                        if handler.get("type") == "command" and command.split()[:2] == ["oneploom", "followup"]:
                            registered.setdefault(event, []).append((group, handler, command))
        changed = False
        for event, (matcher, mode) in HOOKS.items():
            found = registered.get(event, [])
            if found:
                # 같은 역할의 사용자 수정 명령을 다른 공식 연결로 덮거나 하나 더 만들지 않는다.
                if len(found) != 1:
                    raise Problem("hooks_conflict", "같은 OnepLoom 복구 이벤트가 여러 출처에 있습니다. 중복 연결을 확인해 주세요.", 3)
                continue
            value.setdefault("hooks", {}).setdefault(event, []).append({
                "matcher": matcher, "hooks": [{"type": "command", "command": "oneploom followup " + mode}]})
            changed = True
        if not changed:
            return before
        return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        raise Problem("hooks_invalid", "기존 Codex hook 설정 형식을 확인해 주세요. 다른 설정을 덮어쓰지 않습니다.", 3) from error
