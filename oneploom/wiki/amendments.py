"""선택한 요구사항 절의 변경안을 만든다. 의견이나 원문을 외부에 보내지 않는다."""

from dataclasses import dataclass, field
from hashlib import sha256
from html import escape
import json
import re

from ..errors import Problem
from .feedback import Decision
from .mapping import Role
from .requirements import Basis, SourceRole, valid_statement
from .screening import check_content
from .sections import check_sections, insertion_point, plain_sentences, selected_excerpts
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


def literal(text):
    # 사용자 문장은 일반 텍스트로 표시한다. 링크, 원격 이미지, HTML로 실행하지 않는다.
    return re.sub(r"([\\\x60*_\[\]~|])", r"\\\1", escape(text, quote=False))


@dataclass(frozen=True)
class Amendment:
    content: bytes = field(repr=False)
    changes: tuple
    held: tuple
    reused: tuple
    compared: tuple

    def review(self, result):
        """저장 대상과 답변 후에도 막힌 항목의 연결만 원래 분석에서 꺼낸다."""
        summary = result["review"]
        opinions = result["feedback"]["draft"]
        affected = {item["item"] for item in self.changes}
        affected.update(self.compared)
        affected.update(self.held)
        affected.difference_update(opinions["pending"], opinions["deferred"])
        pending = {q["source_check"] for q in summary.get("questions", ())
                   if q["item"] in affected and q["answer"] is None}
        checks = [check for pos, check in enumerate(summary["source_checks"], 1)
                  if check["role"] != SourceRole.OUTSIDE_SCOPE and not affected.isdisjoint(check["related"])
                  and (check["role"] != SourceRole.UNRESOLVED or pos in pending)]
        # 여러 항목이 공유하는 근거는 한 번만 보여 준다. 연결 자체가 저장 대상임을 뜻하지 않는다.
        return {"source_checks": checks, "conflict_links": opinions["compare"],
                "unresolved_items": sorted(affected.intersection(summary["unresolved_items"])),
                "uncited_sources": summary["uncited_sources"]}


def _proposals(result):
    """기존 문서의 설명을 전사하지 않고, 기대 동작과 보류·미검토를 구분한다."""
    items = result["items"]
    feedback = result["feedback"]
    draft = feedback["draft"]
    held = set(draft["deferred"] + draft["pending"] + result["review"]["unresolved_items"])
    held.update(link["item"] for link in draft["compare"])
    # 앞선 일괄 확인으로 후속 문서가 드러낸 모순을 묵인하지 않는다. 명시한 정정은 따로 대조한다.
    comparison = result.get("details", {}).get("comparison", {})
    challenged = {n for row in comparison.get("conflicts", ()) for n in row["related"]}
    additions = {}
    reused = set()
    for answer in feedback["answers"]:
        number = answer["item"]
        if number in held:
            continue
        decision = answer["decision"]
        original = items[number - 1] if number <= len(items) else None
        if decision == Decision.CONFIRMED:
            if number in challenged:
                held.add(number)
                continue
            if original["basis"] == Basis.DOCUMENTED and not (answer.get("scheduled") or answer.get("conditions")):
                reused.add(number)
                continue
            text = original["statement"]
        elif decision in (Decision.ADDED, Decision.CORRECTED):
            text = answer["text"]
        else:
            continue
        if not valid_statement(text) or not all(map(valid_statement, answer.get("conditions", ()))):
            raise Problem("invalid_amendment", "문서에 추가할 문장과 민감 정보 여부를 확인하세요.", 3)
        identity = text
        if any(key in answer for key in ("scheduled", "replaces", "conditions")):
            parts = [text, answer.get("scheduled"), answer.get("replaces")]
            if "conditions" in answer:
                parts.append(answer["conditions"])
            identity = json.dumps(parts, sort_keys=True)
        additions[number] = {**answer, "text": text, "original": original,
                             "fingerprint": sha256(identity.encode()).hexdigest()}
    return additions, held, reused


def _policy(item):
    documented = item["decision"] == Decision.CONFIRMED and item["original"]["basis"] == Basis.DOCUMENTED
    text = "" if documented else literal(item["text"])
    if rule := item.get("scheduled"):
        future = f"{rule['start']}부터 {literal(rule['text'])}"
        text = future if documented else f"{rule['start']} 시행 전 기준 · {text} / {future}"
    # 부가 조건을 특정 시행 기간에 임의로 귀속시키지 않는다.
    conditions = [literal(value) for value in dict.fromkeys(item.get("conditions", ())) if value != item["text"]]
    return " · ".join(filter(None, (text, *conditions)))


