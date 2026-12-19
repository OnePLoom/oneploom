"""선택한 현재 원문으로 요구사항 후보를 만들고 검토용 근거를 원래 위치에 연결한다."""

from dataclasses import dataclass, field
from pathlib import PureWindowsPath

from ..errors import Problem
from .documents import is_guidance
from .screening import suspect_text


# 원문과 후보 준비에 사용할 전체 메모리를 제한한다. 파일 하나의 검사와 모델별 요청은 별도로 제한한다.
MAX_INPUT_BYTES = 64 * 1024 * 1024


def object_schema(properties):
    return {"type": "object", "properties": properties, "additionalProperties": False,
            "required": list(properties)}


def source_lines(part):
    """인용 위치와 같은 CR, LF, CRLF 기준이다. 마지막 개행 뒤의 빈 줄은 세지 않는다."""
    text = part["text"]
    count = text.count("\n") + text.count("\r") - text.count("\r\n")
    count += bool(text) and not text.endswith(("\r", "\n"))
    return range(part["first"], part["first"] + count)


def current_source(entry, part, number):
    """로컬 점검과 전송 준비에 같은 원문·경로·줄 번호를 쓴다."""
    return {"source": number, "root": entry.root, "path": entry.path,
            **({"uncommitted": True} if entry.uncommitted else {}),
            "first": part.first,
            "references": [{"scope": ref.scope, "role": ref.role, "section": ref.section}
                           for ref in part.references],
            "text": part.text}


@dataclass
class Materials:
    sources: list = field(default_factory=list, repr=False)
    size: int = 0
    omitted: set = field(default_factory=set, repr=False)

    maps: frozenset[PureWindowsPath] = frozenset()

    def add(self, entry, part):
        if is_guidance(entry.path) or (entry.root == "wiki" and (
                entry.path.casefold() == "map.json" or PureWindowsPath(entry.path) in self.maps)):
            self.omitted.add((entry.root, entry.path))
            return
        if not part.text.strip():
            return
        self.size += len(part.text.encode("utf-8"))
        if self.size > MAX_INPUT_BYTES:
            raise Problem("split_required", "선택한 원문이 한 번에 준비할 크기를 넘었습니다. --scope로 범위를 나눠 주세요.", 3)
        self.sources.append(current_source(entry, part, len(self.sources) + 1))

    def source_ranges(self):
        """전송 동의와 결과 검토에 동일한 원문 구간을 표시한다."""
        for part in self.sources:
            last = source_lines(part).stop - 1
            yield {"root": part["root"], "path": part["path"], "first": part["first"], "last": last,
                   **({"uncommitted": True} if part.get("uncommitted") else {})}

    def require_code(self):
        if not any(s["root"] == "code" and s["text"].strip() for s in self.sources):
            raise Problem("code_required", "지침과 서식을 제외하면 현재 코드 근거가 없습니다. --scope를 확인하세요.", 3)


def valid_statement(text):
    """분석 문장과 사용자 보완에 같은 한 줄·민감 정보 기준을 적용한다."""
    return isinstance(text, str) and bool(text.strip()) and text.isprintable() and not suspect_text(text)
