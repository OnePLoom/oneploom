"""같은 요구사항 검토를 터미널에서는 한 번에 작성하고 대화에서는 구조화된 입력으로 받는다."""

from dataclasses import replace

from ..errors import Problem
from ..projects.config import parse_json
from ..wiki.feedback import CONFIRMABLE, Decision, invalid_feedback, review_changed
from ..wiki.requirements import Basis
from ..wiki.resumption import check_answers
from ..wiki.screening import MAX_INPUT_BYTES


_LABELS = {Decision.CONFIRMED: "확인", Decision.CORRECTED: "정정", Decision.ADDED: "추가"}
_BASIS = {Basis.DOCUMENTED: "기존 문서", Basis.OBSERVED: "관찰", Basis.INFERRED: "추정",
          Basis.UNKNOWN: "미확인", Basis.CONFLICT: "충돌"}


def _evidence(item):
    return ", ".join(f"{ref['root']}/{ref['path']}:{ref['line']}" for ref in item["evidence"])


def _original(item):
    return f"{_BASIS[item['basis']]} · {item['statement']} ({_evidence(item)})"


def _show_policy(answer, *, held=False):
    if rule := answer.get("scheduled"):
        label = "보류한 시행 조건" if held else "사용자 지정"
        print(f"     {label} · {rule['start']}부터 {rule['text']}")
    if answer.get("replaces") and not held:
        print("     지정한 원문과 변경 내용은 --draft에서 대조하세요.")


def print_draft(items, summary, *, remaining=None):
    """보기와 재조회에서 같은 번호로 기대 동작과 원래 근거를 대조한다."""
    draft = summary["draft"]
    answers = {answer["item"]: answer for answer in summary["answers"]}
    accepted = sorted(draft["from_candidate"] + draft["from_user"])
    comparisons = draft["compare"]
    if remaining is not None:
        accepted = [number for number in accepted if number in remaining]
        comparisons = [link for link in comparisons
                       if link["item"] in remaining or not remaining.isdisjoint(link["conflicts"])]
    if accepted:
        print(f"채택한 기대 동작 {len(accepted)}건")
        for number in accepted:
            answer = answers[number]
            action = answer["decision"]
            label = _LABELS[action]
            if action == Decision.CONFIRMED:
                item = items[number - 1]
                print(f"  {number}. [{label}] {item['statement']} ({_BASIS[item['basis']]} · {_evidence(item)})")
            else:
                print(f"  {number}. [{label}] {answer['text']}")
                if action == Decision.CORRECTED:
                    print(f"     원래 {_original(items[number - 1])}")
            _show_policy(answer)
    if comparisons:
        print("충돌과 근거가 겹치는 확인 항목 · 별도 정책으로 확정하지 않고 조건별로 대조")
        for link in comparisons:
            number = link["item"]
            conflicts = ", ".join(map(str, link["conflicts"]))
            print(f"  {number}. [충돌 {conflicts}와 대조] {_original(items[number - 1])}")
            _show_policy(answers[number], held=True)
    if draft["pending"]:
        print(f"미검토 {len(draft['pending'])}건")
        for number in draft["pending"]:
            print(f"  {number}. {_original(items[number - 1])}")
    if draft["deferred"]:
        print(f"보류한 항목 {len(draft['deferred'])}건 · 기대 동작에서 제외")
        for number in draft["deferred"]:
            previous = answers[number]["text"]
            if number > len(items):
                print(f"  {number}. 이전 의견 · {previous}")
            else:
                print(f"  {number}. {_original(items[number - 1])}")
                if previous:
                    print(f"     이전 의견 · {previous}")
            _show_policy(answers[number], held=True)


def print_questions(questions, checks):
    pending = []
    for question in questions:
        check = checks[question["source_check"] - 1]
        source = check["evidence"]
        number = f"{question['item']}.{question['question']}"
        if question["answer"] is None:
            pending.append(number)
            label = "답변 대기"
        else:
            label = "답변 완료"
        print(f"  {number} [{label}] {check['reason']} ({source['root']}/{source['path']}:{source['line']})")
        if question["answer"] is not None:
            print(f"      답변 · {question['answer']}")
    if pending:
        print(f"남은 세부 질문 {len(pending)}건 · 답변 {pending[0]} <조건과 단위를 포함한 한 문장>")
        print("지금 답할 질문만 작성하고 저장하세요. 답하지 않은 질문은 다음에 이어갈 수 있습니다.")


def print_remaining(draft, items, checks):
    """원래 번호와 필요한 상위 조건만 유지한 채 현재 열려 있는 질문을 보여 준다."""
    questions = [q for q in draft.questions(checks) if q["answer"] is None]
    summary = draft.summary(items)
    pending = summary["draft"]["pending"]
    deferred = summary["draft"]["deferred"]
    print(f"남은 항목 · 미검토 {len(pending)}건 · 보류 {len(deferred)}건 · 세부 질문 {len(questions)}건")
    remaining = set(pending + deferred).union(q["item"] for q in questions)
    print_draft(items, summary, remaining=remaining)
    print_questions(questions, checks)
    if pending or deferred:
        number = (pending or deferred)[0]
        confirm = number <= len(items) and items[number - 1]["basis"] in CONFIRMABLE
        options = f"확인 {number}  /  " if confirm else ""
        print(f"기본 요구 · {options}정정 {number} <현재 기준>  /  보류 {number}")
    elif not questions:
        print("답할 질문이 없습니다. 입력한 의견을 반영하려면 저장하세요.")


