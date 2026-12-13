"""기존 요구사항의 승인 대상과 추가할 문장을 고른다. 의견이나 원문을 외부에 보내지 않는다."""

from dataclasses import dataclass, field
from hashlib import sha256
from html import escape
import re

from ..errors import Problem
from .feedback import Decision
from .mapping import Role
from .requirements import Basis, valid_statement
from .screening import check_content
from .sections import check_sections, insertion_point, selected_excerpts
from .selection import select_documents


def _ambiguous():
    return Problem("requirement_target_unclear", "요구사항을 보강할 문서와 절을 하나로 정하지 못했습니다. "
                   "--choices에서 요구사항 역할과 기능을 확인하세요. 기존 문서는 그대로입니다.", 3)


def requirement_target(choices, scope):
    """공통 문서와 기능별 요구가 함께 있을 때 기능 변경을 공통 규칙으로 확대하지 않는다."""
    if choices.unavailable or len(scope.features) > 1:
        raise _ambiguous()
    documents = select_documents(choices, scope.documents) if scope.documents else choices.documents
    matches = [(doc, ref) for doc in documents for ref in doc.references if ref.role == Role.REQUIREMENTS
               and (not scope.features or ref.scope in scope.features)]
    if len(matches) != 1:
        raise _ambiguous()
    doc, ref = matches[0]
    # 등록된 기능 문서가 하나라는 사실만으로 전체 요청을 그 기능의 요구로 볼 수 없다.
    if not scope.features and not scope.documents and ref.scope != "common":
        raise _ambiguous()
    if (not ref.section and (doc.excluded_sections or len(doc.references) != 1)
            or any(other != ref and other.section == ref.section for other in doc.references)
            or not all(valid_statement(value) for value in (doc.path, ref.scope, ref.section) if value)):
        raise _ambiguous()
    return doc, ref


def _literal(text):
    # 사용자 문장은 일반 텍스트로 표시한다. 링크, 원격 이미지, HTML로 실행하지 않는다.
    return re.sub(r"([\\\x60*_\[\]~|])", r"\\\1", escape(text, quote=False))


@dataclass(frozen=True)
class Amendment:
    content: bytes = field(repr=False)
    additions: tuple
    held: tuple
    reused: tuple
    compared: tuple


def _proposals(result):
    """기존 문서의 설명을 전사하지 않고, 기대 동작과 보류·미검토를 구분한다."""
    items = result["items"]
    feedback = result["feedback"]
    draft = feedback["draft"]
    held = set(draft["deferred"] + draft["pending"] + result["review"]["unresolved_items"])
    held.update(link["item"] for link in draft["compare"])
    additions = {}
    reused = set()
    for answer in feedback["answers"]:
        number = answer["item"]
        if number in held:
            continue
        decision = answer["decision"]
        original = items[number - 1] if number <= len(items) else None
        if decision == Decision.CONFIRMED:
            if original["basis"] == Basis.DOCUMENTED:
                reused.add(number)
                continue
            text = original["statement"]
        elif decision in (Decision.ADDED, Decision.CORRECTED):
            text = answer["text"]
        else:
            continue
        if not valid_statement(text):
            raise Problem("invalid_amendment", "문서에 추가할 문장과 민감 정보 여부를 확인하세요.", 3)
        additions[number] = {"item": number, "decision": decision, "text": text,
                             "original": original, "fingerprint": sha256(text.encode()).hexdigest()}
    return additions, held, reused


def propose(result, doc, reference, current, applied):
    """기존 바이트를 잘라내거나 다른 절을 다시 쓰지 않는 추가안만 만든다."""
    sections = check_sections(doc, current)
    if sections and sections.finding:
        raise _ambiguous()
    selected = [piece.text for piece in selected_excerpts(current, doc, sections)
                if reference in piece.references]
    if not selected:
        raise _ambiguous()
    additions, held, reused = _proposals(result)
    compared = set()
    for key, digest in applied.items():
        number = int(key)
        previous = additions.pop(number, None)
        if previous and digest == previous["fingerprint"]:
            reused.add(number)
        else:
            compared.add(number)
    existing = {line.strip() for part in selected for line in part.splitlines()}
    lines = []
    changes = []
    for number, item in sorted(additions.items()):
        # 새 기대를 기존 정책 바로 아래 덧붙여 서로 다른 두 규칙을 유효하게 만들지 않는다.
        original = item["original"]
        if (original and item["decision"] == Decision.CORRECTED
                and original["basis"] in (Basis.DOCUMENTED, Basis.CONFLICT)
                and any(ref["root"] == "wiki" for ref in original["evidence"])):
            compared.add(number)
            continue
        line = "- **기대 동작** " + _literal(item["text"])
        if line in existing or item["text"] in existing:
            reused.add(number)
            continue
        existing.add(line)
        lines.append(line)
        changes.append({**item, "markdown": line})
    content = current
    if lines:
        text = current.decode("utf-8-sig")
        offset = insertion_point(text, reference.section)
        if offset is None:
            raise _ambiguous()
        eol = re.search(r"\r\n?|\n", text)
        newline = eol.group() if eol else "\n"
        head, tail = text[:offset], text[offset:]
        prefix = newline if head.endswith(("\n", "\r")) else newline * 2
        addition = prefix + newline.join(lines) + newline + (newline if tail else "")
        # len()은 문자 기준이므로 BOM과 멀티바이트 원문을 그대로 보존한다.
        split = len(current) - len(tail.encode())
        content = current[:split] + addition.encode() + current[split:]
        if check_content(content):
            raise Problem("invalid_amendment", "추가 후 문서의 크기나 민감 정보 여부를 확인하세요.", 3)
        updated = check_sections(doc, content)
        if (updated and updated.finding) or not any(
                reference in piece.references and addition in piece.text
                for piece in selected_excerpts(content, doc, updated)):
            raise _ambiguous()
    return Amendment(content, tuple(changes), tuple(sorted(held)), tuple(sorted(reused)), tuple(sorted(compared)))
