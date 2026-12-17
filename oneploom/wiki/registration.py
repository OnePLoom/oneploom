"""문서와 함께 승인한 위치 연결만 추가한다. 모델이 경로나 JSON을 정하지 않는다."""

import json
from pathlib import PureWindowsPath

from ..errors import Problem
from ..projects.config import parse_json
from .documents import MARKDOWN_SUFFIXES, is_guidance
from .features import valid_name
from .mapping import Role, registered_entries
from .screening import check_content
from .selection import DocumentChoice, Reference
from .sources import SourceStatus, check_wiki_destinations


MAP_PATH = "map.json"
MAP_CHANGE = "requirements-map"
REQUIREMENTS_PATH = "REQUIREMENTS.md"
HEADING = "# 요구사항\n"
FEATURE_REQUIREMENTS = "요구사항"
FEATURE_DETAILS = "구현과 검증"
REFERENCE = Reference("common", Role.REQUIREMENTS, "")
FIRST_DOCUMENT = DocumentChoice(REQUIREMENTS_PATH, (REFERENCE,))


def binding():
    return {"role": REFERENCE.role.value, "scope": REFERENCE.scope, "root": "wiki", "path": FIRST_DOCUMENT.path}


def feature_requirement(scope, parent=""):
    """분류 이름만 받아 문서 주소를 정한다. 상위의 공유 조건과 쓰기 대상은 다르다."""
    if not valid_name(scope) or (parent != "" and (not valid_name(parent) or scope == parent)):
        raise _conflict()
    folder = PureWindowsPath("features", parent, scope)
    # 도구 지침과 같은 파일명은 기존 파일이 없어도 복원과 조회에서 제외된다.
    page = folder.with_suffix(".md")
    path = page if parent and not is_guidance(page) else folder / "README.md"
    entry = {"role": Role.REQUIREMENTS.value, "scope": scope, "root": "wiki",
             "path": path.as_posix(), "section": FEATURE_REQUIREMENTS}
    if parent:
        entry["context"] = [parent]
    return entry


def _conflict():
    return Problem("registration_unclear", "기존 문서 또는 위치표와 새 요구사항의 소유 위치를 확인하세요. "
                   "기존 요구사항이 있다면 map.json에 해당 문서를 연결하고 --choices로 다시 확인하세요.", 3)


def _insert_entry(text, data, entries):
    """상위 entries 배열의 끝만 찾는다. 키 순서, 이스케이프, 들여쓰기와 줄바꿈을 유지한다."""
    items = [json.dumps(item, ensure_ascii=False) for item in entries]
    entry = ", ".join(items)
    if "entries" not in data:
        boundary = len(text[:text.rindex("}")].rstrip())
        return text[:boundary] + ', "entries": [' + entry + ']' + text[boundary:]
    decoder = json.JSONDecoder()
    pos = text.index("{") + 1
    for _ in data:
        name, pos = decoder.raw_decode(text, text.index('"', pos))
        pos = text.index(":", pos) + 1
        while text[pos].isspace():
            pos += 1
        value, end = decoder.raw_decode(text, pos)
        if name == "entries":
            if not isinstance(value, list):
                raise ValueError
            boundary = len(text[:end - 1].rstrip())
            prefix = ", " if value else ""
            if value and "\n" in text[pos:end]:
                inside = text[pos + 1:end - 1]
                indent = inside[:len(inside) - len(inside.lstrip())]
                if "\n" in indent:
                    prefix = "," + indent
            return text[:boundary] + prefix + (prefix or ", ").join(items) + text[boundary:]
        pos = end
    raise ValueError


def _check_parents(entries, existing=()):
    for entry in entries:
        if "context" not in entry:
            continue
        parents = entry["context"]
        if (not isinstance(parents, list) or len(parents) != 1
                or entry != feature_requirement(entry["scope"], parents[0])):
            raise _conflict()
        owner = feature_requirement(parents[0])
        if owner not in entries and owner not in existing:
            raise _conflict()


