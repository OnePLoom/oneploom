"""큰 입력에서도 한 번 승인한 범위, 실제 인용, 중단 후 중복 방지를 함께 확인한다."""

import json
import unittest
from unittest.mock import patch

from oneploom.wiki import details
from tests.commands.requirements_fixture import RequirementsFixture


class AnalysisPartsTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("oneploom.wiki.batches.SOURCE_COUNT", 1))
        self.calls = []
        self.send.side_effect = self.respond

    def respond(self, *args):
        schema, prompt = args[-2:]
        self.assertNotIn(b"EXCLUDED_", prompt)
        requirements = "source_checks" in schema["properties"]
        start = b'{"sources":' if requirements else b'{"targets":'
        data = json.loads(prompt[prompt.index(start):])
        source, = data["sources"]
        n = source["source"]
        self.calls.append(n)
        if schema == details.ROUTING:
            return {"routes": [dict(target=row["target"], owner=0, reason="계약 확인",
                                    sources=[n], related=[n], standalone=False,
                                    status="needed" if i == 0 else "insufficient")
                               for i, row in enumerate(data["targets"])]}, {"input_tokens": 3}
        allowed = schema["properties"]["items"]["items"]["properties"]["basis"]["enum"]
        self.assertEqual("documented" in allowed, source["root"] == "wiki")
        self.assertEqual("observed" in allowed, source["root"] == "code")
        item = {"basis": "observed" if n == 1 else "documented",
                "statement": f"{n}번의 시간은 100밀리초입니다.",
                "evidence": [{"source": n, "line": n, "quote": "100"}]}
        if requirements:
            return {"items": [item], "source_checks": []}, {"input_tokens": 4}
        return {"items": [dict(item, related=[n])]}, {"input_tokens": 5}

    def test_requirements_selection_and_document_in_one_approval(self):
        self.args.remove("--requirements")
        offer = self.query()
        self.assertEqual(offer["parts"], 2)
        self.assertIn("여러 번", offer["conditions"])
        self.assertEqual(self.calls, [])
        result = self.query("--approve-analysis", offer["analysis_ref"], code=0)
        self.assertEqual(self.calls, [1, 2] * 3)
        self.assertEqual(result["details"]["run_usage"]["requests"], 6)
        self.assertEqual(result["details"]["run_usage"]["input_tokens"], 24)
        document, = result["details"]["documents"]
        self.assertEqual([i["related"] for i in document["items"]], [[1], [2]])
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reconstruction_parts").fetchone()[0], 0)
        self.assertEqual(self.query(code=0)["details"]["run_usage"]["requests"], 0)
        self.assertEqual(len(self.calls), 6)

    def test_lost_part_retries_only_the_unconfirmed_request(self):
        def interrupt(*args):
            if self.calls:
                raise KeyboardInterrupt
            return self.respond(*args)

        self.send.side_effect = interrupt
        ref = self.query()["analysis_ref"]
        self.query("--approve-analysis", ref, code=4)
        self.assertEqual(self.query()["reason"], "analysis_pending")
        self.send.side_effect = self.respond
        consent = self.query("--retry")
        self.assertEqual(consent["progress"]["received"], 1)
        result = self.query("--retry", "--approve-analysis", consent["analysis_ref"], code=0)
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(result["usage"]["requests"], 2)
        self.assertEqual(result["usage"]["input_tokens"], 8)
        self.assertEqual(self.calls, [1, 2])
        self.assertEqual(self.send.call_count, 3)

    def test_invalid_link_reports_cost_and_retries_only_the_failed_part(self):
        def invalid(*args):
            response, cost = self.respond(*args)
            if len(self.calls) == 2:
                response["source_checks"].append({
                    "role": "context", "related": [], "reason": "PRIVATE_REPLY",
                    "evidence": response["items"][0]["evidence"][0]})
            return response, cost

        self.send.side_effect = invalid
        failure = self.query("--approve-analysis", self.query()["analysis_ref"])
        self.assertEqual(failure["stage"], "analysis_rejected")
        self.assertEqual(failure["progress"]["received"], 1)
        self.assertIn("1/2", failure["message"])
        self.assertIn("--retry", failure["message"])
        self.assertEqual(failure["usage"]["input_tokens"], 8)
        self.assertIn("미확인", failure["message"])
        self.assertNotIn("PRIVATE_REPLY", str(failure))
        self.assertEqual(self.query()["reason"], "analysis_pending")
        offer = self.query("--retry")
        result = self.query("--retry", "--approve-analysis", offer["analysis_ref"], code=0)
        self.assertEqual(self.calls, [1, 2, 2])
        self.assertEqual(len(result["items"]), 2)

    def test_all_parts_without_evidence_remain_reviewable_without_another_send(self):
        self.send.side_effect = lambda *_: ({"items": [], "source_checks": []}, {"input_tokens": 3})
        ref = self.query()["analysis_ref"]
        result = self.query("--approve-analysis", ref, code=0)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["completion"]["status"], "needs_review")
        self.assertEqual(len(result["review"]["uncited_sources"]), 2)
        self.args = self.args[:3]
        reviewed = self.query("--review", "1", code=0)
        self.assertEqual(reviewed["usage"]["input_tokens"], 6)
        self.assertEqual(self.send.call_count, 2)

    def test_resumed_selection_counts_only_new_requests_in_current_run(self):
        self.args.remove("--requirements")

        def interrupt(*args):
            if len(self.calls) == 3:
                raise KeyboardInterrupt
            return self.respond(*args)

        self.send.side_effect = interrupt
        self.query("--approve-analysis", self.query()["analysis_ref"], code=4)
        self.send.side_effect = self.respond
        offer = self.query("--retry")
        result = self.query("--retry", "--approve-analysis", offer["analysis_ref"], code=0)
        self.assertEqual(result["details"]["routing_usage"]["input_tokens"], 6)
        self.assertEqual(result["details"]["run_usage"]["requests"], 1)
        self.assertEqual(result["details"]["run_usage"]["input_tokens"], 3)
        self.assertEqual(result["details"]["remaining"], [1])
        self.assertEqual(self.calls, [1, 2, 1, 2])

    def test_pause_and_continue_do_not_treat_a_confirmed_response_as_lost(self):
        def pause(*args):
            saved = self.args
            self.args = saved[:3]
            try:
                result = self.query("--resume", "1", "--pause", code=0)
                self.assertEqual(result["status"], "pause_requested")
            finally:
                self.args = saved
            return self.respond(*args)

        self.send.side_effect = pause
        ref = self.query()["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_paused")
        self.assertEqual(self.calls, [1])
        saved = self.args
        self.args = saved[:3]
        item, = self.query("--resume", code=0)["records"]
        self.assertEqual(item["progress"]["received"], 1)
        self.assertEqual(self.query("--resume", "1")["required"], "continue_analysis")
        self.args = saved
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_changed")
        self.send.side_effect = self.respond
        offer = self.query()
        self.assertEqual(offer["progress"]["received"], 1)
        self.query("--approve-analysis", offer["analysis_ref"], code=0)
        self.assertEqual(self.calls, [1, 2])
