"""사용자가 확인한 기대 동작을 원래 분석 및 인용과 구분한다."""

from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256
import json

from ..errors import Problem
from .requirements import Basis, valid_statement
from .screening import MAX_INPUT_BYTES


class Decision(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    CORRECTED = "corrected"
    DEFERRED = "deferred"
    ADDED = "added"


@dataclass(frozen=True)
class Answer:
    decision: Decision
    text: str | None = None


def review_changed():
    return Problem("review_changed", "검토한 후보나 의견이 바뀌었습니다. 같은 범위로 --review를 다시 열어 "
                   "현재 내용과 번호를 확인하세요. 이전 입력을 자동으로 덮어쓰지 않습니다.", 3)


def invalid_feedback():
    return Problem("invalid_feedback", "항목 번호, 검토 동작과 문장을 확인하세요. 같은 번호는 한 번만 지정하고 "
                   "정정과 추가에는 개인 경로나 비밀값이 없는 한 줄을 입력하세요.", 2)


def _conflict_references(items):
    """직접 인용한 위치로 대조 대상을 좁힌다. 같은 줄이라도 정책이 같다는 뜻은 아니다."""
    by_line = {}
    for number, item in enumerate(items, 1):
        if item["basis"] == Basis.CONFLICT:
            for ref in item["evidence"]:
                key = (ref["root"], ref["path"], ref["line"])
                by_line.setdefault(key, set()).add(number)
    return by_line


@dataclass(frozen=True)
class Feedback:
    candidate_hash: str
    revision: int
    answers: tuple[Answer, ...]

    @property
    def reference(self):
        body = [self.candidate_hash, self.revision, self.values()]
        return sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def values(self):
        return [asdict(answer) for answer in self.answers]

    def summary(self, items):
        counts = {action: 0 for action in Decision}
        # 번호로 원문과 의견을 참조한다. 보류 뒤에도 남겨 둔 정정 문장은 채택하지 않는다.
        conflicts = _conflict_references(items)
        draft = {"from_candidate": [], "from_user": [], "compare": [], "pending": [], "deferred": []}
        answers = []
        for number, answer in enumerate(self.answers, 1):
            counts[answer.decision] += 1
            if answer.decision == Decision.PENDING:
                draft["pending"].append(number)
                continue
            answers.append({"item": number, **asdict(answer)})
            if answer.decision == Decision.DEFERRED:
                draft["deferred"].append(number)
            elif answer.decision == Decision.CONFIRMED:
                related = set()
                for ref in items[number - 1]["evidence"]:
                    related.update(conflicts.get((ref["root"], ref["path"], ref["line"]), ()))
                if related:
                    draft["compare"].append({"item": number, "conflicts": sorted(related)})
                else:
                    draft["from_candidate"].append(number)
            elif answer.decision in (Decision.CORRECTED, Decision.ADDED):
                draft["from_user"].append(number)
        return {"revision": self.revision, "counts": counts, "answers": answers, "draft": draft}

    @classmethod
    def restore(cls, candidate_hash, items, revision, values):
        if not revision:
            return cls(candidate_hash, 0, (Answer(Decision.PENDING),) * len(items))
        if not isinstance(values, list) or len(values) < len(items):
            raise ValueError
        answers = []
        for number, row in enumerate(values):
            if not isinstance(row, dict) or row.keys() != {"decision", "text"}:
                raise ValueError
            action = Decision(row["decision"])
            text = row["text"]
            if (text is not None and not valid_statement(text)
                    or action in (Decision.CORRECTED, Decision.ADDED) and not text
                    or action in (Decision.PENDING, Decision.CONFIRMED) and text is not None):
                raise ValueError
            if number < len(items):
                if (action == Decision.ADDED or action == Decision.CONFIRMED
                        and items[number]["basis"] not in (Basis.DOCUMENTED, Basis.OBSERVED)):
                    raise ValueError
            elif action not in (Decision.ADDED, Decision.DEFERRED) or not text:
                raise ValueError
            answers.append(Answer(action, text))
        return cls(candidate_hash, revision, tuple(answers))

    def apply(self, items, changes, confirm_remaining):
        """일괄 확인은 아직 답하지 않은 기존 문서와 관찰에만 적용한다."""
        if not isinstance(changes, list) or type(confirm_remaining) is not bool:
            raise invalid_feedback()
        answers = list(self.answers)
        seen = set()
        for change in changes:
            if not isinstance(change, dict):
                raise invalid_feedback()
            action = change.get("action")
            if action in ("add", "correct") and not valid_statement(change.get("text")):
                raise invalid_feedback()
            if action == "add" and change.keys() == {"action", "text"}:
                answers.append(Answer(Decision.ADDED, change["text"].strip()))
                continue
            index = change.get("item")
            if type(index) is not int or not 1 <= index <= len(self.answers) or index in seen:
                raise invalid_feedback()
            seen.add(index)
            position = index - 1
            if action == "correct" and change.keys() == {"action", "item", "text"}:
                kind = Decision.CORRECTED if index <= len(items) else Decision.ADDED
                answers[position] = Answer(kind, change["text"].strip())
            elif action == "defer" and change.keys() == {"action", "item"}:
                answers[position] = Answer(Decision.DEFERRED, answers[position].text)
            elif action == "confirm" and change.keys() == {"action", "item"} and index <= len(items):
                if items[position]["basis"] not in (Basis.DOCUMENTED, Basis.OBSERVED):
                    raise Problem("expectation_required", "추정·미확인·충돌은 그대로 확정하지 않습니다. "
                                  "기대 동작을 정정하거나 해당 번호를 보류하세요.", 3)
                answers[position] = Answer(Decision.CONFIRMED)
            else:
                raise invalid_feedback()
        if confirm_remaining:
            for index, item in enumerate(items):
                if (answers[index].decision == Decision.PENDING
                        and item["basis"] in (Basis.DOCUMENTED, Basis.OBSERVED)):
                    answers[index] = Answer(Decision.CONFIRMED)
        if not changes and not confirm_remaining:
            raise invalid_feedback()
        updated = Feedback(self.candidate_hash, self.revision + 1, tuple(answers))
        if len(json.dumps(updated.values(), ensure_ascii=False).encode()) > MAX_INPUT_BYTES:
            raise Problem("feedback_too_large", "검토 의견이 너무 큽니다. 원문을 붙이지 말고 필요한 기대 동작만 정리하세요.", 3)
        return self if self.answers == updated.answers else updated