def registered_content(before, entries=None):
    """이전 항목의 순서와 원문을 유지한다. 기존 소유 위치를 덮어쓰지 않는다."""
    entries = [binding()] if entries is None else entries
    keys = {(e["scope"], e["role"]) for e in entries}
    if not entries or len(keys) != len(entries):
        raise _conflict()
    # DB가 키를 정렬해 저장하더라도 미리 본 바이트와 같은 순서로 직렬화한다.
    entries = [{key: entry[key] for key in ("role", "scope", "root", "path", "section", "context") if key in entry}
               for entry in entries]
    if before is None:
        _check_parents(entries)
        body = (json.dumps({"entries": entries}, indent=2, ensure_ascii=False) + "\n").encode()
        if check_content(body):
            raise _conflict()
        return body
    try:
        text = before.decode("utf-8-sig")
        data = parse_json(text)
        if (not isinstance(data, dict) or not data or data.keys() - {"maps", "entries"}
                or not isinstance(data.get("maps", []), list)
                or not isinstance(data.get("entries", []), list)
                or any(not isinstance(item, dict) or (item.get("scope"), item.get("role")) in keys
                       or item.get("role") == Role.REQUIREMENTS and binding() in entries
                       for item in data.get("entries", []))):
            raise ValueError
        _check_parents(entries, data.get("entries", ()))
        updated = _insert_entry(text, data, entries)
        expected = {**data, "entries": [*data.get("entries", []), *entries]}
        body = updated.encode("utf-8-sig" if before.startswith(b"\xef\xbb\xbf") else "utf-8")
        if parse_json(updated) != expected or check_content(body):
            raise ValueError
        return body
    except (ValueError, RecursionError, IndexError, TypeError) as error:
        raise _conflict() from error


def check_first_document(root, wiki, inventory, scope, *, resuming=False, created=()):
    """기능·문서 선택을 공통 요구로 넓히거나 등록되지 않은 기존 원본을 건너뛰지 않는다."""
    if scope.features or scope.documents:
        raise _conflict()
    check_wiki_destinations(root, wiki, inventory, (REQUIREMENTS_PATH, MAP_PATH))
    files = {PureWindowsPath(e.path): e for e in inventory.entries if e.root == "wiki"}
    available = {path for path, entry in files.items() if entry.status == SourceStatus.AVAILABLE}
    document, index = PureWindowsPath(REQUIREMENTS_PATH), PureWindowsPath(MAP_PATH)
    if (any(path in files and path not in available for path in (document, index))
            or (document in files and not resuming) or (root / REQUIREMENTS_PATH).exists()
            or any(e.root == "code" and PureWindowsPath(e.path).name.casefold() == REQUIREMENTS_PATH.casefold()
                   for e in inventory.entries)):
        raise _conflict()
    registered = set()
    if index in available and files[index].size:
        entries, _ = registered_entries(wiki, allowed_maps=available)
        for entry in entries:
            if entry.role == Role.REQUIREMENTS:
                if (resuming and entry.root == "wiki" and PureWindowsPath(entry.path) in created
                        and entry.source == MAP_PATH and entry.section == FEATURE_REQUIREMENTS
                        and len(entry.context) <= 1
                        and entry.path == feature_requirement(entry.scope, *entry.context)["path"]):
                    continue
                if resuming and (entry.root, entry.scope, entry.path, entry.section, entry.source) == (
                        "wiki", REFERENCE.scope, REQUIREMENTS_PATH, None, MAP_PATH):
                    continue
                raise _conflict()
            if entry.root == "wiki":
                path = PureWindowsPath(entry.path)
                if path == document or path not in available:
                    raise _conflict()
                registered.add(path)
    for path in available - registered - {document} - set(created):
        if path.suffix.casefold() in MARKDOWN_SUFFIXES and not is_guidance(path):
            raise _conflict()
