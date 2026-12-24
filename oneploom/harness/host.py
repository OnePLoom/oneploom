"""현재 Codex가 읽은 훅과 스킬을 대조한다. 사용자 신뢰와 활성 설정은 바꾸지 않는다."""

from pathlib import Path

from ..codex.metadata import MetadataSession, listing
from ..errors import Problem
from . import bundle, hooks, integration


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


def _hook_flag(settings, name):
    """설정이 없는 경우와 설정의 형식을 확인할 수 없는 경우를 구분한다."""
    if settings is None:
        return None
    if not isinstance(settings, dict):
        raise ValueError(name)
    value = settings.get(name)
    if value is not None and not isinstance(value, bool):
        raise ValueError(name)
    return value


def _instruction_files(config):
    try:
        return integration.instruction_files(config["project_doc_fallback_filenames"])
    except (KeyError, TypeError, ValueError) as error:
        raise Problem("harness_instructions_unavailable", "Codex의 project_doc_fallback_filenames에서 "
                      "대체 지침의 파일명과 순서를 확인한 뒤 init을 다시 실행하세요.", 3) from error


def fallback_files(command, root, arguments):
    """우선 지침 두 파일이 모두 없을 때만 선택한 프로필에서 대체 파일명을 조회한다."""
    with MetadataSession(command, root, arguments=arguments) as host:
        config = host.request("config/read", {"cwd": str(root), "includeLayers": False})
        return _instruction_files(config.get("config"))[len(integration.INSTRUCTION_FILES):]


def _check_instructions(config, instructions):
    limit = config.get("project_doc_max_bytes")
    if limit == 0:
        raise Problem("harness_instructions_unavailable", "Codex에서 프로젝트 지침 읽기가 꺼져 있습니다. "
                      "사용할 프로필의 project_doc_max_bytes를 확인한 뒤 init을 다시 실행하세요.", 3)
    if instructions is None:
        return
    name, size, absent = instructions
    if name not in integration.INSTRUCTION_FILES:
        selected = next((path for path in _instruction_files(config) if path not in absent), None)
        if selected != name:
            raise Problem("harness_instructions_unavailable", "현재 Codex가 검토한 지침을 선택하는지 확인할 수 없습니다. "
                          "계획을 준비한 프로필을 사용하거나 적용 전 계획을 취소하고 다시 준비하세요.", 3)
    if type(limit) is not int or limit < 0:
        raise Problem("harness_instructions_unavailable", "Codex의 project_doc_max_bytes를 읽지 못했습니다. "
                      "현재 CLI와 프로필을 확인한 뒤 init을 다시 실행하세요.", 3)
    if size > limit:
        raise Problem("harness_instructions_unavailable", f"프로젝트 지침은 {size}바이트이고 현재 Codex는 "
                      f"{limit}바이트까지만 읽습니다. 프로필의 project_doc_max_bytes를 확인하세요. "
                      "지침을 편집하려면 적용 전 계획을 취소하고 다시 준비하세요.", 3)


def check_installation(command, root, arguments, expected, *, instructions=None):
    """최초 분석과 적용 때만 기존 등록과 충돌을 확인한다. 처리기는 실행하지 않는다."""
    try:
        with MetadataSession(command, root, arguments=arguments) as host:
            config = host.request("config/read", {"cwd": str(root), "includeLayers": False})["config"]
            _check_instructions(config, instructions)
            if _hook_flag(config.get("features"), "hooks") is False:
                raise hooks.conflict("Codex", "현재 설정에서 훅을 꺼 두었습니다.")
            policy = host.request("configRequirements/read")["requirements"]
            if _hook_flag(policy, "allowManagedHooksOnly") is True:
                raise hooks.conflict("Codex", "관리자가 지정한 훅만 허용됩니다. 관리자에게 프로젝트 훅 정책을 확인하세요.")
            entries = registrations(root, listing(host, root, "hooks"), require_trust=False)
            if hooks.missing(entries) != (expected or {}):
                raise Problem("harness_host_unverified",
                              "Codex에서 보이는 훅이 프로젝트 설정과 다릅니다.\n"
                              "이 프로젝트 폴더에서 같은 프로필로 codex를 직접 열어 프로젝트 신뢰 여부를 검토하세요.\n"
                              "열린 대화에서 /hooks와 /skills로 이 프로젝트의 항목과 출처를 확인하세요. "
                              "개별 훅은 명령을 검토한 뒤 신뢰 여부를 결정하세요.", 3)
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
            raise Problem("harness_host_unverified", "선택한 프로필에서 Codex 설정이나 등록 정보를 조회할 수 없습니다. "
                          "현재 CLI가 이 프로필의 조회를 지원하는지 확인하세요. 같은 프로필로 Codex를 열면 "
                          "/hooks와 /skills에서 등록 상태를 확인할 수 있습니다.", 3) from error
        raise
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise Problem("harness_host_unverified", "Codex의 훅 설정과 프로젝트의 설치 내용을 대조할 수 없습니다. "
                      "프로젝트 신뢰와 설정 오류를 확인하세요. 같은 프로필의 Codex에서 /hooks와 /skills를 열어 "
                      "등록된 항목의 출처와 활성 상태를 확인하세요.", 3) from error
