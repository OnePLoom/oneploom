"""첫 요구사항과 함께 공개할 위치표 한 항목을 구성한다. 모델이 경로나 JSON을 정하지 않는다."""

import json
from pathlib import PureWindowsPath

from ..errors import Problem
from ..projects.config import parse_json
from .documents import MARKDOWN_SUFFIXES, is_guidance
from .mapping import Role, registered_entries
from .screening import check_content
from .selection import DocumentChoice, Reference
from .sources import SourceStatus, check_wiki_destinations


MAP_PATH = "map.json"
MAP_CHANGE = "requirements-map"
REQUIREMENTS_PATH = "REQUIREMENTS.md"
HEADING = "# 요구사항\n"
REFERENCE = Reference("common", Role.REQUIREMENTS, "")
FIRST_DOCUMENT = DocumentChoice(REQUIREMENTS_PATH, (REFERENCE,))


def binding():
    return {"role": REFERENCE.role.value, "scope": REFERENCE.scope, "root": "wiki", "path": FIRST_DOCUMENT.path}


def _conflict():
    return Problem("registration_unclear", "기존 문서 또는 위치표와 새 요구사항의 소유 위치를 확인하세요. "
                   "기존 요구사항이 있다면 map.json에 해당 문서를 연결하고 --choices로 다시 확인하세요.", 3)


def _insert_entry(text, data):
    """상위 entries 배열의 끝만 찾는다. 키 순서, 이스케이프, 들여쓰기와 줄바꿈을 유지한다."""
    entry = json.dumps(binding(), ensure_ascii=False)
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
            return text[:boundary] + prefix + entry + text[boundary:]
        pos = end
    raise ValueError


def registered_content(before):
    """기존 목록의 다른 연결을 유지하며 정해진 연결 하나만 추가한다."""
    if before is None:
        return (json.dumps({"entries": [binding()]}, indent=2) + "\n").encode()
    try:
        text = before.decode("utf-8-sig")
        data = parse_json(text)
        if (not isinstance(data, dict) or not data or data.keys() - {"maps", "entries"}
                or not isinstance(data.get("maps", []), list)
                or not isinstance(data.get("entries", []), list)
                or any(not isinstance(item, dict) or item.get("role") == Role.REQUIREMENTS
                       for item in data.get("entries", []))):
            raise ValueError
        updated = _insert_entry(text, data)
        expected = {**data, "entries": [*data.get("entries", []), binding()]}
        body = updated.encode("utf-8-sig" if before.startswith(b"\xef\xbb\xbf") else "utf-8")
        if parse_json(updated) != expected or check_content(body):
            raise ValueError
        return body
    except (ValueError, RecursionError, IndexError, TypeError) as error:
        raise _conflict() from error


def check_first_document(root, wiki, inventory, scope, *, resuming=False):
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
                if resuming and (entry.root, entry.scope, entry.path, entry.section, entry.source) == (
                        "wiki", REFERENCE.scope, REQUIREMENTS_PATH, None, MAP_PATH):
                    continue
                raise _conflict()
            if entry.root == "wiki":
                path = PureWindowsPath(entry.path)
                if path == document or path not in available:
                    raise _conflict()
                registered.add(path)
    for path in available - registered - {document}:
        if path.suffix.casefold() in MARKDOWN_SUFFIXES and not is_guidance(path):
            raise _conflict()
