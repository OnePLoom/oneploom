"""파일과 파이프의 JSON은 터미널 문자 설정과 관계없이 UTF-8로 읽는다."""

from pathlib import Path

from ..errors import Problem
from ..projects.config import parse_json


def read_json(source, stream):
    if source == "-":
        raw = getattr(stream, "buffer", stream).read()
    else:
        raw = Path(source).read_bytes()
    # StringIO처럼 이미 해석된 텍스트 입력도 지원하며 호출자의 스트림 설정은 바꾸지 않는다.
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return parse_json(text)


def harness_approval(source, stream, expected, *, operation, review_instructions=False):
    """변경 종류에 맞는 계획 참조, 실행 종료와 실제 응답을 같은 형식으로 검증한다."""
    try:
        data = read_json(source, stream)
        if not isinstance(data, dict):
            raise ValueError
        reviewed = data.pop("instructions_reviewed", None) if review_instructions else None
        if (set(data) != {"plan_ref", "decision", "sessions_closed", "evidence"}
                or data["decision"] not in ("approved", "cancelled")):
            raise ValueError
        if data["plan_ref"] != expected:
            raise Problem(f"invalid_{operation}_input", f"검토한 계획과 현재 선택이 다릅니다. {operation} --check로 "
                          "파일과 변경 범위를 다시 확인한 뒤 새 plan_ref를 사용하세요.", 2)
        if data["decision"] == "cancelled":
            return None
        if review_instructions and reviewed is not True:
            raise Problem("update_review_required", "팀 지침과 새 필수 동작을 대조하고 갱신에 동의한 경우에만 "
                          "instructions_reviewed를 true로 전달하세요.", 3)
        evidence = data["evidence"]
        if (data["sessions_closed"] is not True or not isinstance(evidence, dict)
                or set(evidence) != {"channel", "response"} or evidence["channel"] not in ("agent", "terminal")
                or not isinstance(evidence["response"], str)
                or evidence["response"].strip().casefold() not in ("y", "yes", "승인")):
            raise ValueError
        return evidence
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise Problem(f"invalid_{operation}_input", "이 선택의 plan_ref와 decision, 실행 종료 확인 sessions_closed, "
                      "실제 응답 evidence(channel, response)를 확인하세요. 승인은 y, yes 또는 승인을 사용하세요.", 2) from error