def read_response(stream, before, items, *, resuming=False):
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
    if resuming and request.get("confirm_remaining"):
        raise invalid_feedback()
    return before.apply(items, request.get("changes", []), request.get("confirm_remaining", False))


def _parse_line(line):
    command, _, arguments = line.partition(" ")
    arguments = arguments.strip()
    if command == "추가":
        return [{"action": "add", "text": arguments}]
    if command == "답변":
        address, _, text = arguments.partition(" ")
        item, _, number = address.partition(".")
        if all(part.isascii() and part.isdecimal() for part in (item, number)) and text.strip():
            return [{"action": "answer", "item": int(item), "question": int(number), "text": text.strip()}]
        raise Problem("invalid_question", "화면에 표시된 번호와 답을 함께 적으세요. 예: 답변 1.1 주말에도 접수 가능", 2)
    if command in ("정정", "시행", "원문"):
        number, _, text = arguments.partition(" ")
        if number.isascii() and number.isdigit():
            if command == "시행":
                start, _, text = text.strip().partition(" ")
                return [{"action": "schedule", "item": int(number), "start": start, "text": text.strip()}]
            action = "correct" if command == "정정" else "replace"
            return [{"action": action, "item": int(number), "text": text.strip()}]
    if command in ("확인", "보류"):
        numbers = arguments.split()
        if numbers and all(number.isascii() and number.isdigit() for number in numbers):
            action = "confirm" if command == "확인" else "defer"
            return [{"action": action, "item": int(number)} for number in numbers]
    raise invalid_feedback()


def edit(stream, before, items, *, checks=(), resuming=False):
    if not stream.isatty():
        raise Problem("feedback_input_required", "직접 입력할 수 있는 터미널에서 실행하거나 "
                      "--review --json --input -를 사용하세요.", 3)
    print("\n원래 분석과 근거는 보존합니다. 검토 의견만 이 프로젝트의 로컬 DB에 저장합니다.")
    if resuming:
        print_remaining(before, items, checks)
        print("  미검토·보류 항목과 답이 남은 세부 질문만 입력하세요. 여러 답을 한 번에 저장할 수 있습니다.")
    else:
        print("  확인 1 2  /  보류 3  /  정정 4 15,000원부터 무료 배송")
        print("  추가 도서산간은 별도 요금  /  나머지 확인  ·  미검토인 기존 문서와 관찰만 확인합니다. 추정·미확인·충돌은 남겨 둡니다.")
    print("  시행 조건은 시행 <항목 번호> <시작일 또는 연월> <기준>, 기존 문장 교체는 정정 후 원문 <항목 번호> <교체할 문장 전체>")
    print("  남은 항목  ·  미답변과 보류만 확인합니다.  보기  ·  전체 의견을 확인합니다.")
    print("  저장  ·  의견을 한 번에 저장합니다.  취소 또는 n  ·  이번 입력을 버립니다.")
    draft = before
    while True:
        print("검토 명령 (필수 입력): ", end="", flush=True)
        raw = stream.readline()
        if not raw or raw.strip().casefold() in ("취소", "n", "no", "q"):
            raise Problem("user_cancelled", "검토를 취소했습니다. 이번 입력은 저장하지 않았습니다.", 4)
        line = raw.strip()
        if line == "남은 항목":
            print_remaining(draft, items, checks)
            continue
        if line == "보기":
            print_draft(items, draft.summary(items))
            print_questions(draft.questions(checks), checks)
            continue
        if line == "저장":
            if draft.answers == before.answers:
                return before
            return replace(draft, revision=before.revision + 1)
        try:
            remaining = not resuming and line == "나머지 확인"
            updated = draft.apply(items, [] if remaining else _parse_line(line), remaining)
            if resuming:
                check_answers(before, updated)
            if any((old.scheduled and not new.scheduled) or (old.replaces and not new.replaces)
                   for old, new in zip(draft.answers, updated.answers)):
                print("현재 답을 다시 작성했습니다. 기존 시행 조건이나 교체할 원문을 유지하려면 다시 지정하세요.")
            draft = updated
        except (Problem, ValueError) as error:
            print(str(error) if isinstance(error, Problem) else str(invalid_feedback()))
            continue
        pending = sum(answer.decision == Decision.PENDING for answer in draft.answers)
        unanswered = [q for q in draft.questions(checks) if q["answer"] is None]
        print(f"저장 전 · 미검토 {pending}건 · 남은 세부 질문 {len(unanswered)}건. 답과 근거를 보려면 보기 입력")
        if unanswered:
            next_question = unanswered[0]
            reason = checks[next_question["source_check"] - 1]["reason"]
            print(f"  {reason} · 답변 {next_question['item']}.{next_question['question']} <답> 또는 저장 후 재개")