def _targets(text, selected, path, proposals, sources):
    """저장 전 인용과 지금 선택한 절 양쪽에서 같은 문장을 찾을 수 있을 때만 교체한다."""
    expected = {}
    for number, item in proposals.items():
        if not item.get("replaces"):
            continue
        refs = [r for r in item["original"]["evidence"] if r["root"] == "wiki"]
        if len(refs) == 1 and refs[0]["path"] == path:
            expected.setdefault(refs[0]["line"], []).append(number)
    if not expected:
        return {}
    before = {}
    for source in sources:
        if source["root"] == "wiki" and source["path"] == path:
            for line, value in enumerate(re.split(r"\r\n?|\n", source["text"]), source["first"]):
                if line in expected and value:
                    before[line] = value
    allowed = {n for piece in selected for n, value in enumerate(
        re.split(r"\r\n?|\n", piece.text), piece.first) if value and before.get(n) == value}
    matches = {}
    for n, pos, sentence in plain_sentences(text, allowed):
        if len(expected[n]) != 1 or not valid_statement(sentence):
            continue
        number = expected[n][0]
        if sha256(sentence.encode()).hexdigest() == proposals[number]["replaces"]:
            matches.setdefault(number, []).append((pos, sentence))
    return {n: found[0] for n, found in matches.items() if len(found) == 1}


def propose(result, doc, reference, current, applied, *, sources=()):
    """같은 원문의 변경을 한 번에 준비한다. 명확히 지정하지 않은 충돌은 그대로 둔다."""
    sections = check_sections(doc, current)
    if sections and sections.finding:
        raise _ambiguous()
    selected = [piece for piece in selected_excerpts(current, doc, sections)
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
    text = current.decode("utf-8-sig")
    targets = _targets(text, selected, doc.path, additions, sources)
    existing = {line.strip() for part in selected for line in part.text.splitlines()}
    replacements = []
    lines = []
    changes = []
    for number, item in sorted(additions.items()):
        # 새 기대를 기존 정책 바로 아래 덧붙여 서로 다른 두 규칙을 유효하게 만들지 않는다.
        original = item["original"]
        policy = _policy(item)
        if item.get("replaces"):
            if number not in targets:
                compared.add(number)
                continue
            offset, sentence = targets[number]
            if sentence.endswith((".", "!", "?", "。", "！", "？")) and not policy.endswith((".", "!", "?", "。", "！", "？")):
                policy += sentence[-1]
            if sentence == policy:
                reused.add(number)
                continue
            if not policy[0].isalnum() or re.match(r"[0-9]{1,9}[.)]\s", policy):
                compared.add(number)
                continue
            replacements.append((offset, sentence, policy))
            changes.append({**item, "before": sentence, "markdown": policy})
            continue
        if (original and item["decision"] == Decision.CORRECTED
                and original["basis"] in (Basis.DOCUMENTED, Basis.CONFLICT)
                and any(ref["root"] == "wiki" for ref in original["evidence"])):
            compared.add(number)
            continue
        line = "- **기대 동작** " + policy
        if not policy or line in existing or policy in existing:
            reused.add(number)
            continue
        existing.add(line)
        lines.append(line)
        changes.append({**item, "markdown": line})
    for offset, sentence, policy in sorted(replacements, reverse=True):
        text = text[:offset] + policy + text[offset + len(sentence):]
    addition = ""
    if lines:
        offset = insertion_point(text, reference.section)
        if offset is None:
            raise _ambiguous()
        eol = re.search(r"\r\n?|\n", text)
        newline = eol.group() if eol else "\n"
        head, tail = text[:offset], text[offset:]
        prefix = newline if head.endswith(("\n", "\r")) else newline * 2
        addition = prefix + newline.join(lines) + newline + (newline if tail else "")
        text = head + addition + tail
    content = current
    if changes:
        content = text.encode("utf-8-sig" if current.startswith(b"\xef\xbb\xbf") else "utf-8")
        if check_content(content):
            raise Problem("invalid_amendment", "추가 후 문서의 크기나 민감 정보 여부를 확인하세요.", 3)
        updated = check_sections(doc, content)
        if updated and updated.finding:
            raise _ambiguous()
        parts = [part.text for part in selected_excerpts(content, doc, updated) if reference in part.references]
        if any(not any(value in part for part in parts) for value in [addition, *(r[2] for r in replacements)]):
            raise _ambiguous()
    return Amendment(content, tuple(changes), tuple(sorted(held)), tuple(sorted(reused)), tuple(sorted(compared)))
