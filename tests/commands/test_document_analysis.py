"""일반 대화에서 자료, 원고, 사용자가 승인한 문서가 서로 섞이지 않는지 검사한다."""

from dataclasses import replace
import os
import unittest

from oneploom.codex.model_context import ModelContext
from tests.commands.requirements_fixture import RequirementsFixture
from tests.commands.test_reconstruction_plan import CATALOG


@unittest.skipUnless(os.name == "nt", "Windows 원문과 복원 범위")
class DocumentAnalysisTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")

    def test_empty_draft_no_automatic_claim_of_completion(self):
        self.final = self.result([], remaining=["기본 설정의 출처 확인"], outside=["외부 연동"])
        self.submit()
        plan = self.local("--draft", "1", code=0)
        self.assertEqual(plan["documents"], [])
        self.assertNotIn("plan_ref", plan)
        self.assertNotIn("completion", plan)
        self.assertEqual(plan["pending"], self.final["remaining"])
        self.assertEqual(plan["outside"], self.final["outside"])
        self.assertTrue(self.local("--resume", code=0)["records"][0]["analysis_pending"])

    def test_whole_wiki_keeps_the_registered_role_and_protects_nested_maps(self):
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        self.write_json(self.mapping, {"maps": ["sections.json"]})
        self.write_json(self.wiki / "sections.json", {"entries": [
            dict(root="wiki", role="contract", scope="common", path="rules.md")]})
        self.document.write_bytes(b"# Contract\n100\n")
        (self.wiki / "notes.md").write_bytes(b"Existing note")
        offer = self.query()
        self.assertEqual({s["path"] for s in offer["sources"] if s["root"] == "wiki"}, {"rules.md", "notes.md"})
        record = self.open_review(notice=offer)
        owner, = [s for s in record["sources"] if s["path"] == "rules.md"]
        self.assertEqual(owner["references"][0]["role"], "contract")
        self.assertNotIn("contract", record["targets"]["common"])
        self.assertNotIn("sections.json", str(record["sources"]))

    def test_unpublished_pages_remain_visible_until_approval_and_a_second_request_reuses_them(self):
        self.args += ["--max-documents", "1"]
        notice = self.query()
        self.final = self.result([self.page(), self.page("# 계약\n선택한 동작\n", role="contract", source=0)])
        record = self.open_review(notice=notice)
        self.assertEqual(record["targets"]["primary"]["contract"], "contracts/primary.md")
        submitted = self.correct(record, self.final)
        self.assertTrue(submitted["review_saved"])
        self.assertFalse({"sources", "targets", "scope", "changes"} & submitted.keys())
        self.assertTrue(self.allow()["reused"])
        pending, = self.local("--resume", code=0)["records"]
        self.assertEqual(pending["id"], 1)
        draft = self.local("--draft", "1", code=0)
        self.assertEqual([item["path"] for item in draft["documents"]], ["rules.md", "contracts/primary.md"])
        self.assertEqual(len(draft["registration"]["entries"]), 1)
        self.approve_plan(draft)
        self.assertEqual(self.local("--resume", code=0)["records"], [])
        self.assertTrue(self.allow()["reused"])

    def test_approval_is_bound_to_the_selected_documents_and_budget(self):
        notice = self.query("--max-documents", "1")
        self.assertEqual(self.query("--approve-analysis", notice["analysis_ref"])["reason"], "analysis_changed")
        self.args += ["--document", "rules.md"]
        review = self.submit()
        changed = self.result([self.page("# 추가\n", source=0, role="decision")])
        self.assertEqual(self.correct(review, changed, code=3)["reason"], "manuscript_target")
        self.assertEqual(self.local("--review", "1", code=0)["manuscript"], self.final)

    def test_new_source_cannot_receive_previous_private_corrections(self):
        first = self.submit()
        self.correct(first, self.result([self.page("# Api\nEXISTING_PRIVATE_REPLY\n")]))
        self.code.write_bytes(b"changed = True\n")
        next_review = self.open_review()
        self.assertNotIn("manuscript", next_review)
        self.assertNotIn("EXISTING_PRIVATE_REPLY", str(next_review))
        self.assertNotIn("EXISTING_PRIVATE_REPLY", str(self.local("--review", "2", "--source", "2", code=0)))
        self.assertEqual(self.local("--review", "1")["reason"], "resume_source_changed")

    def test_requirements_only_permission_does_not_cover_new_detail_sources(self):
        self.args = self.args[:-2] + ["--chat"]
        context = ModelContext("simple-engine", None, "현재 대화 설정", "account", "thread")
        self.catalog.return_value = replace(CATALOG, context=context)
        current = self.query("--requirements")
        self.assertEqual(self.query("--approve-analysis", current["analysis_ref"])["reason"], "analysis_changed")
        self.query("--requirements", "--approve-analysis", current["analysis_ref"], code=0)
        self.assertEqual(self.query()["required"], "analysis_consent")
        self.allow()
        self.assertEqual(self.query(code=0)["required"], "continue_analysis")
