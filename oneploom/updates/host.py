"""대화나 처리기를 실행하지 않고, 실제 Codex가 읽은 프로젝트 스킬과 훅을 대조한다."""

from pathlib import Path

from ..codex.discovery import discover_codex
from ..codex.metadata import MetadataSession, listing
from ..errors import Problem
from ..harness import hooks
from ..harness.host import registrations
from ..projects.loading import load_connection
from .comparison import DETACH, HOOKS, unit


def verify_host(root, plan, *, previous):
    """기존 활성 환경과 최종 재조회 모두 확인한다. 사용자 설정이나 훅 신뢰는 바꾸지 않는다."""
    installation = discover_codex(saved_path=load_connection(root).codex_path)
    try:
        with MetadataSession(installation.command, root) as host:
            skills = listing(host, root, "skills")
            items = listing(host, root, "hooks")
        registered = registrations(root, items, require_trust=plan.operation != DETACH)
        if plan.operation == DETACH:
            # 사용자의 동명 스킬, 다른 출처의 훅, 신뢰 설정은 해제 대상이 아니다.
            paths = {Path(skill["path"]) for skill in skills}
            for name in plan.origin.assets:
                if name.endswith("/SKILL.md") and (root / name in paths) != previous:
                    raise ValueError(name)
            for event, entry in plan.origin.hook_entries.items():
                found = [h for h in registered.get(event, []) if Path(h["sourcePath"]) == root / HOOKS
                         and h.get("matcher") == entry["matcher"]
                         and h["command"] == entry["hooks"][0]["command"]]
                if len(found) != int(previous):
                    raise ValueError(event)
            return
        expected = plan.origin.hook_entries if previous else plan.source["hooks"]
        for name in plan.origin.assets:
            if not name.endswith("/SKILL.md"):
                continue
            path = root / name
            matches = [s for s in skills if s["name"] == path.parent.name]
            skill, = [s for s in matches if Path(s["path"]) == path]
            if unit(name) == "harness" and (not skill["enabled"] or sum(bool(s["enabled"]) for s in matches) != 1):
                raise Problem("update_skill_disabled", f"{name}의 활성 상태를 /skills에서 확인하세요. 설정을 대신 변경하지 않습니다.", 3)
        if hooks.missing(registered):
            raise ValueError("missing hook")
        for event, group in expected.items():
            if not any(Path(item["sourcePath"]) == root / HOOKS and item.get("matcher") == group["matcher"]
                       and item["command"] == group["hooks"][0]["command"] for item in registered[event]):
                raise ValueError(event)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise Problem("update_host_unverified", "현재 Codex에서 프로젝트의 스킬 또는 복구 훅 연결을 확인하지 못했습니다. "
                      "/skills와 /hooks에서 프로젝트 신뢰, 실제 경로와 중복을 확인하세요.", 3) from error
