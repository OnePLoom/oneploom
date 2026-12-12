"""같은 요구사항 검토를 터미널에서는 한 번에 작성하고 대화에서는 구조화된 입력으로 받는다."""

from dataclasses import replace

from ..errors import Problem
from ..projects.config import parse_json
from ..wiki.feedback import Decision, invalid_feedback, review_changed
from ..wiki.screening import MAX_INPUT_BYTES


_LABELS = {Decision.PENDING: "미검토", Decision.CONFIRMED: "확인", Decision.CORRECTED: "정정",
           Decision.DEFERRED: "보류", Decision.ADDED: "추가"}


def print_answers(summary):
    counts = summary["counts"]
    print("검토 의견 · " + " · ".join(f"{label} {counts[key]}건" for key, label in _LABELS.items()))
    for answer in summary["answers"]:
        note = f" · {answer['text']}" if answer["text"] else ""
        print(f"  {answer['item']}. {_LABELS[answer['decision']]}{note}")


def read_response(stream, before, items):
    if stream.isatty():
        raise Problem("feedback_input_required", "대화의 검토 응답은 UTF-8 표준 입력으로 보내세요. "
                      "터미널에서 직접 작성하려면 --review --edit를 사용하세요.", 2)
    raw = getattr(stream, "buffer", stream).read(MAX_INPUT_BYTES + 1)
    try:
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        if len(text.encode("utf-8")) > MAX_INPUT_BYTES:
            raise invalid_feedback()
        request = parse_json(text)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise invalid_feedback() from error
    if (not isinstance(request, dict) or set(request) - {"review_ref", "changes", "confirm_remaining"}
            or not isinstance(request.get("review_ref"), str)):
        raise invalid_feedback()
    if request["review_ref"] != before.reference:
        raise review_changed()
    return before.apply(items, request.get("changes", []), request.get("confirm_remaining", False))


def _parse_line(line):
    command, _, arguments = line.partition(" ")
    arguments = arguments.strip()
    if command == "추가":
        return [{"action": "add", "text": arguments}]
    if command == "정정":
        number, _, text = arguments.partition(" ")
        if number.isascii() and number.isdigit():
            return [{"action": "correct", "item": int(number), "text": text.strip()}]
    if command in ("확인", "보류"):
        numbers = arguments.split()
        if numbers and all(number.isascii() and number.isdigit() for number in numbers):
            action = "confirm" if command == "확인" else "defer"
            return [{"action": action, "item": int(number)} for number in numbers]
    raise invalid_feedback()


def edit(stream, before, items):
    if not stream.isatty():
        raise Problem("feedback_input_required", "직접 입력할 수 있는 터미널에서 실행하거나 "
                      "--review --json --input -를 사용하세요.", 3)
    print("\n원래 분석과 근거는 보존합니다. 검토 의견만 이 프로젝트의 로컬 DB에 저장합니다.")
    print("  확인 1 2  /  보류 3  /  정정 4 15,000원부터 무료 배송  /  추가 도서산간은 별도 요금")
    print("  나머지 확인  ·  미검토인 기존 문서와 관찰만 확인합니다. 추정·미확인·충돌은 남겨 둡니다.")
    print("  저장  ·  의견을 한 번에 저장합니다.  취소 또는 n  ·  이번 입력을 버립니다.")
    draft = before
    while True:
        print("검토 명령 (필수 입력): ", end="", flush=True)
        raw = stream.readline()
        if not raw or raw.strip().casefold() in ("취소", "n", "no", "q"):
            raise Problem("user_cancelled", "검토를 취소했습니다. 이번 입력은 저장하지 않았습니다.", 4)
        line = raw.strip()
        if line == "보기":
            print_answers(draft.summary())
            continue
        if line == "저장":
            if draft.answers == before.answers:
                return before
            return replace(draft, revision=before.revision + 1)
        try:
            remaining = line == "나머지 확인"
            draft = draft.apply(items, [] if remaining else _parse_line(line), remaining)
        except (Problem, ValueError) as error:
            print(str(error) if isinstance(error, Problem) else str(invalid_feedback()))
            continue
        print(f"저장 전 · 미검토 {draft.summary()['counts'][Decision.PENDING]}건. 현재 의견 전체를 보려면 보기 입력")
