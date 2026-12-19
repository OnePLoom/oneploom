"""큰 분석의 원문 분할. 경로나 이전 응답으로 선택 범위를 확대하지 않는다."""

from itertools import chain
import json

from ..errors import Problem
from . import citations, configuration


# 모델의 문맥 크기로 간주하지 않는다. 원문 외에 지시, 출력, 근거 좌표를 위한 여유를 둔다.
SOURCE_BYTES = 96 * 1024
SOURCE_COUNT = 48
PROMPT_BYTES = 160 * 1024


def _large():
    return Problem("split_required", "한 줄 또는 근거 목록이 분석 한도를 넘었습니다. "
                   "원문을 자르지 않았습니다. 긴 생성 파일을 제외하거나 --scope로 범위를 좁히세요.", 3)


def _size(source):
    size = len(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode()) + 1
    # 분할이 이미 필요한 큰 원문은 조각을 나눌 때만 번호를 센다.
    if size <= SOURCE_BYTES:
        size += sum(len(prefix) for prefix, _ in citations.numbered_lines(source))
    return size


def _segments(source, capacity):
    if _size(source) <= capacity:
        yield source
        return
    # 한 줄을 자르면 원문 인용을 확인할 수 없다. 줄바꿈과 첫 줄 번호를 그대로 유지한다.
    budget = capacity - _size(dict(source, text="")) - 16
    first, size, lines = source["first"], 0, []
    for prefix, line in citations.numbered_lines(source):
        cost = len(prefix) + len(json.dumps(line, ensure_ascii=False).encode()) - 2
        if lines and size + cost > budget:
            yield dict(source, text="".join(lines), first=first)
            first, size, lines = first + len(lines), 0, []
        if cost > budget:
            # 공통 자료를 빼면 들어가는 줄은 원문 그대로 별도 묶음에서 처리한다.
            single = dict(source, text=line, first=first)
            if _size(single) > SOURCE_BYTES:
                raise _large()
            yield single
            first += 1
            continue
        size += cost
        lines.append(line)
    if lines:
        yield dict(source, text="".join(lines), first=first)


def fits_lines(source):
    """다른 자료까지 중단하지 않도록, 긴 자료는 실제 전송과 같은 줄 경계로 먼저 확인한다."""
    # 짧은 원문은 JSON에서 모든 문자가 \uXXXX로 확장돼도 한 줄이 한도보다 작다.
    if _size(dict(source, text="")) + 16 + 6 * len(source["text"]) <= SOURCE_BYTES:
        return True
    try:
        return all(_size(part) <= SOURCE_BYTES for part in _segments(source, SOURCE_BYTES))
    except Problem as error:
        if error.reason != "split_required":
            raise
        return False


def partition(sources):
    """같은 경로와 설정 사용처를 가깝게 놓고, 짧은 공통 문서는 남는 공간에서만 함께 본다."""
    sizes = {s["source"]: _size(s) for s in sources}
    if len(sources) <= SOURCE_COUNT and sum(sizes.values()) <= SOURCE_BYTES:
        return [sources]
    links = configuration.connections(sources)
    by_number = {s["source"]: s for s in sources}
    common = [s for s in sources if s["root"] == "wiki" and any(
        ref["role"] == "requirements" or ref["scope"] == "common" for ref in s["references"])]
    if len(common) > SOURCE_COUNT // 4 or sum(sizes[s["source"]] for s in common) > SOURCE_BYTES // 4:
        common = []
    shared = {s["source"] for s in common}
    remaining = set(by_number) - shared
    ordered = []
    for number, source in by_number.items():
        if number in remaining:
            # 처음 고른 자료와 직접 연결된 키만 본다. 두 키를 함께 쓰는 파일도 한 번만 보낸다.
            remaining.remove(number)
            ordered.append(source)
            group = remaining.intersection(chain.from_iterable(links.get(number, ())))
            ordered.extend(by_number[n] for n in sorted(group))
            remaining.difference_update(group)
    batches, group = [], []
    included_common = False
    reserve = sum(sizes[n] for n in shared)
    size = reserve
    for source in ordered:
        for part in _segments(source, SOURCE_BYTES - reserve):
            cost = _size(part)
            if group and (size + cost > SOURCE_BYTES or len(group) + len(common) >= SOURCE_COUNT
                          or group[-1]["source"] == part["source"]):
                batches.append(group + common)
                included_common = True
                group, size = [], reserve
            if cost + reserve > SOURCE_BYTES:
                batches.append([part])
                continue
            group.append(part)
            size += cost
    if group:
        batches.append(group + common)
    elif common and not included_common:
        batches.append(common)
    return batches
