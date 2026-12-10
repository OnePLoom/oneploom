"""파일과 파이프의 JSON은 터미널 문자 설정과 관계없이 UTF-8로 읽는다."""

from pathlib import Path

from ..projects.config import parse_json


def read_json(source, stream):
    if source == "-":
        raw = getattr(stream, "buffer", stream).read()
    else:
        raw = Path(source).read_bytes()
    # StringIO처럼 이미 해석된 텍스트 입력도 지원하며 호출자의 스트림 설정은 바꾸지 않는다.
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return parse_json(text)
