"""검증용 응답으로 실제 명령, DB와 대화별 동의 경계를 검사한다."""

from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from oneploom.codex.analysis import Policy
from oneploom.codex.model_context import ModelContext
from oneploom.wiki import details
from tests.commands.requirements_fixture import RequirementsFixture
from tests.commands.test_reconstruction_plan import CATALOG
from tests.test_cli import Terminal


class DocumentAnalysisTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")
        self.policy.return_value = Policy("policy", (), "a" * 64)
        self.routes = {"routes": [
            {"target": i, "status": "needed" if i <= 2 else "insufficient",
             "reason": "구조와 값의 계약을 확인합니다." if i <= 2 else "직접 기록 없음",
             "sources": [1] if i <= 2 else [], "related": [1] if i <= 2 else [], "owner": 0, "standalone": i == 2}
            for i, _ in enumerate(details.CORE, 1)]}
        self.document_result = {"items": [{**self.candidate["items"][0], "related": [1]}]}
        self.send.side_effect = self.respond

    def respond(self, *args):
        schema, prompt = args[-2:]
        self.assertNotIn(b"EXCLUDED_", prompt)
        self.assertNotIn(b"LOCAL_ANSWER", prompt)
        if "source_checks" in schema["properties"]:
            return self.candidate, {"input_tokens": 5}
        if schema == details.ROUTING:
            return self.routes, {"input_tokens": 4}
        self.assert_document_request(schema, prompt)
        self.assertNotIn(b"rules.md", prompt)
        return self.document_result, {"input_tokens": 2}

    def approve(self, *flags, code=0):
        ref = self.query(*flags)["analysis_ref"]
        return self.query(*flags, "--approve-analysis", ref, code=code)

    def test_empty_documents_remain_for_review_without_another_request(self):
        self.document_result = {"items": []}
        result = self.approve()
        self.assertEqual(result["details"]["unconfirmed"], [])
        self.assertEqual(result["completion"]["held_documents"], [1, 2])
        self.assertEqual(result["completion"]["status"], "needs_review")
        self.assertEqual(self.query(code=0)["details"]["run_usage"]["requests"], 0)
        self.args = self.args[:3] + ["--draft", str(result["record"]["id"])]
        plan = self.query(code=0)
        self.assertEqual(plan["empty_documents"], [{"unit": 1, "roles": ["architecture"]},
                                                   {"unit": 2, "roles": ["contract"]}])
        self.assertFalse(plan["documents"])
        message = self.query(terminal=Terminal(), code=0)
        self.assertIn("contract에 복원할 문장이 없습니다", message)
        self.assertIn("--review", message)
        self.assertEqual(self.send.call_count, 4)

    def test_whole_wiki_uses_registered_roles_but_never_sends_a_nested_map(self):
        self.args = [a for a in self.args if a not in ("--feature", "primary")]
        self.write_json(self.mapping, {"maps": ["sections.json"]})
        self.write_json(self.wiki / "sections.json", {"entries": [
            dict(root="wiki", role="contract", scope="common", path="rules.md")]})
        self.document.write_bytes(b"# Contract\n100\n")
        (self.wiki / "notes.md").write_bytes(b"Existing note")
        offer = self.query()
        self.assertEqual({s["path"] for s in offer["sources"] if s["root"] == "wiki"}, {"rules.md", "notes.md"})

        def respond(*args):
            schema, prompt = args[-2:]
            self.assertNotIn(b"sections.json", prompt)
            self.assertNotIn(b'"entries"', prompt)
            if schema != details.ROUTING:
                return self.respond(*args)
            data = json.loads(prompt[prompt.index(b'{"targets":'):])
            owner = next(s["source"] for s in data["sources"] if s["path"] == "rules.md")
            contract, = [g for g in data["targets"] if g["role"] == "contract"]
            self.assertEqual(contract["existing"], [owner])
            return {"routes": [dict(target=g["target"], owner=owner if g == contract else 0,
                                    status="covered" if g == contract else "insufficient", standalone=False,
                                    sources=[], related=[1] if g == contract else [], reason="기존 계약 확인")
                               for g in data["targets"]]}, None

        self.send.side_effect = respond
        result = self.query("--approve-analysis", offer["analysis_ref"], code=0)
        self.assertEqual(result["details"]["unlinked_requirements"], [])
        self.assertEqual(self.send.call_count, 2)

    def test_first_interrupted_full_request_reopens_without_transmission(self):
        self.send.side_effect = KeyboardInterrupt
        self.approve("--no-history", "--max-documents", "1", code=4)
        self.args = self.args[:3] + ["--resume"]
        row, = self.query(code=0)["records"]
        self.assertTrue(row["first_pending"])
        self.assertEqual(row["features"], ["primary"])
        result = self.query(str(row["id"]))
        self.assertEqual(result["required"], "check_previous_attempt")
        self.assertIn("상세 복원", result["message"])
        self.assertEqual(result["max_documents"], 1)
        self.assertIsNone(result["history"])
        self.assertNotIn("--requirements", result["message"])
        self.assertEqual(result["excludes"], ["primary/skip.py"])
        self.send.assert_called_once()
        self.code.write_text("limit = 250")
        self.assertEqual(self.query(str(row["id"]))["reason"], "resume_source_changed")
        self.send.assert_called_once()

    def test_retry_of_first_request_keeps_unstarted_document_selection_visible(self):
        self.send.side_effect = KeyboardInterrupt
        self.approve(code=4)
        self.send.side_effect = self.respond
        retried = self.approve("--retry")
        self.assertEqual(retried["details"]["remaining"], [0])
        original = self.args
        self.args = self.args[:3]
        row, = self.query("--resume", code=0)["records"]
        self.assertTrue(row["analysis_pending"])
        for action in ("--review", "--resume", "--draft"):
            with self.subTest(action=action):
                result = self.query(action, "1", code=0)
                self.assertEqual(result["completion"]["status"], "incomplete")
                self.assertEqual(result["completion"]["remaining"], [0])
        self.assertEqual(self.send.call_count, 2)
        self.args = original
        continued = self.approve()
        self.assertEqual(continued["details"]["started"], [0, 1, 2])
        self.assertEqual(self.send.call_count, 5)
        self.args = self.args[:3]
        self.assertFalse(self.query("--resume", code=0)["records"][0]["analysis_pending"])

    def test_full_scope_preserves_one_call_consent_and_reuses_original_candidate(self):
        single = self.query("--requirements")
        full = self.query()
        self.assertIn("여러 번", full["conditions"])
        self.assertNotEqual(single["analysis_ref"], full["analysis_ref"])
        for flags, request in (([], single), (["--requirements"], full)):
            result = self.query(*flags, "--approve-analysis", request["analysis_ref"])
            self.assertEqual(result["reason"], "analysis_changed")
        self.send.assert_not_called()
        first = self.query("--requirements", "--approve-analysis", single["analysis_ref"], code=0)
        self.send.assert_called_once()
        files = self.code.read_bytes(), self.document.read_bytes(), self.mapping.read_bytes()
        result = self.approve()
        self.assertEqual(result["record"], first["record"])
        self.assertTrue(result["reused"])
        details_result = result["details"]
        self.assertEqual(details_result["started"], [0, 1, 2])
        self.assertEqual(details_result["run_usage"], {"requests": 3, "input_tokens": 8,
                                                       "output_tokens": None, "cached_input_tokens": None})
        self.assertEqual(len(details_result["documents"]), 2)
        self.assertEqual(details_result["remaining"], [])
        self.assertFalse(details_result["documents"][0]["items"][0]["held"])
        before = self.files()
        reused = self.query(code=0)["details"]
        self.assertEqual(reused["started"], [])
        self.assertEqual(reused["run_usage"]["requests"], 0)
        self.args = self.args[:3]
        local = self.query("--review", "1", code=0)
        self.assertTrue(all(d["reused"] for d in local["details"]["documents"]))
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(self.files(), before)
        self.assertEqual((self.code.read_bytes(), self.document.read_bytes(), self.mapping.read_bytes()), files)

    def test_limit_binds_consent_and_replay_cannot_start_another_batch(self):
        limit = ["--max-documents", "1"]
        ref = self.query(*limit)["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_changed")
        first = self.query(*limit, "--approve-analysis", ref, code=0)
        self.assertEqual(first["details"]["started"], [0, 1])
        self.assertEqual(first["details"]["remaining"], [2])
        self.assertFalse(first["details"]["comparison"]["missing_links"])
        original = self.args
        self.args = self.args[:3]
        self.assertTrue(self.query("--resume", code=0)["records"][0]["analysis_pending"])
        self.args = original
        self.assertEqual(self.query(*limit, "--approve-analysis", ref)["reason"], "analysis_changed")
        self.assertEqual(self.send.call_count, 3)
        second = self.approve(*limit)
        self.assertEqual(second["details"]["started"], [2])
        self.assertEqual([d["reused"] for d in second["details"]["documents"]], [True, False])
        self.assertEqual(self.send.call_count, 4)
        self.args = self.args[:3]
        self.assertFalse(self.query("--resume", code=0)["records"][0]["analysis_pending"])

    def test_interruption_requires_exactly_one_explicit_retry(self):
        self.send.side_effect = [(self.candidate, None), (self.routes, None), KeyboardInterrupt]
        self.approve(code=4)
        held = self.query()
        self.assertEqual(held["details"]["unconfirmed"], [1])
        self.assertEqual(held["required"], "check_previous_attempt")
        self.assertEqual(self.send.call_count, 3)
        self.send.side_effect = self.respond
        retried = self.approve("--retry")
        self.assertEqual(retried["details"]["started"], [1])
        self.assertEqual(retried["details"]["remaining"], [2])
        self.assertEqual(self.query("--retry")["reason"], "retry_unavailable")
        self.assertEqual(self.approve()["details"]["started"], [2])
        self.assertEqual(self.send.call_count, 5)

    def test_invalid_plan_keeps_review_does_not_invent_remaining_documents(self):
        self.routes["routes"].pop()
        failure = self.approve(code=3)
        self.assertEqual(failure["reason"], "invalid_document_candidate")
        self.assertEqual(failure["details"]["unconfirmed"], [0])
        self.assertEqual(self.query()["required"], "check_previous_attempt")
        self.assertEqual(self.send.call_count, 2)
        self.args = self.args[:3]
        self.assertEqual(self.query("--review", "1", code=0)["details"]["remaining"], [0])

    def test_changed_source_between_calls_preserves_candidate_without_next_send(self):
        def change(*args):
            data = self.respond(*args)
            if args[-2] == details.ROUTING:
                self.code.write_bytes(b"limit = 300\n")
            return data
        self.send.side_effect = change
        result = self.approve(code=3)
        self.assertEqual(result["reason"], "source_changed")
        self.assertEqual(self.send.call_count, 2)
        self.code.write_bytes(b"limit = 100\n")
        self.assertEqual(self.approve()["details"]["started"], [1, 2])

    def test_model_policy_change_never_sends_the_next_request(self):
        request = self.query()
        self.policy.side_effect = [self.policy.return_value, Policy("other", ())]
        result = self.query("--approve-analysis", request["analysis_ref"])
        self.assertEqual(result["reason"], "analysis_changed")
        self.assertEqual(result["details"]["remaining"], [0])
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
        self.assertEqual(again["details"]["started"], [0, 1, 2])
        self.assertEqual(self.send.call_count, 8)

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
        self.assertEqual(self.send.call_count, 4)
        self.assertIn("기록 1", output)
        self.assertIn("새 후보", output)

    def test_selected_requirement_document_does_not_add_another_role(self):
        result = self.approve("--document", "rules.md")
        self.assertEqual(result["details"]["remaining"], [])
        self.assertEqual(result["details"]["coverage"], [])
        self.assertEqual(result["details"]["started"], [])
        self.send.assert_called_once()

    def test_new_feature_sections_are_one_document_and_conflicts_are_checked_by_line(self):
        self.routes["routes"][1]["standalone"] = False
        self.candidate["items"].append({
            "basis": "conflict", "statement": "기준 확인 필요",
            "evidence": [{"source": 1, "line": 1, "quote": "100"},
                         {"source": 2, "line": 2, "quote": "100"}]})
        result = self.approve()
        doc, = result["details"]["documents"]
        self.assertEqual([goal["role"] for goal in doc["targets"]], ["architecture", "contract"])
        self.assertEqual(doc["items"][0]["held_for"], [2])
        self.assertEqual(result["details"]["comparison"], {"missing_links": [], "conflicts": []})
        self.assertEqual(self.send.call_count, 3)

    def test_local_corrections_cannot_enter_detail_prompts(self):
        first = self.approve("--requirements")
        previous = self.args
        self.args = self.args[:3]
        response = {"review_ref": first["review_ref"], "changes": [
            {"action": "correct", "item": 1, "text": "LOCAL_ANSWER"}]}
        self.query("--review", "1", "--input", "-", body=json.dumps(response), code=0)
        self.args = previous
        result = self.approve()
        self.assertEqual(result["details"]["documents"][0]["items"][0]["held_for"], [1])

    def test_tampered_record_cannot_be_reused_or_replaced(self):
        self.approve()
        with self.tx(write=True) as db:
            db.execute("UPDATE document_analyses SET candidate='{}' WHERE unit=1")
        self.assertEqual(self.query()["reason"], "invalid_analysis_record")
        self.assertEqual(self.send.call_count, 4)
