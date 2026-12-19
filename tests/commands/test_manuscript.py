"""여러 근거를 넘겨 최종 원고를 받은 뒤 실제 저장과 다음 대화를 확인한다."""

from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki import manuscript
from tests.commands.requirements_fixture import RequirementsFixture


def page(text):
    return {"source": 2, "role": "requirements", "scope": "primary", "parent": "", "markdown": text, "detail_roles": [],
            "evidence": [{"source": 1, "line": 1}]}


def edition(text):
    return {"pages": [page(text)], "questions": ["추가 조건의 적용 시점은 언제인가요?", "다른 조건도 적용하나요?"],
            "review": "기본 조건과 독립된 예외를 대조했습니다.", "outside": [], "remaining": [],
            "review_evidence": [], "limitations": []}


class ExchangeTests(unittest.TestCase):
    def test_only_numbered_lines_actually_supplied_can_be_cited(self):
        parts = [{"source": 8, "first": 4, "text": "start\r\n  \r\nend\r"},
                 {"source": 8, "first": 20, "text": "later"}]
        for line in (4, 6, 20, 3, 5, 7, 19, 21):
            with self.subTest(line=line):
                report = edition("내용을 확인했습니다.")
                report["pages"][0]["evidence"] = [{"source": 8, "line": line}]
                if line in (4, 6, 20):
                    manuscript.validate(report, parts)
                else:
                    with self.assertRaises(Problem):
                        manuscript.validate(report, parts)


@unittest.skipUnless(os.name == "nt", "Windows WIKI 승인과 재개")
class PublicationTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.document.write_bytes(b"# Api\n<!-- Example -->\n# Extra\nEXCLUDED_SECOND\n")
        self.final = edition("# Api\n<!-- Example -->\n- **RULE** 정상\n")

    def start(self):
        record = self.open_review()
        self.assertNotIn("manuscript", record)
        result = self.correct(record, self.final)
        self.assertEqual(result["manuscript"], self.final)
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

    def test_missing_review_payload_keeps_the_manuscript_and_explains_how_to_reply(self):
        result = self.start()
        before = self.document.read_bytes()
        for invalid in ("", '{"answer":"DO_NOT_ECHO"}', "null"):
            error = self.query("--resume", "1", "--input", "-", body=invalid, code=3)
            self.assertEqual(error["reason"], "invalid_review_input")
            self.assertNotIn("DO_NOT_ECHO", str(error))
        prior = self.query("--resume", "1", code=0)
        self.assertEqual(prior["record"]["id"], 1)
        self.assertEqual(prior["review_ref"], result["review_ref"])
        self.assertEqual(prior["manuscript"], self.final)
        self.assertEqual(self.document.read_bytes(), before)

    def test_ascii_pipeline_cannot_replace_a_review_before_utf8_retry(self):
        initial = self.start()
        before = self.document.read_bytes()
        updated = deepcopy(self.final)
        updated["questions"] = ["어느 경우인가요? ???", "変更点は？"]
        payload = json.dumps({"review_ref": initial["review_ref"], "manuscript": updated}, ensure_ascii=False)
        damaged = payload.encode("ascii", "replace").decode("ascii")
        self.assertNotEqual(json.loads(damaged)["manuscript"], updated)
        error = self.query("--resume", "1", "--input", "-", body=damaged, code=3)
        self.assertEqual(error["reason"], "invalid_review_encoding")
        self.assertIn("$OutputEncoding", error["message"])
        prior = self.query("--review", "1", code=0)
        self.assertEqual(prior["review_ref"], initial["review_ref"])
        self.assertEqual(prior["manuscript"], self.final)
        self.query("--resume", "1", "--input", "-", body=payload, code=0)
        self.assertEqual(self.query("--review", "1", code=0)["manuscript"], updated)
        self.assertEqual(self.document.read_bytes(), before)

    def test_unchanged_submission_keeps_questions_revision_and_approval_reference(self):
        initial = self.start()
        before = self.document.read_bytes()
        edited = deepcopy(self.final)
        edited["questions"].pop()
        prior = initial
        for revision in (0, 1):
            with self.subTest(revision=revision):
                plan = self.query("--draft", "1", code=0)
                with patch("oneploom.wiki.analysis_store.AnalysisStore.save_feedback") as write:
                    same = self.correct(prior, prior["manuscript"], mode="--resume")
                    write.assert_not_called()
                self.assertFalse(same["review_saved"])
                self.assertEqual(same["revision"], revision)
                reopened = self.query("--resume", "1", code=0)
                self.assertEqual(reopened["manuscript"], prior["manuscript"])
                self.assertEqual(reopened["review_ref"], prior["review_ref"])
                self.assertEqual(self.query("--draft", "1", code=0)["plan_ref"], plan["plan_ref"])
                if revision == 0:
                    prior = self.correct(reopened, edited)
                    self.assertTrue(prior["review_saved"])
        self.assertEqual(self.correct(initial, edited, code=3)["reason"], "review_changed")
        self.assertEqual(self.document.read_bytes(), before)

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
