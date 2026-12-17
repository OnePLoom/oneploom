"""복원 전에 위치표와 자료 목록을 대조한다. 경로 힌트는 읽기나 변경 허가가 아니다."""

from dataclasses import dataclass
from pathlib import PureWindowsPath

from ..errors import Problem
from ..platforms.windows.paths import windows_path
from .mapping import Role, registered_entries, related_requirements
from .sources import SourceStatus


@dataclass(frozen=True, order=True)
class Reference:
    scope: str
    role: Role
    section: str
    context: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocumentChoice:
    path: str
    references: tuple[Reference, ...]
    excluded_sections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Choices:
    features: tuple[str, ...]
    documents: tuple[DocumentChoice, ...]
    code_hints: tuple[str, ...]
    unavailable: int
    unknown_features: tuple[str, ...]
    maps: frozenset[PureWindowsPath] = frozenset()


def _code_hints(inventory, features):
    """파일 이름 또는 폴더 이름 전체가 일치하는 경로만 제안한다."""
    names = {name.casefold() for name in features}
    includes = tuple(PureWindowsPath(path) for path in inventory.includes)
    found = set()
    for entry in inventory.entries:
        if entry.root != "code" or entry.status != SourceStatus.AVAILABLE:
            continue
        path = PureWindowsPath(entry.path)
        for directory in reversed(path.parents):
            if directory.name.casefold() in names and any(directory.is_relative_to(base) for base in includes):
                found.add(directory.as_posix())
                break
        else:
            if path.stem.casefold() in names:
                found.add(path.as_posix())
    return tuple(sorted(found))


def document_choices(wiki, inventory, features):
    requested = set(features)
    if any(not name or name.strip() != name or not name.isprintable() for name in requested):
        raise Problem("invalid_feature", "기능 이름을 --choices에서 확인해 주세요.", 2)
    available = {PureWindowsPath(item.path): item.path for item in inventory.entries
                 if item.root == "wiki" and item.status == SourceStatus.AVAILABLE}
    entries, maps = registered_entries(wiki, allowed_maps=available)
    known = {item.scope for item in entries if item.scope != "common"}
    unknown = tuple(sorted(requested - known))
    context = related_requirements(entries, requested)
    grouped = {}
    excluded = {}
    missing = set()
    for item in entries:
        # 코드 쪽 README 등은 참고 자료다. WIKI 문서 선택으로 쓰기 대상에 넣지 않는다.
        if unknown or item.root != "wiki":
            continue
        relative = PureWindowsPath(item.path)
        shared = item.role == Role.REQUIREMENTS and item.scope in context
        if requested and item.scope != "common" and item.scope not in requested and not shared:
            if item.section:
                excluded.setdefault(relative, set()).add(item.section)
            continue
        if relative not in available or relative in maps or ".." in relative.parts:
            missing.add(relative)
            continue
        matches = grouped.setdefault(available[relative], set())
        matches.add(Reference(item.scope, item.role, item.section or "", item.context))
    documents = tuple(
        DocumentChoice(path, tuple(sorted(refs)), frozenset(excluded.get(PureWindowsPath(path), ())))
        for path, refs in sorted(grouped.items())
    )
    hints = _code_hints(inventory, requested) if requested else ()
    return Choices(tuple(sorted(known)), documents, hints, len(missing), unknown, frozenset(maps))


def select_documents(choices, paths):
    """목록의 순번 대신 사용자가 본 WIKI 상대 경로로 다시 대조한다."""
    if choices.unknown_features:
        raise Problem("unknown_feature", "미등록 기능이 있습니다. --choices에서 이름을 확인하거나 코드 경로를 지정하세요.", 3)
    requested = set()
    for value in paths:
        try:
            path = windows_path(value, relative=True)
            if ".." in path.parts:
                raise ValueError("parent path")
            requested.add(path)
        except ValueError as error:
            raise Problem("invalid_document_path", "--choices에 표시된 WIKI 상대 경로를 지정하세요.", 2) from error
    selected = tuple(item for item in choices.documents if PureWindowsPath(item.path) in requested)
    if len(selected) != len(requested):
        raise Problem("unknown_document", "현재 범위에서 확인할 수 없는 문서입니다. --choices로 목록을 다시 확인하세요.", 3)
    return selected


def checked_roles(documents, checks, features):
    """선택한 WIKI 원문의 확인 결과만 연결한다. 공통 역할을 개별 기능에 복사하지 않는다."""
    passed = {item.entry.path for item in checks.files
              if item.entry.root == "wiki" and item.observation is not None}
    roles = {name: set() for name in features}
    for document in documents:
        for ref in document.references:
            if features and ref.scope != "common" and ref.scope not in features:
                continue
            direct = roles.setdefault(ref.scope, set())
            if document.path in passed:
                direct.add(ref.role)
    return roles
