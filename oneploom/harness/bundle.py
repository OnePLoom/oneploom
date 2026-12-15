"""배포 자산과 Codex의 실제 발견 위치를 연결한다. 사용자 원문은 생성 입력과 구분한다."""

from importlib.resources import files
import json
import tomllib

from ..errors import Problem
from ..projects.config import parse_json


SKILLS = ("connect", "docs", "write-tests", "verify", "retry", "runbook", "followup", "reconstruct")
GIT_SKILLS = {role: f".agents/skills/oneploom-{role}/SKILL.md" for role in ("issue", "commit", "pr")}
EXPLAINER = ".agents/skills/oneploom-explain/SKILL.md"
BEGIN = "<!-- oneploom:begin -->"
END = "<!-- oneploom:end -->"
HOOKS = {"SessionStart": ("startup|resume|clear|compact|fork", "session-start"),
         "PreCompact": ("manual|auto", "pre-compact"), "PostCompact": ("manual|auto", "post-compact")}


def git_assets():
    source = files(__package__) / "templates" / "skills"
    return {name: (source / (role + ".md")).read_bytes() for role, name in GIT_SKILLS.items()}


def assets(*, explainers=False, git=False):
    source = files(__package__) / "templates"
    result = {f".agents/skills/oneploom-{name}/SKILL.md": (source / "skills" / (name + ".md")).read_bytes()
              for name in SKILLS}
    if git:
        result.update(git_assets())
    if explainers:
        result[EXPLAINER] = (source / "skills/explain.md").read_bytes()
    result["oneploom/followup.py"] = (source / "followup.py").read_bytes()
    return result


def instructions():
    return (files(__package__) / "templates/instructions.md").read_bytes()


def distribution(before, candidates, instructions_path):
    """관리 도구가 만든 파일과 항목을 고정한다. 팀이 먼저 둔 동명 자산은 포함하지 않는다."""
    generated = [name for name in assets(explainers=True, git=True)
                 if name in candidates and before[name][0] is None]
    if not instructions_path:
        return {"files": generated}
    path = ".codex/hooks.json"
    entries = {}
    if path in candidates:
        original = before[path][1]
        existing = parse_json(original.decode("utf-8-sig")).get("hooks", {}) if original else {}
        for event, groups in parse_json(candidates[path].decode("utf-8"))["hooks"].items():
            if len(groups) > len(existing.get(event, [])):
                entries[event] = groups[-1]
    old = before[instructions_path][1] or b""
    new = candidates.get(instructions_path, b"")
    template = instructions().replace(b"\r\n", b"\n").strip()
    managed = BEGIN.encode() not in old and template in new.replace(b"\r\n", b"\n")
    return {"files": generated, "hooks": entries, "template": template.decode(), "managed_block": managed}


def hook_settings(before, config):
    """두 설정에서 OnepLoom 처리기로 들어오는 연결을 함께 찾는다."""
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
        return value, registered
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        raise Problem("hooks_invalid", "기존 Codex hook 설정 형식을 확인해 주세요. 다른 설정을 덮어쓰지 않습니다.", 3) from error


def hooks(before, config):
    """공식 JSON에 누락된 전용 이벤트만 더한다. 기존 TOML/JSON 등록은 중복 실행하지 않는다."""
    value, registered = hook_settings(before, config)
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
