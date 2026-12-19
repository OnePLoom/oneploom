"""복원에 이미 허용된 Markdown과 파일 목록만으로 본문의 상대 링크를 대조한다."""

import io
import posixpath
import re
from urllib.parse import unquote

from .documents import MARKDOWN_SUFFIXES
from .sections import headings, markdown_lines
from .sources import SourceStatus


# 문단 안에서 이어 쓴 링크와 참조 정의를 읽는다. 코드 예시와 이미지는 대상이 아니다.
# 대괄호 쌍은 이름 안에 올 수 있다. 그 안에 별도의 링크가 시작되면 안쪽 링크를 읽는다.
_LABEL = r"\[((?:[^\[\]\\]|\\.|\[[^\[\]]*\](?!\())*+)\]"
_LINK = re.compile(
    rf"""(?<![\\!]){_LABEL}(?:\(\s*(?:<([^<>\n]+)>|((?:[^\s()\\<>]|\\.|\([^()\n]*\))++))"""
    rf"""(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)|{_LABEL}|(?![:\[(]))""")
# CommonMark 참조 정의의 이름은 여러 줄에 걸칠 수 있고 주소 앞에는 줄바꿈 하나가 올 수 있다.
_DEFINITION = re.compile(
    r"^ {0,3}\[((?:[^\[\]\\\n]|\\.|\n(?![ \t]*\n)){1,999})\]:[ \t]*(?:\n[ \t]*)?(?:<([^<>\n]+)>|(\S+))", re.M,
)
_EXAMPLE = re.compile(r"<!--.*?(?:-->|$)|(?<!`)(`++)(?!`).*?(?<!`)\1(?!`)")
_EXTERNAL = re.compile(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*:|/)")


def _label(text):
    return " ".join(text.split()).casefold()


def _destinations(parts):
    visible = []
    definitions = {}
    for first, body in parts:
        if "]" not in body:
            continue
        text = "\n".join(_EXAMPLE.sub("", line) for line in markdown_lines(body, include_lists=True))
        for ref in _DEFINITION.finditer(text):
            definitions.setdefault(_label(ref[1]), ref[2] or ref[3])
        visible.append((first, text))
    for line, text in visible:
        start = 0
        for match in _LINK.finditer(text):
            if "\n\n" in match[0]:
                continue
            url = match[2] or match[3] or definitions.get(_label(match[4] or match[1]))
            if url and not _EXTERNAL.match(url):
                line += text.count("\n", start, match.start())
                start = match.start()
                yield line, url


def _anchors(parts):
    """선택한 원문 제목과 일반적인 제목 링크를 확인한다. 같은 제목은 등장 순서로 구분한다."""
    found, used, counts = set(), set(), {}
    for _, body in parts:
        for _, level, title in headings(body):
            if not level:
                continue
            found.add(title)
            label = _LINK.sub(r"\1", title)
            label = re.sub(r"(?<!\w)_+([^_]+)_+(?!\w)", r"\1", label).strip("`")
            found.add(label)
            base = re.sub(r"[^\w -]", "", label.lower()).replace(" ", "-")
            slug = base
            while slug in used:
                counts[base] = counts.get(base, 0) + 1
                slug = f"{base}-{counts[base]}"
            used.add(slug)
    return found | used


def _references(path, parts):
    for number, url in _destinations(parts):
        raw, _, fragment = url.partition("#")
        relative = unquote(raw.partition("?")[0])
        if relative and not relative.lower().endswith(MARKDOWN_SUFFIXES):
            continue
        relative = re.sub(r"\\([()])", r"\1", relative)
        target = posixpath.normpath(posixpath.join(posixpath.dirname(path), relative)) if relative else path
        yield number, target, unquote(fragment)


def unverified_links(sources, edits, inventory):
    """같은 변경안의 새 파일도 대상으로 삼되, 링크를 입력 삼아 파일을 열거나 경로를 출력하지 않는다."""
    excerpts = {}
    for source in sources:
        if source["root"] == "wiki" and source["path"].lower().endswith(MARKDOWN_SUFFIXES):
            excerpts.setdefault(source["path"], {})[source["first"] - 1] = (source["text"], source["text"])
    for path, changes in edits.items():
        for offset, before, after in changes:
            excerpts.setdefault(path, {})[offset] = (before, after)
    documents = {}
    for path, excerpts_by_line in excerpts.items():
        parts, shift = [], 0
        for offset, (before, after) in sorted(excerpts_by_line.items()):
            parts.append((offset + shift + 1, after))
            if before != after:
                shift += sum(1 for _ in io.StringIO(after, newline=None)) - sum(1 for _ in io.StringIO(before, newline=None))
        documents[path.replace("\\", "/")] = parts

    available = {e.path.replace("\\", "/") for e in inventory
                 if e.root == "wiki" and e.status == SourceStatus.AVAILABLE} | documents.keys()
    anchors, pending = {}, []
    for path, parts in documents.items():
        for line, target, fragment in _references(path, parts):
            if target not in available:
                reason = "path"
            elif fragment:
                if target not in anchors:
                    anchors[target] = _anchors(documents.get(target, ()))
                if fragment in anchors[target]:
                    continue
                reason = "heading"
            else:
                continue
            item = {"path": path, "line": line, "reason": reason}
            if not pending or pending[-1] != item:
                pending.append(item)
    return pending
