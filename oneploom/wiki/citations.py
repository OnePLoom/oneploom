"""복원 모델에만 원문 줄 번호를 표시한다. 인용 검사와 저장에는 번호를 붙이기 전 본문을 쓴다."""

import re


GUIDANCE = """각 자료의 text에서 비어 있지 않은 줄은 '원문 줄 번호|원문' 형식입니다.
근거의 source는 자료 번호, line은 첫 | 왼쪽의 숫자입니다. 줄을 다시 세지 마세요.
"""


def numbered_lines(source):
    """빈 줄도 원래 위치를 차지한다. CRLF는 한 줄바꿈으로 센다."""
    lines = re.finditer(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+", source["text"])
    for number, match in enumerate(lines, source["first"]):
        line = match[0]
        yield (f"{number}|" if line.strip() else ""), line


def numbered_sources(sources):
    """한 자료의 발췌문은 출처를 한 번만 싣는다. 건너뛴 줄에 새 번호를 매기지 않는다."""
    records, fragments = {}, {}
    for source in sources:
        number = source["source"]
        if number not in records:
            records[number] = source
            fragments[number] = []
        fragments[number].extend(prefix + line for prefix, line in numbered_lines(source))
    return [dict(source, text="".join(fragments[number])) for number, source in records.items()]
