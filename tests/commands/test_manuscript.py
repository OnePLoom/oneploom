"""여러 근거를 넘겨 최종 원고를 받은 뒤 실제 저장과 다음 대화를 확인한다."""

from copy import deepcopy
import json
import os
import unittest

from oneploom.errors import Problem
from oneploom.wiki import manuscript
from tests.commands.requirements_fixture import RequirementsFixture


def page(text):
    return {"source": 2, "role": "requirements", "scope": "primary", "parent": "", "markdown": text, "detail_roles": [],
            "evidence": [{"source": 1, "line": 1}]}


def edition(text):
    return {"pages": [page(text)], "questions": ["추가 조건의 적용 시점은 언제인가요?", "다른 조건도 적용하나요?"],
            "review": "기본 조건과 독립된 예외를 대조했습니다.", "outside": [], "remaining": []}


class ExchangeTests(unittest.TestCase):
    def test_review_sees_all_analysts_and_actual_draft(self):
        groups = [[{"source": n, "first": 1, "root": "code", "text": f"source{n}"}] for n in (1, 2)]
        pipeline = manuscript.requests(groups, {})
        next(pipeline)
        for i in (1, 2):
            writer = pipeline.send({"findings": f"report{i}", "evidence": [{"source": i, "line": 1}]})
        review = pipeline.send(edition("wrong"))
        for request in (writer, review):
            for value in (b"report1", b"report2", b"source1", b"source2"):
                self.assertIn(value, request.prompt())
        self.assertIn(b"wrong", review.prompt())
        with self.assertRaises(StopIteration) as stop:
            pipeline.send(edition("right"))
        self.assertEqual(stop.exception.value, edition("right"))

    def test_rejects_foreign_evidence_and_unusable_result(self):
        for text in ("", "unchanged"):
            with self.subTest(text=text), self.assertRaises(Problem):
                manuscript.validate(edition(text), manuscript.MANUSCRIPT, [])


@unittest.skipUnless(os.name == "nt", "실제 Windows WIKI와 검토 기록")
class PublicationTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.document.write_bytes(b"# Api\n<!-- Example -->\n# Extra\nEXCLUDED_SECOND\n")
        self.final = edition("# Api\n<!-- Example -->\n- **RULE** 정상\n")
        self.send.side_effect = [
            ({"findings": "분석자가 찾은 조건", "evidence": [{"source": 1, "line": 1}]}, {"input_tokens": 30}),
            (edition("# Api\n잘못 작성한 조건\n"), {"input_tokens": 45}),
            (self.final, {"input_tokens": 65})]

    def start(self):
        consent = self.query()
        self.assertIn("초안", consent["conditions"])
        self.send.assert_not_called()
        result = self.query("--approve-analysis", consent["analysis_ref"], code=0)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(result["manuscript"], self.final)
        self.assertEqual(result["usage"]["input_tokens"], 140)
        self.assertNotIn(b"EXCLUDED_SECOND", self.send.call_args.args[-1])
        self.assertIn("잘못 작성한 조건".encode(), self.send.call_args.args[-1])
        self.args = self.args[:3]
        return result

    def apply(self, plan, code=0):
        return self.query("--draft", "1", "--apply", "--input", "-", code=code,
                          body=json.dumps({"plan_ref": plan["plan_ref"], "decision": "approved",
                                           "evidence": {"channel": "agent", "response": "y"}}))

    def test_approve_reopen_correct_and_resume_again(self):
        result = self.start()
        draft = self.query("--draft", "1", code=0)
        self.assertEqual(self.apply(draft)["status"], "applied")
        self.assertEqual(self.document.read_bytes(), self.final["pages"][0]["markdown"].encode() +
                         b"# Extra\nEXCLUDED_SECOND\n")
        prior = self.query("--resume", "1", code=0)
        self.assertEqual(result["review_ref"], prior["review_ref"])
        correction = deepcopy(self.final)
        correction["pages"][0]["markdown"] = "# Api\n<!-- Example -->\n- **RULE** 개정일부터 적용합니다.\n"
        correction["questions"].pop(0)
        body = json.dumps({"review_ref": prior["review_ref"], "manuscript": correction})
        self.query("--resume", "1", "--input", "-", body=body, code=0)
        self.query("--resume", "1", "--input", "-", body=body, code=3)
        self.apply(self.query("--draft", "1", code=0))
        self.assertEqual(self.document.read_bytes(), correction["pages"][0]["markdown"].encode() +
                         b"# Extra\nEXCLUDED_SECOND\n")
        self.assertEqual(self.query("--resume", "1", code=0)["manuscript"], correction)
        self.assertEqual(self.send.call_count, 3)

    def test_user_edit_after_preview_cancels_approval(self):
        self.start()
        draft = self.query("--draft", "1", code=0)
        updated = self.document.read_bytes() + b"manual\n"
        self.document.write_bytes(updated)
        self.apply(draft, 3)
        self.assertEqual(self.document.read_bytes(), updated)

    def test_cannot_write_code_with_a_review_answer(self):
        original = self.code.read_bytes()
        result = self.start()
        change = deepcopy(self.final)
        change["pages"][0]["source"] = 1
        self.query("--resume", "1", "--input", "-", code=3,
                   body=json.dumps({"review_ref": result["review_ref"], "manuscript": change}))
        self.assertEqual(self.code.read_bytes(), original)
        self.assertEqual(self.query("--resume", "1", code=0)["manuscript"], self.final)
