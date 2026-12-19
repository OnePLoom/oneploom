"""검토 기록에서 확인할 수 있는 범위와 저장 단계를 구별한다."""

from . import manuscript
from .mapping import Role


def coverage(data, originals, current, scope, full, changes):
    """자료의 의미와 복원 한계는 Codex가 판단한다. 여기서는 인용과 연결이 있는지만 확인한다."""
    refs = [ref for source in current if source["root"] == "wiki" for ref in source["references"]]
    links = refs + data["pages"]
    required = {item["scope"] for item in links if item["role"] == Role.REQUIREMENTS}
    # 기능 조회는 공통 요구도 반환한다. 공통 본문이 충분한지는 Codex가 대조한다.
    if scope.documents or "common" in required:
        missing = []
    elif not scope.features and not any(r["role"] == Role.REQUIREMENTS for r in refs):
        # 첫 복원에서는 기능 문서를 찾을 공통 진입점이 필요하다.
        missing = ["common"]
    else:
        targets = set(scope.features) or {item["scope"] for item in links if item["scope"] != "common"}
        missing = sorted(targets - required)
    history_gap = bool(full and changes and (changes.shallow or changes.findings or changes.skipped))
    return {"scope": "documents" if full else "requirements", "history_gap": history_gap,
            "uncited": manuscript.uncited(originals, data),
            "missing_requirements": missing}


def pending_status(data, facts):
    """재개 목록과 화면에서 같은 원고의 미처리·미확인 조건을 공유한다."""
    if facts.get("withheld") or facts["history_gap"] or data["remaining"]:
        return "incomplete"
    if (data["questions"] or facts["uncited"] or facts["missing_requirements"] or facts.get("unverified_links")
            or facts.get("unresolved_pages") or facts.get("decision_review")):
        return "needs_review"
    return None


def outcome(result, facts, *, phase="candidate"):
    data = result["manuscript"]
    if result.get("decision_review"):
        facts = {**facts, "decision_review": True}
    pending = "incomplete" if result.get("note_pending") else pending_status(data, facts)
    if pending:
        status = pending
    elif data["limitations"] or result.get("excluded_notes") or not data["pages"] and not data["review_evidence"]:
        status = "limited"
    elif phase in ("applied", "unchanged"):
        status = "complete"
    else:
        status = phase
    return {**facts, "phase": phase, "status": status}
