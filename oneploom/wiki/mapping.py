"""역할과 작업 범위로 원문 위치를 조회한다. 파일을 만들거나 수정하지 않는다."""

from dataclasses import dataclass
from enum import StrEnum, unique
from pathlib import Path
import stat

from ..errors import Problem
from ..platforms.windows.files import read_observed_file, observe_file
from ..platforms.windows.paths import windows_path
from ..projects.config import parse_json


@unique
class Role(StrEnum):
    INDEX = "index"
    REQUIREMENTS = "requirements"
    CONTRACT = "contract"
    ARCHITECTURE = "architecture"
    DEVELOPMENT = "development"
    DISCUSSION = "discussion"
    DECISION = "decision"
    RUNBOOK = "runbook"
    EVIDENCE = "evidence"
    EXPLAINER = "explainer"


@dataclass(frozen=True)
class Entry:
    role: Role
    scope: str
    root: str
    path: str
    section: str | None
    source: str
    position: int
    context: tuple[str, ...] = ()


def _scope(value):
    # 공백/대소문자를 자동 보정하면 서로 다른 팀의 범위가 조용히 합쳐진다.
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ord(char) < 32 or char == "\x7f" for char in value)):
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _relative_path(value):
    parsed = windows_path(value, relative=True)
    value.encode("utf-8")
    if ".git" in (part.lower() for part in parsed.parts):
        raise ValueError("Git internal path")
    if ".oneploom" in (part.lower() for part in parsed.parts):
        raise ValueError("private state path")
    return parsed


def _target(root, value):
    relative = _relative_path(value)
    candidate = root.joinpath(*relative.parts).resolve(strict=True)
    if not candidate.is_relative_to(root) or candidate == root:
        raise ValueError("outside registered root")
    _relative_path(candidate.relative_to(root).as_posix())
    info = candidate.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    return candidate


def _issue(reason, source, message, *, position=None):
    issue = {"reason": reason, "source": source, "message": message}
    if position is not None:
        issue["position"] = position
    return issue


def _read_map(wiki, value, observations, allowed_maps):
    relative = _relative_path(value)
    if allowed_maps is not None:
        if ".." in relative.parts or relative not in allowed_maps:
            raise Problem("map_unavailable", "위치표가 없거나 제외됐습니다. 문서 목록을 보려면 위치표를 확인하세요. "
                          "위치표 없이 코드 규모만 보려면 --preview --scope 경로를 사용하세요.", 3)
    path = _target(wiki, value)
    if allowed_maps is not None and path != wiki / relative:
        raise Problem("map_changed", "위치표 경로가 변경됐습니다. 현재 범위를 다시 확인하세요.", 3)
    observation, body = read_observed_file(path)
    data = parse_json(body.decode("utf-8-sig"))
    observations.append((value, path, observation))
    return data, path


def _entries(data, source, issues):
    result = []
    values = data.get("entries", [])
    if not isinstance(values, list):
        issues.append(_issue("invalid_entries", source, "entries는 문서 연결의 배열이어야 합니다."))
        return result
    for position, value in enumerate(values, 1):
        try:
            if (not isinstance(value, dict)
                    or not {"role", "scope", "root", "path"} <= value.keys()
                    or value.keys() - {"role", "scope", "root", "path", "section", "context"}):
                raise ValueError("entry fields")
            role = Role(value["role"])
            if not _scope(value["scope"]) or value["root"] not in ("code", "wiki"):
                raise ValueError("scope or root")
            _relative_path(value["path"])
            section = value.get("section")
            if "section" in value and not _scope(section):
                raise ValueError("section")
            context = value.get("context", [])
            if "context" in value and (
                    role != Role.REQUIREMENTS or value["root"] != "wiki" or value["scope"] == "common"
                    or not isinstance(context, list) or not context
                    or any(not _scope(name) or name in ("common", value["scope"]) for name in context)
                    or len(set(context)) != len(context)):
                issues.append(_issue("invalid_entry", source,
                                     "context에는 기능별 WIKI 요구에서 함께 읽을 다른 기능 이름만 한 번씩 적으세요.",
                                     position=position))
                continue
            result.append(Entry(role, value["scope"], value["root"], value["path"],
                                section, source, position, tuple(context)))
        except (ValueError, TypeError):
            issues.append(_issue("invalid_entry", source,
                                 "역할, 범위, 원본 이름(code/wiki), 상대 경로와 선택한 절 이름을 확인하세요.",
                                 position=position))
    return result


