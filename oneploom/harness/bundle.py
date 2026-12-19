"""배포 자산과 Codex의 실제 발견 위치를 연결한다. 사용자 원문은 생성 입력과 구분한다."""

from importlib.resources import files

from ..projects.config import parse_json
from . import FOLLOWUP_HANDLER, hook_edits, hooks as recovery


SKILLS = ("connect", "docs", "write-tests", "verify", "retry", "runbook", "followup", "reconstruct")
GIT_SKILLS = {role: f".agents/skills/oneploom-{role}/SKILL.md" for role in ("issue", "commit", "pr")}
EXPLAINER = ".agents/skills/oneploom-explain/SKILL.md"
BEGIN = "<!-- oneploom:begin -->"
END = "<!-- oneploom:end -->"
HOOKS = recovery.HOOKS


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
    result[FOLLOWUP_HANDLER] = (source / "followup.py").read_bytes()
    return result


def instructions():
    return (files(__package__) / "templates/instructions.md").read_bytes()


def split_writing(template):
    # 배포 원본의 단일 항목만 식별한다. 사용자 문장에서 제목을 찾아 삭제하지 않는다.
    lines = template.splitlines(keepends=True)
    prefix = "- **글쓰기** ".encode()
    positions = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    if len(positions) != 1:
        return None, template
    guide = lines.pop(positions[0])
    return guide.rstrip(b"\r\n"), b"".join(lines)


def added_hooks(before, candidates):
    path = ".codex/hooks.json"
    entries = {}
    if path in candidates:
        original = before[path][1]
        existing = parse_json(original.decode("utf-8-sig")).get("hooks", {}) if original else {}
        for event, groups in parse_json(candidates[path].decode("utf-8-sig"))["hooks"].items():
            if len(groups) > len(existing.get(event, [])):
                entries[event] = groups[-1]
    return entries


def distribution(before, candidates, instructions_path):
    """관리 도구가 만든 파일과 항목을 고정한다. 팀이 먼저 둔 동명 자산은 포함하지 않는다."""
    generated = [name for name in assets(explainers=True, git=True)
                 if name in candidates and before[name][0] is None]
    if not instructions_path:
        return {"files": generated}
    entries = added_hooks(before, candidates)
    old = before[instructions_path][1] or b""
    new = candidates.get(instructions_path, b"")
    template = instructions().replace(b"\r\n", b"\n").strip()
    managed = BEGIN.encode() not in old and template in new.replace(b"\r\n", b"\n")
    return {"files": generated, "hooks": entries, "template": template.decode(), "managed_block": managed}


def hooks(before, config):
    """기존 연결이 맡지 않은 조건만 프로젝트 JSON에 추가한다."""
    value, registered = recovery.settings(before, config)
    return hook_edits.append(before, value, recovery.missing(registered))
