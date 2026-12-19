"""큰 입력에서도 한 번 승인한 범위, 실제 인용, 중단 후 중복 방지를 함께 확인한다."""

import json
import unittest
from unittest.mock import patch

from oneploom.wiki import manuscript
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
        data = json.loads(prompt[prompt.index(b'{"allow_features"'):])
        if schema == manuscript.REPORT:
            source, = data["sources"]
            self.calls.append(source["source"])
        else:
            self.calls.append("review" if "draft" in data else "write")
            self.assertEqual({s["source"] for s in data["sources"]}, {1, 2})
            self.assertEqual(len(data["reports"]), 2)
        return super().respond(*args)

    def test_both_mappings_deliver_the_actual_draft_and_no_other_sources(self):
        notice = self.query()
        self.assertEqual((notice["parts"], notice["requests"]), (2, 4))
        result = self.query("--approve-analysis", notice["analysis_ref"], code=0)
        self.assertEqual(result["usage"]["requests"], 4)
        self.assertEqual(result["usage"]["input_tokens"], 180)
        self.assertEqual(self.calls, [1, 2, "write", "review"])
        self.assertTrue(self.query(code=0)["reused"])
        self.assertEqual(self.send.call_count, 4)

    def test_lost_part_requires_new_consent_and_retries_exactly_that_part(self):
        def interrupt(*args):
            if len(self.calls) == 1:
                raise KeyboardInterrupt
            return self.respond(*args)

        self.send.side_effect = interrupt
        first = self.query()["analysis_ref"]
        self.query("--approve-analysis", first, code=4)
        self.assertEqual(self.query()["reason"], "analysis_pending")
        self.send.side_effect = self.respond
        consent = self.query("--retry")
        self.assertEqual(consent["progress"]["received"], 1)
        self.assertNotEqual(first, consent["analysis_ref"])
        self.assertEqual(self.query("--retry", "--approve-analysis", first)["reason"], "analysis_changed")
        self.assertEqual(self.query("--retry", "--approve-analysis", consent["analysis_ref"])["reason"], "analysis_paused")
        self.assertEqual(self.calls, [1, 2])
        self.assertEqual(self.query("--retry")["reason"], "retry_unavailable")
        self.assertEqual(self.analyze()["usage"]["requests"], 4)
        self.assertEqual(self.calls, [1, 2, "write", "review"])
        self.assertEqual(self.send.call_count, 5)

    def test_invalid_citation_in_final_review_does_not_repeat_writing(self):
        def invalid(*args):
            response, cost = self.respond(*args)
            if self.calls[-1] == "review":
                return self.result([self.page(ref=999)]), cost
            return response, cost

        self.send.side_effect = invalid
        response = self.query("--approve-analysis", self.query()["analysis_ref"])
        self.assertEqual(response["reason"], "invalid_manuscript")
        self.assertIn("--retry", response["message"])
        self.assertIn("45", response["message"])
        self.send.side_effect = self.respond
        retry = self.query("--retry")
        self.assertEqual(retry["progress"]["received"], 3)
        result = self.query("--retry", "--approve-analysis", retry["analysis_ref"], code=0)
        self.assertEqual(result["manuscript"], self.final)
        self.assertEqual(self.calls, [1, 2, "write", "review", "review"])

    def test_pause_while_writing_reuses_all_completed_steps(self):
        def pause(*args):
            response = self.respond(*args)
            if self.calls[-1] == "write":
                with patch.object(self, "args", self.args[:3]):
                    self.assertEqual(self.query("--resume", "1", "--pause", code=0)["status"], "pause_requested")
            return response

        self.send.side_effect = pause
        failed = self.query("--approve-analysis", self.query()["analysis_ref"])
        self.assertEqual(failed["reason"], "analysis_paused")
        with patch.object(self, "args", self.args[:3]):
            response = self.query("--resume", "1")
            self.assertEqual(response["progress"]["received"], 3)
            self.assertFalse(response["progress"]["pending"])
        self.assertEqual(self.analyze()["manuscript"], self.final)
        self.assertEqual(self.calls, [1, 2, "write", "review"])

    def test_corrupted_first_analysis_does_not_reach_the_writer(self):
        def interrupt(*args):
            if self.calls:
                raise KeyboardInterrupt
            return self.respond(*args)

        self.send.side_effect = interrupt
        self.query("--approve-analysis", self.query()["analysis_ref"], code=4)
        with self.tx(write=True) as db:
            db.execute("UPDATE reconstruction_parts SET result='{}' WHERE part=1")
        retry = self.query("--retry")
        self.assertEqual(self.query("--retry", "--approve-analysis", retry["analysis_ref"])["reason"], "analysis_changed")
        self.assertEqual(self.send.call_count, 2)

    def test_large_reports_pause_after_first_pass_and_preserve_the_draft(self):
        def respond(*args):
            schema, prompt = args[-2:]
            data = json.loads(prompt[prompt.index(b'{"allow_features"'):])
            result, cost = RequirementsFixture.respond(self, *args)
            if schema == manuscript.REPORT:
                result["findings"] = "item\n" * 16000
            else:
                self.assertEqual(len(data["reports"]), 1)
                self.calls.append(data["window"]["first"])
                self.assertEqual({s["source"] for s in data["sources"]}, {1, 2})
                if len(self.calls) == 1:
                    with patch.object(self, "args", self.args[:3]):
                        self.query("--resume", "1", "--pause", code=0)
                else:
                    self.assertEqual(data["draft"], self.final)
            return result, cost

        self.send.side_effect = respond
        notice = self.query()
        self.assertEqual((notice["requests"], notice["max_requests"]), (4, 6))
        self.assertEqual(self.query("--approve-analysis", notice["analysis_ref"])["reason"], "analysis_paused")
        self.assertEqual(self.query()["progress"]["received"], 3)
        self.assertEqual(self.analyze()["usage"]["requests"], 6)
        self.assertEqual(self.calls, [1, 2, 1, 2])
        self.assertTrue(self.query(code=0)["reused"])
        self.assertEqual(self.send.call_count, 6)

    def test_cannot_fit_one_report_is_not_an_unanswered_attempt(self):
        def too_large(*args):
            result, cost = RequirementsFixture.respond(self, *args)
            result["findings"] = "한계\n" * 25000
            return result, cost

        self.send.side_effect = too_large
        self.assertEqual(self.query("--approve-analysis", self.query()["analysis_ref"])["reason"], "split_required")
        self.assertEqual(self.query()["reason"], "split_required")
        self.assertEqual(self.query("--retry")["reason"], "split_required")
        self.args = self.args[:3]
        visible = self.query("--resume", "1")
        self.assertEqual(visible["required"], "split_required")
        self.assertTrue(visible["progress"]["blocked"])
        self.assertFalse(visible["progress"]["pending"])
        self.assertIn("--scope", visible["message"])
        self.assertEqual(self.send.call_count, 2)
