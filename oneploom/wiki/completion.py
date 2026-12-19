"""검토 기록에서 확인할 수 있는 범위와 저장 단계를 구별한다."""

from . import manuscript
from .mapping import Role


def coverage(data, sources, scope, full, changes):
    """자료의 의미와 복원 한계는 Codex가 판단한다. 여기서는 인용과 연결이 있는지만 확인한다."""
    refs = [ref for source in sources if source["root"] == "wiki" for ref in source["references"]]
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
            "uncited": manuscript.uncited(sources, data),
            "missing_requirements": missing}


def outcome(result, facts, *, phase="candidate"):
    data = result["manuscript"]
    if facts.get("withheld") or facts["history_gap"] or data["remaining"] or result.get("note_pending"):
        status = "incomplete"
    elif (data["questions"] or facts["uncited"] or facts["missing_requirements"] or facts.get("unverified_links")
          or result.get("decision_review")):
        status = "needs_review"
    elif data["limitations"] or result.get("excluded_notes") or not data["pages"] and not data["review_evidence"]:
        status = "limited"
    elif phase in ("applied", "unchanged"):
        status = "complete"
    else:
        status = phase
    return {**facts, "phase": phase, "status": status}
