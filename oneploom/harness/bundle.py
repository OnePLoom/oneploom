"""배포 자산과 Codex의 실제 발견 위치를 연결한다. 사용자 원문은 생성 입력과 구분한다."""

import hashlib
from importlib.resources import files

from ..errors import Problem
from ..projects.config import parse_json
from . import FOLLOWUP_HANDLER, hook_edits, hooks as recovery


SKILLS = ("connect", "docs", "write-tests", "verify", "retry", "runbook", "followup", "reconstruct")
BASE_SKILLS = {role: f".agents/skills/oneploom-{role}/SKILL.md" for role in SKILLS}
GIT_SKILLS = {role: f".agents/skills/oneploom-{role}/SKILL.md" for role in ("issue", "commit", "pr")}
EXPLAINER = ".agents/skills/oneploom-explain/SKILL.md"
BACKUP_GUIDE = ".agents/skills/oneploom-followup/references/backup.md"
BASE_FILES = frozenset((*BASE_SKILLS.values(), FOLLOWUP_HANDLER, BACKUP_GUIDE))
ALL_FILES = BASE_FILES.union(GIT_SKILLS.values(), (EXPLAINER,))
NOTICE = "oneploom/LICENSE"
BEGIN = "<!-- oneploom:begin -->"
END = "<!-- oneploom:end -->"
HOOKS = recovery.HOOKS


def notice(current):
    """팀 파일과 같으면 그대로 쓰고 다른 경우에는 원문을 덮지 않는다."""
    from ..installation.release import read_notice

    original = read_notice()
    if current is not None and current.replace(b"\r\n", b"\n") != original:
        raise Problem("harness_notice_conflict", f"{NOTICE}에 다른 내용이 있습니다. 기존 파일을 보존했습니다. "
                      "팀의 파일을 별도로 보관하고 OnepLoom 고지 위치를 확인한 뒤 다시 실행하세요.", 3)
    return original


def git_assets():
    source = files(__package__) / "templates" / "skills"
    return {name: (source / (role + ".md")).read_bytes() for role, name in GIT_SKILLS.items()}


def skill_hashes(body):
    """Git 체크아웃에서 바뀔 수 있는 두 줄바꿈 형식만 같은 스킬로 본다."""
    lf = body.replace(b"\r\n", b"\n")
    return [hashlib.sha256(value).hexdigest() for value in (lf, lf.replace(b"\n", b"\r\n"))]


def assets(*, explainers=False, git=False):
    source = files(__package__) / "templates"
    result = {path: (source / "skills" / (name + ".md")).read_bytes() for name, path in BASE_SKILLS.items()}
    if git:
        result.update(git_assets())
    if explainers:
        result[EXPLAINER] = (source / "skills/explain.md").read_bytes()
    result[FOLLOWUP_HANDLER] = (source / "followup.py").read_bytes()
    result[BACKUP_GUIDE] = (source / "backup.md").read_bytes()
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


def shared_git_skills(preserved):
    """이미 있던 파일은 선택 당시 확인한 내용과 공식 원본이 일치할 때만 재사용한다."""
    if not preserved.keys() & GIT_SKILLS.values():
        return {}
    shared = {}
    for name, body in git_assets().items():
        hashes = skill_hashes(body)
        if name in preserved and preserved[name]["sha256"] in hashes:
            shared[name] = hashes
    return shared


def distribution(before, candidates, instructions_path, *, git_preserved=None):
    """관리 도구가 만든 파일과 항목을 고정한다. 팀이 먼저 둔 동명 자산은 포함하지 않는다."""
    generated = [name for name in candidates if name in ALL_FILES and before[name][0] is None]
    if git_preserved is not None:
        return {"files": generated, "shared_git": shared_git_skills(git_preserved)}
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
