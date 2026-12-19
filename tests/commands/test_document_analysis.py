"""검증용 응답으로 실제 명령, DB와 대화별 동의 경계를 검사한다."""

from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from oneploom.codex.analysis import Policy
from oneploom.codex.model_context import ModelContext
from tests.commands.requirements_fixture import RequirementsFixture
from tests.commands.test_reconstruction_plan import CATALOG
from tests.test_cli import Terminal


class DocumentAnalysisTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")
        self.policy.return_value = Policy("policy", (), "a" * 64)

    def approve(self, *flags, code=0):
        ref = self.query(*flags)["analysis_ref"]
        return self.query(*flags, "--approve-analysis", ref, code=code)

    def test_no_pages_is_not_an_assertion_of_coverage(self):
        self.final = self.result([], remaining=["남은 설정 확인"], outside=["다른 기능에서 호출"])
        result = self.analyze()
        self.assertEqual(result["manuscript"], self.final)
        self.assertTrue(self.query(code=0)["reused"])
        self.args = self.args[:3]
        self.assertEqual(self.query("--resume", "1", code=0)["manuscript"], self.final)
        draft = self.query("--draft", "1", code=0)
        self.assertEqual(draft["status"], "unchanged")
        self.assertEqual(draft["pending"], self.final["remaining"])
        self.assertNotIn("plan_ref", draft)
        self.assertEqual(self.send.call_count, 3)

    def test_whole_wiki_uses_registered_roles_but_never_sends_a_nested_map(self):
        self.args = [a for a in self.args if a not in ("--feature", "primary")]
        self.write_json(self.mapping, {"maps": ["sections.json"]})
        self.write_json(self.wiki / "sections.json", {"entries": [
            dict(root="wiki", role="contract", scope="common", path="rules.md")]})
        self.document.write_bytes(b"# Contract\n100\n")
        (self.wiki / "notes.md").write_bytes(b"Existing note")
        offer = self.query()
        self.assertEqual({s["path"] for s in offer["sources"] if s["root"] == "wiki"}, {"rules.md", "notes.md"})

        self.final = self.result([])
        self.analyze()
        for call in self.send.call_args_list:
            prompt = call.args[-1]
            self.assertNotIn(b"sections.json", prompt)
            self.assertNotIn(b'"entries"', prompt)
            data = json.loads(prompt[prompt.index(b'{"allow_features"'):])
            owner, = [s for s in data["sources"] if s["path"] == "rules.md"]
            self.assertEqual(owner["references"][0]["role"], "contract")
            self.assertNotIn("contract", data["common_files"])

    def test_only_scoped_documents_reach_each_role(self):
        self.final = self.result([self.page(), self.page("# 계약\n", role="contract", source=0)])
        result = self.analyze()
        self.assertEqual(result["usage"]["requests"], 3)
        for call in self.send.call_args_list:
            prompt = call.args[-1]
            self.assertNotIn(b"EXCLUDED_", prompt)
            self.assertIn(b"rules.md", prompt)
            data = json.loads(prompt[prompt.index(b'{"allow_features"'):])
            self.assertEqual(data["feature_files"]["primary"]["contract"], "contracts/primary.md")
            self.assertEqual(data["common_files"], {})
        self.args = self.args[:3]
        draft = self.query("--draft", "1", code=0)
        self.assertEqual([item["path"] for item in draft["documents"]], ["rules.md", "contracts/primary.md"])
        self.assertEqual(len(draft["registration"]["entries"]), 1)

    def test_document_limit_is_part_of_consent_and_does_not_count_requirements(self):
        self.final = self.result([self.page(), self.page("# 계약\n", role="contract", source=0)],
                                 remaining=["다른 문서"])
        ref = self.query("--max-documents", "1")["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_changed")
        saved = self.approve("--max-documents", "1")
        self.assertTrue(self.query("--max-documents", "1", code=0)["reused"])
        self.args = self.args[:3]
        self.assertEqual(len(self.query("--draft", "1", code=0)["documents"]), 2)
        self.assertEqual(self.query("--resume", "1", code=0)["manuscript"], saved["manuscript"])
        self.assertEqual(self.send.call_count, 3)

    def test_changed_source_between_calls_stops_before_writing(self):
        def edit(*args):
            self.code.write_bytes(b"other = True\n")
            return self.respond(*args)

        self.send.side_effect = edit
        self.assertEqual(self.approve(code=3)["reason"], "source_changed")
        self.send.assert_called_once()

    def test_model_policy_change_never_sends_the_next_request(self):
        request = self.query()
        self.policy.side_effect = [self.policy.return_value, self.policy.return_value, Policy("other", ())]
        result = self.query("--approve-analysis", request["analysis_ref"])
        self.assertEqual(result["reason"], "analysis_changed")
        self.send.assert_called_once()

    def test_single_chat_consent_does_not_authorize_scope_and_next_direct_request_can_continue(self):
        self.args = self.args[:-2] + ["--chat"]
        ctx = ModelContext("simple-engine", None, "설정", "account", "thread")
        for name in ("reconstruct", "requirements"):
            self.enterContext(patch(f"oneploom.commands.{name}.read_model_catalog", return_value=replace(CATALOG, context=ctx)))
        self.approve("--requirements")
        self.assertEqual(self.query()["required"], "analysis_consent")
        self.approve()
        self.code.write_bytes(b"limit = 100\n# next\n")
        following = self.query(code=0)
        self.assertEqual(following["required"], "continue_analysis")
        again = self.query("--continue-analysis", following["analysis_ref"], code=0)
        self.assertEqual(again["usage"]["requests"], 3)
        self.assertEqual(self.send.call_count, 9)

    def test_current_only_chat_permission_cannot_be_exchanged_for_future_history(self):
        self.args = self.args[:-2] + ["--chat"]
        ctx = ModelContext("simple-engine", None, "설정", "account", "thread")
        for name in ("reconstruct", "requirements"):
            self.enterContext(patch(f"oneploom.commands.{name}.read_model_catalog", return_value=replace(CATALOG, context=ctx)))
        current = self.query("--no-history")
        self.assertEqual(self.query("--approve-analysis", current["analysis_ref"])["reason"], "analysis_changed")
        self.send.assert_not_called()
        self.approve("--no-history")
        self.code.write_bytes(b"limit = 100\n# next\n")
        self.assertEqual(self.query("--no-history", code=0)["required"], "continue_analysis")
        self.assertEqual(self.query()["required"], "analysis_consent")

    def test_terminal_cancels_by_default_and_only_prompts_once_for_all_candidates(self):
        self.policy.return_value = Policy("policy", (), "a" * 64, ("SessionStart · .codex/team.py",))
        cancelled = self.query(terminal=Terminal("\n"), code=4)
        self.assertIn("Enter=취소", cancelled)
        self.send.assert_not_called()
        output = self.query(terminal=Terminal("y\n"), code=0)
        self.assertEqual(output.count(".codex/team.py"), 1)
        self.assertEqual(output.count("Enter=취소"), 1)
        self.assertEqual(self.send.call_count, 3)
        self.assertIn("--draft 1", output)
        self.assertIn("초안", output)

    def test_specific_document_selection_rejects_new_role_and_preserves_saved_revision(self):
        result = self.approve("--document", "rules.md")
        self.args = self.args[:3]
        changed = self.result([self.page("# 추가\n", source=0, role="decision")])
        self.assertEqual(self.correct(result, changed, code=3)["reason"], "manuscript_target")
        self.assertEqual(self.query("--review", "1", code=0)["manuscript"], self.final)
        self.assertEqual(self.send.call_count, 3)

    def test_local_corrections_do_not_enter_later_analysis(self):
        first = self.analyze()
        request = self.args
        self.args = request[:3]
        self.correct(first, self.result([self.page("# Api\nLOCAL_ANSWER\n")]))
        self.args = request
        self.code.write_bytes(b"changed = True\n")
        self.analyze()
        for call in self.send.call_args_list:
            self.assertNotIn(b"LOCAL_ANSWER", call.args[-1])
