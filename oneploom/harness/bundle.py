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
