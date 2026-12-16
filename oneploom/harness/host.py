"""현재 Codex가 읽은 훅과 스킬을 대조한다. 사용자 신뢰와 활성 설정은 바꾸지 않는다."""

from pathlib import Path

from ..codex.metadata import MetadataSession, listing
from ..errors import Problem
from . import bundle, hooks


def registrations(root, items, *, require_trust):
    """다른 출처에서 들어온 같은 복구를 프로젝트의 설치 항목으로 간주하지 않는다."""
    registered = {}
    events = {event.casefold(): event for event in hooks.HOOKS}
    paths = {root / ".codex/hooks.json", root / ".codex/config.toml"}
    for item in items:
        event = events.get(item["eventName"].casefold(), item["eventName"])
        if item["handlerType"] != "command" or not hooks.recovery(event, item["command"]):
            continue
        if item["isManaged"] or Path(item["sourcePath"]) not in paths:
            raise hooks.conflict(event, "프로젝트 밖의 설정이나 관리 정책에도 같은 복구가 있습니다.")
        if item["enabled"] is not True or item.get("async"):
            raise hooks.conflict(event, "비활성화 또는 비동기 설정으로 복구를 확인할 수 없습니다.")
        if require_trust and item.get("trustStatus") != "trusted":
            raise Problem("update_hook_review", f"Codex /hooks에서 {event}의 출처와 명령을 검토하세요. "
                          "신뢰 여부를 직접 결정한 후 대화를 닫고 다시 확인하세요.", 3)
        registered.setdefault(event, []).append(item)
    return registered


def check_installation(command, root, arguments, expected):
    """최초 분석과 적용 때만 기존 등록과 충돌을 확인한다. 처리기는 실행하지 않는다."""
    try:
        with MetadataSession(command, root, arguments=arguments) as host:
            config = host.request("config/read", {"cwd": str(root), "includeLayers": False})["config"]
            if (config.get("features") or {}).get("hooks") is False:
                raise hooks.conflict("Codex", "현재 설정에서 훅을 꺼 두었습니다.")
            policy = host.request("configRequirements/read", {})["requirements"] or {}
            if policy.get("allowManagedHooksOnly"):
                raise hooks.conflict("Codex", "관리자가 지정한 훅만 허용됩니다. 관리자에게 프로젝트 훅 정책을 확인하세요.")
            entries = registrations(root, listing(host, root, "hooks"), require_trust=False)
            if hooks.missing(entries) != (expected or {}):
                raise ValueError("hooks")
            skills = listing(host, root, "skills")
        for name in bundle.SKILLS:
            key = "oneploom-" + name
            target = root / ".agents/skills" / key / "SKILL.md"
            found = [s for s in skills if s["name"] == key and (s["enabled"] or Path(s["path"]) == target)]
            if not found and expected is not None and not target.is_file():
                continue
            if len(found) != 1 or Path(found[0]["path"]) != target or not found[0]["enabled"]:
                raise Problem("harness_skill_conflict", f"Codex /skills에서 {key}의 활성 상태와 출처를 확인하세요. "
                              "기존 스킬을 바꾸거나 같은 이름으로 추가하지 않았습니다.", 3)
        return [event for event, items in entries.items() if any(item.get("trustStatus") != "trusted" for item in items)]
    except Problem as error:
        if error.reason.startswith("codex_query_"):
            raise Problem("harness_host_unverified", "현재 Codex 설정으로 설치 전후의 훅과 스킬을 조회할 수 없습니다. "
                          "사용 중인 CLI에서 선택한 프로필로 사전 조회가 가능한지 확인하세요. "
                          "다른 프로필을 대신 사용하지 않습니다.", 3) from error
        raise
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise Problem("harness_host_unverified", "프로젝트 설정과 Codex가 읽은 복구 조건을 대조할 수 없습니다. "
                      "프로젝트 신뢰, /hooks와 /skills의 출처 및 설정 오류를 확인한 뒤 init을 다시 실행하세요.", 3) from error
