"""원래 요청 하나의 진행과 보류를 집계한다. 저장 성공이나 모델의 자가 평가로 완료를 추정하지 않는다."""

from .details import Disposition


def assess(result, *, change=None, history=None):
    """분석, 검토, 실제 변경의 같은 근거로 판정한다. 다른 복원 기록은 합치지 않는다."""
    summary = result["review"]
    feedback = result["feedback"]["draft"]
    details = result.get("details", {})
    change = change or {}
    history = history or {}
    record = result["record"]["id"]
    review = f"oneploom reconstruct --review {record}" if result["saved_scope"] else "원래 범위의 --review"
    draft = change.get("requirements") if details else change
    waiting = set(summary["unresolved_items"]) | set(feedback["pending"]) | set(feedback["deferred"])
    waiting.update(row["item"] for row in feedback["compare"])
    if draft:
        waiting.update(draft["held"], draft["compare"])

    for feature in change.get("features", ()):
        waiting.update(feature["held"], feature["compare"])

    routes = details.get("coverage", ())
    documents = details.get("documents", ())
    supplemented = {note["target"] for note in details.get("note_results", ()) if note["count"]}
    insufficient = [row["target"] for row in routes
                    if row["status"] == Disposition.INSUFFICIENT and row["target"] not in supplemented]
    blocked = [row["target"] for row in routes if row["status"] == Disposition.BLOCKED]
    held = {doc["unit"] for doc in documents if not doc["items"] or any(item["held"] for item in doc["items"])}
    held.update(doc["unit"] for doc in change.get("documents", ()) if doc["held"] or doc["held_roles"])
    pending = details.get("remaining", ())
    gaps = details.get("unlinked_requirements") or any(details.get("comparison", {}).values())
    history_gap = bool(history.get("shallow") or history.get("skipped") or history.get("findings")
                       or history.get("more") and history.get("limit") is None)
    saved = change.get("status") in ("applied", "unchanged")
    if pending:
        status, action = "incomplete", details["action"]
    elif details.get("note_pending") or history_gap:
        status = "incomplete"
        action = f"{review}에서 확인하지 못한 이력과 응답을 확인하세요. 비공개 자료는 제외하세요."
    elif waiting or held or gaps or blocked or change.get("blocked") or summary["uncited_sources"]:
        status = "needs_review"
        action = f"{review}에서 보류·미인용 구간과 문서 연결을 확인하세요."
        if waiting and result["saved_scope"]:
            action += f" 판단할 요구는 {review} --edit에서 답하세요."
    elif insufficient:
        status = "limited"
        action = f"{review}에서 근거가 부족한 역할을 확인하세요. 필요하면 허용할 자료를 보완해 다시 분석하세요."
    elif saved and (routes or result["items"]):
        status, action = "complete", "선택한 범위에서 확인된 남은 작업이 없습니다. 공유 전에 내용과 민감정보를 검토하세요."
    elif change:
        status, action = "draft", change["message"]
    else:
        status = "candidate"
        action = (f"변경안과 보류를 확인하려면 oneploom reconstruct --draft {record}를 실행하세요."
                  if result["saved_scope"] else f"{review}에서 원문과 비교하세요.")
    return {"scope": "documents" if details else "requirements", "status": status,
            "analyzed_documents": len(documents), "remaining": list(pending), "history_gap": history_gap,
            "pending_requirements": sorted(waiting), "held_documents": sorted(held),
            "blocked_targets": blocked, "insufficient_targets": insufficient, "action": action}
