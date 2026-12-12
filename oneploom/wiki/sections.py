"""위치표의 Markdown 제목을 원문 줄에 연결한다. 원문이나 렌더링한 HTML은 보관하지 않는다."""

from dataclasses import dataclass
import io
from pathlib import PureWindowsPath
import re

from .screening import Finding


@dataclass(frozen=True)
class SectionCheck:
    count: int
    ranges: tuple[tuple[int, int], ...] = ()
    finding: Finding | None = None
    candidates: tuple[int, ...] = ()


_ATX = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*))?")
_UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
# 본문 바로 아래 단독 '-'는 Setext 밑줄이다.
_LIST = re.compile(r" {0,3}(?:[-+*]|\d{1,9}[.)])[ \t](?=[ \t]*\S)")
_BLOCK = re.compile(r" {0,3}(?:>|(?:[-*_][ \t]*){3,}$)")
_RAW = re.compile(r" {0,3}<(pre|script|style|textarea)(?:\s|>|$)", re.I)
_FRONT_END = re.compile(r"^(?:---|\.\.\.)[ \t]*\r?$", re.M)


def _markdown_lines(text):
    """문서 앞의 메타데이터와 예제는 빈 줄로 취급해 원문 줄 번호를 보존한다."""
    close = None
    list_indent = 0
    for number, raw in enumerate(io.StringIO(text, newline=None), 1):
        line = raw.removesuffix("\n")
        if list_indent and line.strip() and not line.expandtabs(4).startswith(" " * list_indent):
            list_indent = 0
        if close:
            if close.search(line):
                close = None
        elif list_indent:
            yield ""
            continue
        elif item := _LIST.match(line):
            list_indent = item.end()
        elif number == 1 and line.rstrip() == "---" and _FRONT_END.search(text, len(raw)):
            close = _FRONT_END
        elif re.match(r" {0,3}<!--", line):
            if "-->" not in line:
                close = re.compile("-->")
        elif tag := _RAW.match(line):
            end_tag = re.compile(fr"</{tag[1]}>", re.I)
            if not end_tag.search(line):
                close = end_tag
        elif block := _FENCE.fullmatch(line):
            marker, info = block.groups()
            if marker[0] == "`" and "`" in info:
                yield line
                continue
            close = re.compile(rf"^ {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*$")
        else:
            yield line
            continue
        yield ""


def _headings(text):
    """최상위 ATX와 Setext를 읽는다. 마지막에는 실제 마지막 줄 다음의 경계를 보낸다."""
    paragraph = []
    number = 0
    for number, line in enumerate(_markdown_lines(text), 1):
        heading = _ATX.fullmatch(line)
        if heading:
            paragraph.clear()
            title = (heading[2] or "").strip(" \t")
            prefix = title.rstrip("#")
            if not prefix or prefix.endswith((" ", "\t")):
                title = prefix.rstrip(" \t")
            yield number, len(heading[1]), title
            continue
        underline = _UNDERLINE.fullmatch(line)
        if paragraph and underline:
            level = 1 if underline[1][0] == "=" else 2
            yield number - len(paragraph), level, " ".join(paragraph)
            paragraph.clear()
            continue
        if not line.strip() or _BLOCK.match(line):
            paragraph.clear()
        elif paragraph or not line.startswith(("    ", "\t")):
            paragraph.append(line.strip(" \t"))
    yield number + 1, 0, None


def _has_content(text, ranges):
    lines = enumerate(io.StringIO(text, newline=None), 1)
    for start, end in ranges:
        for number, line in lines:
            if number >= start and line.strip():
                return True
            if number == end:
                break
    return False


def check_sections(document, body):
    """같은 절의 여러 역할은 한 번만 센다. 미해결 제목이 있으면 부분 범위를 반환하지 않는다."""
    wanted = {reference.section for reference in document.references if reference.section}
    if not wanted and not document.excluded_sections:
        return None
    if PureWindowsPath(document.path).suffix.casefold() not in (".md", ".markdown"):
        return SectionCheck(0, finding=Finding.SECTION_FORMAT)
    found = {}
    stack = []
    # 파일 전체를 가리키더라도 다른 기능의 절과 그 하위 내용은 건너뛴다.
    include_file = any(not ref.section for ref in document.references)
    start = 1 if include_file else None
    ranges = []
    text = body.decode("utf-8-sig")
    for line, level, title in _headings(text):
        while stack and stack[-1][0] >= level:
            stack.pop()
        include = level > 0 and (stack[-1][1] if stack else include_file)
        if title in wanted or title in document.excluded_sections:
            if title in found:
                return SectionCheck(0, finding=Finding.SECTION_DUPLICATE, candidates=(found[title], line))
            found[title] = line
            include = title in wanted

        if start is None and include:
            start = line
        elif start is not None and not include:
            if start < line:
                ranges.append((start, line - 1))
            start = None
        stack.append((level, include))
    # 제외할 제목을 잃은 경우에도 선택한 상위 절을 그대로 넘기면 안 된다.
    if len(found) != len(wanted | document.excluded_sections):
        return SectionCheck(0, finding=Finding.SECTION_MISSING)
    if not wanted and not _has_content(text, ranges):
        return SectionCheck(0, finding=Finding.SECTION_EMPTY)
    return SectionCheck(len(wanted), tuple(ranges))
