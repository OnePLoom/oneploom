"""사용자가 본 문장만 실제 WIKI에 넣고 승인, 미결 질문과 사용자 편집을 보존한다."""

import json
import os
import unittest

from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


class DraftArgumentsTests(unittest.TestCase):
    def test_only_an_existing_review_can_be_prepared_and_approved(self):
        for extra in (["--approve-analysis", "x"], ["--scope", "."], ["--resume"], ["--draft", "2"],
                      ["--model-id", "x"], ["--edit"], ["--input", "-"], ["--apply", "--json"],
                      ["--apply", "--input", "-"], ["--chat", "--json"], ["--retry"]):
            with self.subTest(extra=extra), self.assertRaises(Problem):
                parse_args(["reconstruct", "--draft", "1", *extra])
        for flags in (["--apply"], ["--draft", "0"], ["--draft", str(2**63)], ["--review", "1", "--apply"]):
            with self.subTest(flags=flags), self.assertRaises(Problem):
                parse_args(["reconstruct", *flags])


@unittest.skipUnless(os.name == "nt", "Windows 기존 WIKI 문서와 실제 검토 명령")
class DraftCommandTests(RequirementsFixture, unittest.TestCase):
    def prepare(self):
        first = self.reviewed_fixture()
        self.number = str(first["record"]["id"])
        self.review_args = self.args
        self.query(self.number, "--edit", terminal=Terminal("확인 2\n정정 3 배송비는 2,500원입니다.\n보류 4\n저장\n"),
                   code=0)
        self.args = self.args[:3] + ["--draft", self.number]
        return self.query(code=0)

    def approval(self, plan):
        return json.dumps({"plan_ref": plan["plan_ref"], "decision": "approved",
                           "evidence": {"channel": "agent", "response": "y"}})

    def test_apply_and_resume_one_more_answer_without_rewriting_other_sections(self):
        code = self.code.read_bytes()
        index = self.mapping.read_bytes()
        original = self.document.read_bytes()
        plan = self.prepare()
        self.assertEqual(self.document.read_bytes(), original)
        self.assertEqual([item["item"] for item in plan["additions"]], [3])
        self.assertEqual(plan["held"], [1, 4])
        self.assertEqual(plan["reused"], [2])
        self.assertEqual((plan["path"], plan["section"]), ("rules.md", "Pay"))
        applied = self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        self.assertEqual(applied["status"], "applied")
        first = self.document.read_text(encoding="utf8")
        self.assertEqual(first, "# Pay\n100\n\n- **기대 동작** 배송비는 2,500원입니다.\n\n# Return\nEXCLUDED_REFUND\n")
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        draft_args = self.args
        self.args = draft_args[:3] + ["--resume", self.number]
        self.query(terminal=Terminal("정정 4 쿠폰을 먼저 적용합니다.\n저장\n"), code=0)
        self.args = draft_args
        second = self.query(code=0)
        self.assertEqual([item["item"] for item in second["additions"]], [4])
        self.assertEqual(second["citation_basis"], "before_application")
        self.assertIn("쿠폰", second["additions"][0]["markdown"])
        self.query("--apply", terminal=Terminal("y\n"), code=0)
        after = self.document.read_text(encoding="utf8")
        self.assertEqual(after.count("배송비"), 1)
        self.assertEqual(after.count("쿠폰"), 1)
        self.assertEqual(after.split("# Return")[1], first.split("# Return")[1])
        self.assertEqual((self.code.read_bytes(), self.mapping.read_bytes()), (code, index))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.send.assert_called_once()

    def test_enter_and_a_stale_approval_cannot_change_a_document(self):
        original = self.document.read_bytes()
        plan = self.prepare()
        cancelled = self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertIn("Enter=취소", cancelled)
        self.assertEqual(self.query("--apply", "--input", "-", body="{}",
                                    code=2)["reason"], "invalid_document_approval")
        denied = json.loads(self.approval(plan))
        denied["evidence"]["response"] = "n"
        self.assertEqual(self.query("--apply", "--input", "-", body=json.dumps(denied),
                                    code=2)["reason"], "invalid_document_approval")
        draft_args = self.args
        self.args = self.review_args
        self.query(self.number, "--edit", terminal=Terminal("정정 3 배송비는 1,000원입니다.\n저장\n"), code=0)
        self.args = draft_args
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        self.assertEqual(self.document.read_bytes(), original)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM file_edits").fetchone(), (0,))
        self.send.assert_called_once()

    def test_change_to_an_unselected_section_invalidates_the_file_approval(self):
        plan = self.prepare()
        changed = self.document.read_bytes() + b"team change\n"
        self.document.write_bytes(changed)
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        self.assertEqual(self.document.read_bytes(), changed)
        self.send.assert_called_once()