def _load(wiki, *, allowed_maps=None):
    issues, entries, observations = [], [], []
    pending = [("map.json", True)]
    visited = set()
    for source, top in pending:
        try:
            data, path = _read_map(wiki, source, observations, allowed_maps)
            if path in visited:
                issues.append(_issue("duplicate_map", source, "같은 위치표가 여러 번 연결됐습니다."))
                continue
            visited.add(path)
            allowed = {"entries", "maps"} if top else {"entries"}
            if not isinstance(data, dict) or data.keys() - allowed:
                raise ValueError("map fields")
            entries.extend(_entries(data, source, issues))
            maps = data.get("maps", [])
            if not isinstance(maps, list):
                raise ValueError("map list")
            if not data.get("entries") and not maps:
                issues.append(_issue("map_unconfigured", source,
                                     "등록된 문서가 없습니다. 실제 문서를 먼저 연결하세요."))
            for position, name in enumerate(maps, 1):
                try:
                    _relative_path(name)
                    pending.append((name, False))
                except (TypeError, ValueError):
                    issues.append(_issue("invalid_map_path", source,
                                         "하위 위치표에는 WIKI 안의 상대 파일 경로가 필요합니다.",
                                         position=position))
        except FileNotFoundError:
            issues.append(_issue("map_not_found", source,
                                 "위치표가 없습니다. 기존 문서 위치를 확인해 연결하세요. 빈 표로 대신하지 않습니다."))
        except PermissionError:
            issues.append(_issue("map_access_denied", source, "위치표를 읽을 권한을 확인하세요."))
        except (ValueError, UnicodeError, TypeError, RecursionError):
            issues.append(_issue("invalid_map", source,
                                 "UTF-8 JSON 객체, 중복 키, 필드와 등록 범위 안의 경로를 확인하세요."))
        except Problem as error:
            issues.append(_issue(error.reason, source, str(error)))
        except OSError:
            issues.append(_issue("map_read_failed", source,
                                 "위치표를 읽지 못했습니다. 파일 종류와 사용 중인 프로그램을 확인하세요."))
    requirements = {e.scope for e in entries if e.root == "wiki" and e.role == Role.REQUIREMENTS}
    for entry in entries:
        if any(name not in requirements for name in entry.context):
            issues.append(_issue("unknown_context", entry.source,
                                 "함께 읽을 요구사항 범위가 없습니다. 위치표의 context를 확인하세요.",
                                 position=entry.position))
    if not entries and not issues:
        issues.append(_issue("map_unconfigured", "map.json",
                             "등록된 문서가 없습니다. 기존 문서 또는 새로 작성한 실제 문서를 먼저 연결하세요."))
    return entries, issues, observations


def _check_maps(wiki, observations, issues):
    for source, path, before in observations:
        try:
            # 원본 파일이 그대로여도 등록한 junction이 다른 위치를 가리킬 수 있다.
            if observe_file(path) == before and _target(wiki, source) == path:
                continue
        except (Problem, OSError, ValueError):
            pass
        issues.append(_issue("map_changed", source,
                             "조회 중 위치표가 달라졌습니다. 반환 위치를 사용하지 말고 다시 조회하세요."))


def registered_entries(wiki, *, allowed_maps):
    """복원 자료 목록 안에서 위치표만 읽는다. 일부만 읽은 표로 선택지를 확정하지 않는다."""
    entries, issues, observations = _load(wiki, allowed_maps=allowed_maps)
    _check_maps(wiki, observations, issues)
    if issues:
        raise Problem(issues[0]["reason"], issues[0]["message"], 3)
    return entries, {path.relative_to(wiki) for _, path, _ in observations}


def related_requirements(entries, scopes):
    """직접 지정한 관계만 한 번 읽는다. 참고한 상위 범위에서 다른 연결을 따라가지 않는다."""
    return {name for entry in entries if entry.scope in scopes for name in entry.context}


