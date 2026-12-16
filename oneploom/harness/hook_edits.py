"""기존 hooks.json의 다른 값과 공백은 그대로 두고 설치 항목만 편집한다."""

import codecs
import json
import re


_SPACE = re.compile(r"\s*")
_SEPARATOR = re.compile(r"\s*:\s*")


def _members(text, start):
    """검증된 객체 또는 배열에서 각 항목의 키 시작, 값 시작, 끝 위치를 구한다."""
    decoder = json.JSONDecoder()
    position = start + 1
    members = {}
    while True:
        position = _SPACE.match(text, position).end()
        if text[position] in "]}":
            return members
        begin = position
        key = len(members)
        if text[start] == "{":
            key, position = decoder.raw_decode(text, position)
            position = _SEPARATOR.match(text, position).end()
        _, end = decoder.raw_decode(text, position)
        members[key] = begin, position, end
        position = _SPACE.match(text, end).end()
        if text[position] == ",":
            position += 1


def _change(text, path, value):
    """연결 한 건을 추가·교체·제거한다. 기존 배열의 순서와 인접 항목의 원문을 유지한다."""
    start = _SPACE.match(text).end()
    for key in path[:-1]:
        start = _members(text, start)[key][1]
    members = _members(text, start)
    key = path[-1]
    if value is None:
        keys = list(members)
        index = keys.index(key)
        begin, _, end = members[key]
        if index:
            begin = members[keys[index - 1]][2]
        elif len(keys) > 1:
            end = members[keys[1]][0]
        return text[:begin] + text[end:]

    prefix = ""
    if key in members:
        _, begin, end = members[key]
    else:
        begin = end = next(reversed(members.values()))[2] if members else start + 1
        if members:
            first = next(iter(members.values()))[0]
            prefix = "," + text[start + 1:first]
        if isinstance(key, str):
            prefix += json.dumps(key) + ": "
    return text[:begin] + prefix + json.dumps(value, ensure_ascii=False) + text[end:]


def edit(body, changes):
    """입력 순서대로 적용하고 원본의 UTF-8 표식을 유지한다."""
    text = body.decode("utf-8-sig")
    for path, value in changes:
        text = _change(text, path, value)
    return text.encode("utf-8-sig" if body.startswith(codecs.BOM_UTF8) else "utf-8")


def append(body, value, additions):
    if not additions:
        return body
    if body is None:
        groups = {event: [group] for event, group in additions.items()}
        return (json.dumps({"hooks": groups}, ensure_ascii=False, indent=2) + "\n").encode()
    changes = []
    if "hooks" not in value:
        changes.append((("hooks",), {event: [group] for event, group in additions.items()}))
    else:
        for event, group in additions.items():
            if event in value["hooks"]:
                changes.append((("hooks", event, len(value["hooks"][event])), group))
            else:
                changes.append((("hooks", event), [group]))
    return edit(body, changes)
