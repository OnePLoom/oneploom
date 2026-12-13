"""요청 범위의 처리, 저장과 지식의 한계를 독립적으로 확인한다."""

import unittest

from oneploom.wiki.completion import assess


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.details = {
            "coverage": [{"target": 1, "status": "needed"}, {"target": 2, "status": "covered"}],
            "documents": [{"unit": 1, "items": [{"held": False}]}],
            "comparison": {"conflicts": [], "missing_links": []},
            "remaining": [], "unlinked_requirements": [], "action": "남은 문서를 이어가세요."}
        self.result = {
            "record": {"id": 7}, "saved_scope": True, "items": [{"basis": "documented"}],
            "review": {"unresolved_items": [], "uncited_sources": []},
            "feedback": {"draft": {"pending": [], "deferred": [], "compare": []}},
            "details": self.details}
        self.change = {"status": "applied", "documents": [{"unit": 1, "held": [], "held_roles": []}]}

    def test_candidate_then_stored_or_reused_within_scope_only(self):
        self.assertEqual(assess(self.result)["status"], "candidate")
        for status in ("applied", "unchanged"):
            self.change["status"] = status
            outcome = assess(self.result, change=self.change)
            self.assertEqual((outcome["scope"], outcome["status"]), ("documents", "complete"))
        self.result["review"]["uncited_sources"] = [{"first": 10, "last": 30}]
        self.assertEqual(assess(self.result, change=self.change)["status"], "needs_review")

    def test_an_empty_document_cannot_count_as_complete_even_after_other_documents_were_saved(self):
        self.details["documents"][0]["items"] = []
        result = assess(self.result, change=self.change)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["held_documents"], [1])

    def test_missing_evidence_is_different_from_interruption_or_blocked_decision(self):
        self.details["coverage"][1]["status"] = "insufficient"
        remaining = self.details["remaining"]
        remaining.append(2)
        partial = assess(self.result, change=self.change)
        self.assertEqual(partial["status"], "incomplete")
        self.assertEqual(partial["remaining"], [2])
        self.assertEqual(partial["insufficient_targets"], [2])
        remaining.clear()
        self.assertEqual(assess(self.result, change=self.change)["status"], "limited")
        self.details["coverage"][1]["status"] = "blocked"
        self.assertEqual(assess(self.result, change=self.change)["status"], "needs_review")

    def test_explicit_limit_excludes_older_commits_but_missing_history_prevents_completion(self):
        for history in ({"skipped": 1}, {"findings": {"unavailable": 1}}, {"shallow": True}, {"more": True}):
            self.assertEqual(assess(self.result, change=self.change, history=history)["status"], "incomplete")
        limited = {"limit": 1, "more": True}
        self.assertEqual(assess(self.result, change=self.change, history=limited)["status"], "complete")

    def test_open_item_cannot_disappear_when_other_documents_are_written(self):
        self.details["comparison"]["missing_links"].append({"unit": 1, "requirements": [1]})
        self.assertEqual(assess(self.result, change=self.change)["status"], "needs_review")
        self.details["comparison"]["missing_links"].clear()
        self.change["documents"][0]["held_roles"].append("contract")
        held = assess(self.result, change=self.change)
        self.assertEqual(held["status"], "needs_review")
        self.assertEqual(held["held_documents"], [1])