def locate_documents(code: Path, wiki: Path, *, roles=(), scopes=(), listing=False):
    """위치와 관계를 반환한다. 본문 읽기, 절 선택, 의미 검증은 호출자가 수행한다.

    위치표 전체를 읽되 원문 본문은 읽지 않는다. 절은 원문에서 대조할 요청값이며
    해당 제목이 존재하거나 유일하다는 판정이 아니다. 오류가 있으면 부분 조회다.
    """
    if (not isinstance(roles, (list, tuple)) or not isinstance(scopes, (list, tuple))
            or not all(_scope(scope) for scope in scopes)
            or (listing and (roles or scopes)) or (not listing and not roles)):
        raise Problem("invalid_document_query", "역할과 선택할 범위를 지정하거나 --list로 등록 범위를 조회하세요.", 2)
    try:
        selected_roles = {Role(role) for role in roles}
    except (ValueError, TypeError) as error:
        raise Problem("invalid_document_role", "지원하는 문서 역할은 docs --help에서 확인하세요.", 2) from error
    roots = {"code": code.resolve(strict=True), "wiki": wiki.resolve(strict=True)}
    entries, issues, observations = _load(roots["wiki"])
    known_scopes = sorted({entry.scope for entry in entries})
    if listing:
        result = {"roles": [role.value for role in Role], "scopes": known_scopes,
                  "registered_roles": sorted({entry.role.value for entry in entries}), "issues": issues}
    else:
        selected_scopes = {"common", *scopes}
        for scope in dict.fromkeys(scopes):
            if scope not in known_scopes:
                issues.append(_issue("scope_not_registered", "map.json",
                                     "요청한 범위가 등록되지 않았습니다. --list에서 범위를 확인하세요."))
        context = related_requirements(entries, selected_scopes)
        documents = {}
        matched_roles = set()
        for entry in entries:
            shared = entry.root == "wiki" and entry.role == Role.REQUIREMENTS and entry.scope in context
            if entry.role not in selected_roles or (entry.scope not in selected_scopes and not shared):
                continue
            matched_roles.add(entry.role)
            try:
                path = _target(roots[entry.root], entry.path)
                info = path.stat()
                # 동일한 실제 파일은 한 번만 반환하되 역할/범위/절의 관계는 보존한다.
                key = (info.st_dev, info.st_ino)
                document = documents.setdefault(key, {
                    "path": str(path), "references": [], "content_read": False})
                reference = {"role": entry.role.value, "scope": entry.scope, "root": entry.root,
                             "path": entry.path, "source": entry.source, "position": entry.position}
                if entry.scope not in selected_scopes:
                    reference["read_only"] = True
                if entry.section is not None:
                    reference.update(section=entry.section, section_status="not_checked")
                if any(all(previous.get(k) == reference.get(k) for k in ("role", "scope", "section"))
                       for previous in document["references"]):
                    issues.append(_issue("duplicate_entry", entry.source,
                                         "같은 원문과 역할, 범위, 절의 연결이 반복됐습니다.", position=entry.position))
                document["references"].append(reference)
            except FileNotFoundError:
                issues.append(_issue("document_not_found", entry.source,
                                     "연결한 원문이 없습니다. 해당 항목의 경로를 확인하세요.", position=entry.position))
            except PermissionError:
                issues.append(_issue("document_access_denied", entry.source,
                                     "연결한 원문의 접근 권한을 확인하세요.", position=entry.position))
            except (ValueError, OSError):
                issues.append(_issue("invalid_document_path", entry.source,
                                     "등록한 원본 안의 일반 파일인지 확인하세요. 다른 사본으로 대신하지 않습니다.",
                                     position=entry.position))
        for role in sorted(selected_roles - matched_roles):
            issues.append(_issue("role_not_registered", "map.json",
                                 f"선택 범위에 {role.value} 연결이 없습니다. 문서 자체가 없다는 판정은 아닙니다."))
        result = {"entries": list(documents.values()), "issues": issues}
    _check_maps(roots["wiki"], observations, result["issues"])
    return result
