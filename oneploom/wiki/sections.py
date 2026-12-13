"""위치표의 Markdown 제목을 원문 줄에 연결한다. 원문이나 렌더링한 HTML은 보관하지 않는다."""

from dataclasses import dataclass, field
import io
from pathlib import PureWindowsPath
import re

from .documents import MARKDOWN_SUFFIXES
from .screening import Finding
from .selection import Reference


@dataclass(frozen=True)
class SectionSpan:
    first: int
    last: int
    references: tuple[Reference, ...]


@dataclass(frozen=True)
class SectionCheck:
    count: int
    spans: tuple[SectionSpan, ...] = ()
    finding: Finding | None = None
    candidates: tuple[int, ...] = ()

    @property
    def ranges(self):
        """화면에서는 참조가 바뀌어도 빈틈없이 이어지는 줄을 묶어 표시한다."""
        ranges = []
        for span in self.spans:
            if ranges and ranges[-1][1] + 1 == span.first:
                ranges[-1] = (ranges[-1][0], span.last)
            else:
                ranges.append((span.first, span.last))
        return tuple(ranges)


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


def _excerpts(text, spans):
    """제목 대조와 같은 개행 기준을 사용하고 원래 줄 끝을 보존한다."""
    lines = io.StringIO(text, newline="")
    number = 0
    for span in spans:
        while number + 1 < span.first:
            next(lines)
            number += 1
        start = lines.tell()
        while number < span.last:
            next(lines)
            number += 1
        yield span, text[start:lines.tell()]


def insertion_point(text, title):
    """대상 제목 아래의 첫 하위 절 또는 다음 제목 앞. 다른 절 안에 문장을 붙이지 않는다."""
    headings = list(_headings(text))
    if not title:
        if len(headings) == 1:
            return _open_end(text)
        if headings[0][1] != 1 or any(level == 1 for _, level, _ in headings[1:]):
            return None
        title = headings[0][2]
    matches = [i for i, (_, _, name) in enumerate(headings) if name == title]
    if len(matches) != 1:
        return None
    following = headings[matches[0] + 1][0]
    lines = io.StringIO(text, newline="")
    for _ in range(following - 1):
        next(lines)
    return lines.tell() if lines.tell() < len(text) else _open_end(text)


def _open_end(text):
    # 닫히지 않은 코드 블록이나 주석 안에 기대 동작이 숨는 것을 막는다.
    probe = text + "\n\n# end"
    number = sum(1 for _ in io.StringIO(probe, newline=None))
    return len(text) if (number, 1, "end") in _headings(probe) else None


def plain_sentences(text, numbers):
    """원문 대조에 쓸 일반 문장과 위치만 반환한다. 서식과 예제 안은 자동 교체하지 않는다."""
    if not numbers:
        return
    headings = {n for n, _, _ in _headings(text)}
    offset = 0
    for number, (line, raw) in enumerate(zip(_markdown_lines(text), io.StringIO(text, newline="")), 1):
        start = offset
        offset += len(raw)
        if (number not in numbers or number in headings or not line or not line[0].isalnum()
                or any(ch in line for ch in "`<>[]|*_\\~")):
            continue
        for sentence in re.split(r"(?<=[.!?。！？])\s+", line):
            if value := sentence.strip():
                position = text.index(value, start, offset)
                yield number, position, value
                start = position + len(value)


def check_sections(document, body):
    """같은 절의 여러 역할은 한 번만 센다. 미해결 제목이 있으면 부분 범위를 반환하지 않는다."""
    by_title = {}
    for reference in document.references:
        by_title.setdefault(reference.section, []).append(reference)
    whole = tuple(by_title.pop("", ()))
    wanted = set(by_title)
    if not wanted and not document.excluded_sections:
        return None
    if PureWindowsPath(document.path).suffix.casefold() not in MARKDOWN_SUFFIXES:
        return SectionCheck(0, finding=Finding.SECTION_FORMAT)
    found = {}
    stack = []
    # 파일 전체를 가리키더라도 다른 기능의 절과 그 하위 내용은 건너뛴다.
    active = whole
    start = 1
    spans = []
    text = body.decode("utf-8-sig")
    for line, level, title in _headings(text):
        while stack and stack[-1][0] >= level:
            stack.pop()
        refs = stack[-1][1] if stack else whole
        if not level:
            refs = ()
        if title in wanted or title in document.excluded_sections:
            if title in found:
                return SectionCheck(0, finding=Finding.SECTION_DUPLICATE, candidates=(found[title], line))
            found[title] = line
            refs = refs + tuple(by_title[title]) if title in wanted else ()
        # 상위 절의 참조를 상속하되 제외된 하위 절에서는 끊는다.
        if refs != active:
            if active and start < line:
                spans.append(SectionSpan(start, line - 1, active))
            active, start = refs, line
        stack.append((level, refs))
    # 제외할 제목을 잃은 경우에도 선택한 상위 절을 그대로 넘기면 안 된다.
    if len(found) != len(wanted | document.excluded_sections):
        return SectionCheck(0, finding=Finding.SECTION_MISSING)
    if not wanted and not any(part.strip() for _, part in _excerpts(text, spans)):
        return SectionCheck(0, finding=Finding.SECTION_EMPTY)
    return SectionCheck(len(wanted), tuple(spans))


@dataclass(frozen=True)
class Excerpt:
    first: int
    references: tuple[Reference, ...]
    text: str = field(repr=False)


def selected_excerpts(body, document, sections):
    """점검한 현재 파일에서 선택한 원문만 순서대로 만든다. 생략한 절 양쪽의 줄을 붙이지 않는다."""
    text = body.decode("utf-8-sig")
    if sections is None:
        if document and (document.excluded_sections or any(ref.section for ref in document.references)):
            raise ValueError("section check required")
        if text:
            yield Excerpt(1, document.references if document else (), text)
    elif not sections.finding:
        for span, part in _excerpts(text, sections.spans):
            yield Excerpt(span.first, span.references, part)
