import contextlib
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from oneploom.codex.analysis import Policy
from oneploom.codex.model_context import ModelContext
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.installation.edit_records import FileEditJournal
from oneploom.installation.editing import apply_file_edit
from oneploom.plans.models import DecisionRequest, PlanChange, PlanUnit, TaskPlan, VerificationPlan
from oneploom.plans.review import read_review, save_review
from oneploom.plans.store import prepare_plan
from oneploom.platforms.windows import files
from oneploom.projects.loading import load_connection
from oneploom.wiki.analysis_store import AnalysisStore
from tests.commands.test_reconstruction_plan import CATALOG
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


class RequirementsArgumentsTests(unittest.TestCase):
    def test_number_only_review_cannot_override_parts_of_a_saved_selection(self):
        for options in ([], ["7", "--feature", "primary"], ["7", "--document", "rules.md"],
                        ["7", "--exclude", "private"]):
            with self.subTest(options=options), self.assertRaises(Problem) as failure:
                parse_args(["reconstruct", "--review", *options])
            self.assertEqual(failure.exception.reason, "scope_required")

    def test_resume_cannot_change_selection_or_start_an_analysis(self):
        for options in (["--scope", "."], ["--feature", "core"], ["--exclude", "tmp"],
                        ["--review"], ["--retry"], ["--requirements"], ["--json", "--chat"],
                        ["--edit"], ["--input", "-", "--json"], ["--resume", "1"],
                        ["0"], ["-1"], ["10000밀리초"], [str(2**63)], ["1", "--recheck", "1"]):
            with self.subTest(options=options), self.assertRaises(Problem):
                parse_args(["reconstruct", "--resume", *options])

    def test_recheck_needs_one_received_record_number_in_requirements_mode(self):
        for options in (["--review", "--recheck", "1"], ["--plan", "--recheck", "1"],
                        ["--requirements", "--recheck", "0"], ["--requirements", "--recheck", "-1"],
                        ["--requirements", "--recheck", "1", "--recheck", "2"]):
            with self.subTest(options=options), self.assertRaises(Problem):
                parse_args(["reconstruct", "--scope", ".", *options])

    def test_local_review_and_retry_cannot_be_combined_with_unrelated_actions(self):
        review = ["reconstruct", "--scope", ".", "--review"]
        for invalid in (["--retry"], ["--requirements"], ["--chat", "--json"], ["--review"],
                        ["--model-id", "simple"], ["--summary"], ["--history", "1"], ["--max-documents", "1"],
                        ["--", "--profile=example"], ["-1"], ["0"], [str(2**63)], ["abc"], ["list"]):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                parse_args([*review, *invalid])
        for invalid in (["--plan", "--retry"], ["--requirements", "--chat", "--json", "--retry",
                                               "--continue-analysis", "ref"]):
            with self.assertRaises(Problem):
                parse_args(["reconstruct", "--scope", ".", *invalid])

    def test_edit_or_input_is_only_valid_with_local_review(self):
        for flags in (["--edit"], ["--review", "--edit", "--json"], ["--review", "--input", "-"],
                      ["--review", "--json", "--input", "file"], ["--review", "--json", "--input", "-", "--input", "-"],
                      ["--json", "--input", "-"], ["--requirements", "--edit"]):
            with self.subTest(flags=flags), self.assertRaises(Problem):
                parse_args(["reconstruct", "--scope", ".", *flags])

    def test_chat_approval_cannot_be_used_from_an_unrelated_mode(self):
        flags = ["--requirements", "--scope", ".", "--json", "--continue-analysis", "ref"]
        for invalid in (flags, [*flags, "--chat", "--approve-analysis", "ref"], ["--chat", "--models"],
                        [*flags, "--chat", "--confirm-chat-hooks"], ["--inspect", "--scope", ".", "--confirm-chat-hooks"],
                        ["--preview", "--json", "--chat"], ["--set-chat-model", "--scope", ".", "--json"]):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                parse_args(["reconstruct", *invalid])

    def test_requires_scope_and_distinct_analysis_consent(self):
        for flags in (["--requirements"], ["--requirements", "--scope", ".", "--summary"],
                      ["--requirements", "--scope", ".", "--history", "1"],
                      ["--requirements", "--scope", ".", "--approve-analysis", "x"],
                      ["--plan", "--scope", ".", "--approve-analysis", "x", "--json"],
                      ["--requirements", "--scope", ".", "--json", "--approve-analysis", "a",
                       "--approve-analysis", "b"]):
            with self.subTest(flags=flags), self.assertRaises(Problem):
                parse_args(["reconstruct", *flags])


@unittest.skipUnless(os.name == "nt", "Windows 프로젝트 상태 DB와 Git 제외")
class RequirementsCommandTests(RequirementsFixture, unittest.TestCase):
    def chat_catalog(self):
        self.args = self.args[:-2] + ["--chat"]
        self.policy.return_value = Policy("policy", (), "a" * 64)
        context = ModelContext("second-engine", "large", "대화에 마지막으로 저장된 설정", "account-A", "thread-A")
        self.lookup = self.enterContext(patch("oneploom.commands.reconstruct.read_model_catalog",
                                              return_value=replace(CATALOG, context=context)))
        return self.lookup.return_value

    def test_same_chat_and_resume_use_notice_only_for_fresh_requests(self):
        catalog = self.chat_catalog()
        first = self.query()
        self.assertEqual(first["required"], "analysis_consent")
        self.assertEqual(first["analysis"]["effort"], "large")
        for instruction in ("복원 모델 목록", "이번 복원만", "앞으로 이 대화", "Codex 설정"):
            self.assertIn(instruction, first["model_help"])
        self.assertNotIn("thread-A", str(first))
        self.assertNotIn("account-A", str(first))
        self.assertEqual(self.query("--continue-analysis", first["analysis_ref"])["reason"], "analysis_changed")
        self.send.assert_not_called()
        self.query("--approve-analysis", first["analysis_ref"], code=0)
        groups = self.root / "groups"
        groups.mkdir()
        (groups / "item.py").write_bytes(b"limit = 100\n")
        self.args[self.args.index("--scope") + 1] = str(groups)
        self.lookup.return_value = replace(catalog, context=replace(catalog.context, model="first", effort="suggested"))
        second = self.query(code=0)
        self.assertEqual(second["required"], "continue_analysis")
        self.assertNotIn("model_help", second)
        self.assertNotIn("chat_consent", second)
        self.assertNotIn("별도 동의가 필요", second["conditions"])
        self.assertEqual(second["analysis"]["model_id"], "second")
        self.send.assert_called_once()
        self.assertEqual(self.query("--continue-analysis", first["analysis_ref"])["reason"], "analysis_changed")
        self.query("--continue-analysis", second["analysis_ref"], code=0)
        self.assertEqual(self.send.call_count, 2)

    def test_startup_role_and_transfer_are_confirmed_together_and_reused_only_while_unchanged(self):
        self.chat_catalog()
        hooks = ("SessionStart (startup) · hooks.json · .codex/team.py",)
        self.policy.return_value = Policy("one", (), "a" * 64, hooks)
        notice = self.query()
        self.assertEqual(notice["chat_hooks"], list(hooks))
        self.assertIn("필수", notice["hook_review"])
        self.assertIn("--confirm-chat-hooks", notice["hook_confirmation"])
        approve = ("--approve-analysis", notice["analysis_ref"])
        self.assertEqual(self.query(*approve)["reason"], "chat_hooks_unconfirmed")
        self.send.assert_not_called()
        self.query(*approve, "--confirm-chat-hooks", code=0)
        self.code.write_bytes(b"limit = 100\n# updated")
        next_request = self.query(code=0)
        self.assertEqual(next_request["required"], "continue_analysis")
        self.assertNotIn("hook_review", next_request)
        self.policy.return_value = Policy("two", (), "b" * 64, hooks)
        rejected = self.query("--continue-analysis", next_request["analysis_ref"])
        self.assertEqual(rejected["reason"], "analysis_changed")
        self.assertEqual(self.query()["required"], "analysis_consent")
        self.send.assert_called_once()

    def test_terminal_default_cancels_startup_review_and_one_answer_can_complete_it(self):
        self.policy.return_value = Policy("one", (), "a" * 64, ("SessionStart · .codex/team.py",))
        text = self.query(terminal=Terminal("\n"), code=4)
        self.assertIn(".codex/team.py", text)
        self.assertIn("일반 대화용 알림", text)
        self.assertEqual(text.count("Enter=취소"), 1)
        self.send.assert_not_called()
        self.query(terminal=Terminal("y\n"), code=0)
        self.send.assert_called_once()

    def test_windows_context_request_identifies_each_effect_without_executing_it(self):
        self.chat_catalog()
        self.args = self.args[:3]
        original = self.files()
        self.lookup.side_effect = Problem("codex_user_context_required", "원래 환경을 확인하세요.", 3)
        scope = ["--chat", "--scope", str(self.code)]
        cases = [
            (["--models", "--chat"], "lookup"),
            (["--plan", *scope], "lookup"),
            (["--requirements", *scope], "lookup"),
            (["--set-chat-model", "--model-id", "first"], "set_chat_model"),
            (["--set-chat-model"], "reset_chat_model"),
            (["--requirements", *scope, "--approve-analysis", "private-ref"], "analysis"),
            (["--requirements", *scope, "--continue-analysis", "private-ref"], "analysis"),
        ]
        for flags, action in cases:
            with self.subTest(action=action, flags=flags):
                result = self.query(*flags)
                self.assertEqual(result["required"], "user_context")
                self.assertEqual(result["context_action"], action)
                self.assertNotIn("private-ref", str(result))
                self.assertEqual("같은 조회" in result["message"], action == "lookup")
                if action.endswith("chat_model"):
                    self.assertIn("별도", result["message"])
                    self.assertIn("저장" if action == "set_chat_model" else "복귀", result["message"])
        self.assertEqual(self.lookup.call_count, len(cases))
        self.policy.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.files(), original)

    def test_model_change_only_and_one_time_override_do_not_grant_consent(self):
        self.chat_catalog()
        request, self.args = self.args, self.args[:3]
        self.query("--set-chat-model", "--model-id", "first", code=0)
        listed = self.query("--models", "--chat", code=0)
        self.assertEqual(listed["analysis"]["model_id"], "first")
        self.assertNotIn("account-A", str(listed))
        self.send.assert_not_called()
        self.args = request
        once = self.query("--model-id", "simple")
        self.assertEqual(once["required"], "analysis_consent")
        self.assertEqual(once["model_scope"], "once")
        self.query("--model-id", "simple", "--approve-analysis", once["analysis_ref"], code=0)
        following = self.query(code=0)
        self.assertEqual(following["required"], "continue_analysis")
        self.assertEqual(following["analysis"]["model_id"], "first")
        self.args = self.args[:3]
        reset = self.query("--set-chat-model", code=0)
        self.assertEqual(reset["analysis"]["model_id"], "second")
        self.send.assert_called_once()

    def test_another_thread_or_changed_policy_requires_separate_approval(self):
        catalog = self.chat_catalog()
        first = self.query()
        self.query("--approve-analysis", first["analysis_ref"], code=0)
        self.code.write_bytes(b"limit = 200\n")
        notice = self.query(code=0)
        self.lookup.return_value = replace(catalog, context=replace(catalog.context, thread_key="thread-B"))
        self.assertEqual(self.query()["required"], "analysis_consent")
        self.assertEqual(self.query("--continue-analysis", notice["analysis_ref"])["reason"], "analysis_changed")
        self.lookup.return_value = catalog
        self.policy.return_value = Policy("other", (), "b" * 64)
        self.assertEqual(self.query()["required"], "analysis_consent")
        self.send.assert_called_once()

    def test_display_name_change_does_not_trigger_new_analysis(self):
        catalog = self.chat_catalog()
        first = self.query()
        self.query("--approve-analysis", first["analysis_ref"], code=0)
        models = tuple(replace(m, name="Updated") for m in catalog.models)
        self.lookup.return_value = replace(catalog, models=models)
        result = self.query(code=0)
        self.assertTrue(result["reused"])
        self.assertEqual(result["analysis"]["name"], "Updated")
        self.send.assert_called_once()

    def test_local_review_is_independent_of_codex_and_preserves_source_boundaries(self):
        ref = self.query()["analysis_ref"]
        original = self.query("--approve-analysis", ref, code=0)
        self.use_local_review()
        before = self.files()
        review = self.query(code=0)
        self.assertEqual(review["analysis"]["model_id"], "simple")
        self.assertTrue(review["record"]["received"])
        for key in ("review", "items", "usage", "analysis_ref"):
            self.assertEqual(review[key], original[key])
        self.assertIn("분석 당시", self.query(terminal=Terminal(""), code=0))
        self.assertEqual(before, self.files())
        self.assertEqual(self.query("--exclude", str(self.code.parent / "AGENTS.md"))["reason"], "review_not_found")
        self.code.write_bytes(b"limit = 900\n")
        self.assertEqual(self.query()["reason"], "review_not_found")
        self.code.write_bytes(b"limit = 100\n")
        self.document.write_bytes(b"# Api\n200\n# Extra\nEXCLUDED_SECOND\n")
        self.assertEqual(self.query()["reason"], "review_not_found")
        self.send.assert_called_once()

    def test_mixed_models_require_selecting_a_record_and_detect_changed_metadata(self):
        ref = self.query()["analysis_ref"]
        self.query("--approve-analysis", ref, code=0)
        self.args[-1] = "second"
        second = self.query("--effort", "small")["analysis_ref"]
        self.query("--effort", "small", "--approve-analysis", second, code=0)
        self.use_local_review()
        records = self.query()
        self.assertEqual(records["required"], "review_id")
        self.assertNotIn("items", records)
        first = next(r for r in records["records"] if r["model_id"] == "simple")
        selected = self.query(str(first["id"]), code=0)
        self.assertEqual(selected["analysis_ref"], ref)
        self.assertEqual(self.query("9999")["reason"], "review_not_found")
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET model_name='Changed'")
        self.assertEqual(self.query(str(first["id"]))["reason"], "invalid_analysis_record")
        self.assertEqual(self.send.call_count, 2)

    def approved_edit(self, first, path, body, *, apply=True):
        identifier = str(uuid4())
        target = self.wiki_target(self.wiki)
        request = {"operation": "wiki.reconstruct", "analysis_id": first["record"]["id"],
                   "analysis_ref": first["analysis_ref"]}
        task = TaskPlan(identifier, identifier + "-plan", target, request, "문서 반영", {}, {})
        before = asdict(files.observe_file(path)) if path.exists() else None
        change = PlanChange("document", 0, "modify" if before else "create",
                            {"role": "requirements", "path": path.name, "before": before,
                             "after_sha256": sha256(body).hexdigest(), "after_size": len(body)})
        unit = PlanUnit("primary", "required", "not_required", "not_required", {}, (change,))
        decision = identifier + "-decision"
        with self.tx(write=True) as db:
            prepare_plan(db, task, revision=0, units=(unit,),
                         verification=VerificationPlan(identifier + "-checks", "파일 검사", {}, {}, ()))
            review = read_review(db, [identifier], operation="wiki.reconstruct")
            save_review(db, review, [DecisionRequest(decision, identifier, task.plan_id)],
                        decision="approved", evidence={"channel": "terminal", "response": "y"})
        journal = FileEditJournal.start(self.path.parent, self.root, review, decision_id=decision, change_id="document")
        if apply:
            apply_file_edit(journal, body)
        return journal

    def test_resume_after_two_approved_edits_keeps_citations_and_accepts_the_remaining_answer(self):
        first = self.reviewed_fixture()
        number = str(first["record"]["id"])
        args = self.args
        self.args = self.args[:3] + ["--resume"]
        self.query(number, terminal=Terminal("확인 1 2\n보류 3 4\n저장\n"), code=0)
        body = self.document.read_bytes().replace(b"100", b"Limit: 100")
        self.approved_edit(first, self.document, body)
        latest = body.replace(b"Limit:", b"Limit in ms:")
        self.approved_edit(first, self.document, latest)
        resumed = self.query(number, code=0)
        self.assertEqual(resumed["items"], first["items"])
        self.assertEqual(resumed["applied_documents"], 1)
        self.assertEqual(resumed["citation_basis"], "before_application")
        reply = {"review_ref": resumed["review_ref"],
                 "changes": [{"action": "correct", "item": 3, "text": "지연 시간은 2,500밀리초입니다."}]}
        after = self.query(number, "--input", "-", body=json.dumps(reply), code=0)
        self.assertEqual(after["feedback"]["draft"]["from_user"], [3])
        self.assertEqual(self.query(code=0)["records"][0]["remaining"], [4])
        self.args = args
        self.assertEqual(self.query(number, code=0)["review_ref"], after["review_ref"])
        self.assertEqual(self.query()["reason"], "review_not_found")
        self.args = args[:3] + ["--review", number]
        by_number = self.query(code=0)
        self.assertEqual(by_number["review_ref"], after["review_ref"])
        self.assertEqual(by_number["citation_basis"], "before_application")
        self.assertEqual(self.document.read_bytes(), latest)
        self.send.assert_called_once()

    def test_resume_requires_the_actual_result_and_verified_original_even_when_text_lengths_match(self):
        first = self.reviewed_fixture()
        number = str(first["record"]["id"])
        self.args = self.args[:3] + ["--resume"]
        body = self.document.read_bytes().replace(b"100", b"100 ms")
        journal = self.approved_edit(first, self.document, body, apply=False)
        self.assertEqual(self.query(number)["reason"], "document_write_pending")
        self.args[-1] = "--review"
        self.assertEqual(self.query(number)["reason"], "document_write_pending")
        self.args[-1] = "--resume"
        apply_file_edit(journal, body)
        self.document.write_bytes(body.replace(b"100", b"101"))
        self.assertEqual(self.query(number)["reason"], "resume_source_changed")
        self.document.write_bytes(body)
        _, progress, _ = journal.record()
        backup = journal.state_root / progress["directory"] / "before"
        backup.write_bytes(backup.read_bytes().replace(b"100", b"101"))
        self.assertEqual(self.query(number)["reason"], "edit_backup_changed")
        self.assertEqual(self.document.read_bytes(), body)
        self.send.assert_called_once()

    def test_resume_does_not_adopt_an_edit_from_a_different_analysis(self):
        first = self.reviewed_fixture()
        self.approved_edit({**first, "analysis_ref": "a" * 64}, self.document,
                           self.document.read_bytes().replace(b"100", b"100 ms"))
        self.args = self.args[:3] + ["--resume"]
        self.assertEqual(self.query(str(first["record"]["id"]))["reason"], "resume_source_changed")
        self.send.assert_called_once()

    def test_resume_excludes_own_new_document_only_from_original_evidence(self):
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        first = self.reviewed_fixture()
        number = str(first["record"]["id"])
        self.args = self.args[:3] + ["--resume"]
        created = self.wiki / "new.md"
        self.approved_edit(first, created, b"# Newly documented\n")
        self.assertEqual(self.query(number, code=0)["items"], first["items"])
        created.write_bytes(b"# Edited by the team\n")
        self.assertEqual(self.query(number)["reason"], "resume_source_changed")
        self.send.assert_called_once()

    def test_resume_discovers_open_questions_and_keeps_original_scope_from_another_folder(self):
        self.args.extend(["--document", "rules.md", "--max-documents", "2"])
        self.args.extend(["--exclude", str(self.wiki / "private.md")])
        first = self.reviewed_fixture()
        self.args = self.args[:3] + ["--resume"]
        number = first["record"]["id"]
        with contextlib.chdir(self.code.parent):
            listing = self.query(code=0)
            self.assertEqual(listing["records"][0]["remaining"], [1, 2, 3, 4])
            self.assertNotIn("private.md", json.dumps(listing))
            self.assertNotIn("items", listing)
            review = self.query(str(number), code=0)
            self.assertEqual(review["targets"], first["targets"])
            self.assertEqual(review["review_ref"], first["review_ref"])
            original = (self.code.read_bytes(), self.document.read_bytes(), self.mapping.read_bytes())
            changes = [{"item": 3, "action": "correct", "text": "지연 시간은 2,500밀리초입니다."},
                       {"item": 4, "action": "defer"}]
            body = json.dumps({"review_ref": review["review_ref"], "changes": changes})
            result = self.query(str(number), "--input", "-", body=body, code=0)
            self.assertEqual(result["feedback"]["draft"]["from_user"], [3])
            self.assertEqual(result["feedback"]["draft"]["deferred"], [4])
            self.assertEqual(self.query(code=0)["records"][0]["remaining"], [1, 2, 4])
            self.assertEqual(self.query(str(number), "--input", "-", body=body)["reason"], "review_changed")
            self.assertEqual(original, (self.code.read_bytes(), self.document.read_bytes(), self.mapping.read_bytes()))
        self.send.assert_called_once()

    def test_number_reopens_a_completed_review_without_repeating_selection_or_expanding_it(self):
        self.args.extend(["--document", "rules.md", "--max-documents", "2"])
        self.args.extend(["--exclude", str(self.wiki / "private.md")])
        candidate = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(candidate["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--review", number]
        with contextlib.chdir(self.code.parent):
            self.assertEqual(self.query(code=0)["review_ref"], candidate["review_ref"])
            screen = self.query(terminal=Terminal("정정 1 시간은 200밀리초\n저장\n"), code=0)
            self.assertNotIn("검토 명령", screen)
            self.assertEqual(self.query(code=0)["review_ref"], candidate["review_ref"])
            self.query("--edit", terminal=Terminal("확인 1\n저장\n"), code=0)
            reviewed = self.query(code=0)
            self.assertFalse(reviewed["can_resume"])
            self.assertEqual(reviewed["targets"]["max_documents"], 2)
            self.assertEqual(reviewed["targets"]["features"], ["primary"])
            self.assertEqual(reviewed["targets"]["documents"][0]["path"], "rules.md")
            reply = json.dumps({"review_ref": reviewed["review_ref"],
                                "changes": [{"action": "correct", "item": 1, "text": "시간은 120밀리초"}]})
            saved = self.query("--input", "-", body=reply, code=0)
            self.assertEqual(saved["feedback"]["answers"][0]["text"], "시간은 120밀리초")
            self.assertEqual(self.query("--input", "-", body=reply)["reason"], "review_changed")
            self.code.write_bytes(b"limit = 101\n")
            self.assertEqual(self.query()["reason"], "resume_source_changed")
        self.send.assert_called_once()

    def test_resume_blocks_overwriting_accepted_decisions_and_skips_resolved_records(self):
        first = self.reviewed_fixture()
        number = str(first["record"]["id"])
        self.args = self.args[:3] + ["--resume"]
        self.query(number, terminal=Terminal("확인 1 2\n보류 3\n저장\n"), code=0)
        review = self.query(number, code=0)
        self.assertEqual(review["feedback"]["draft"]["deferred"], [3])
        for change in ({"action": "correct", "item": 1, "text": "다른 시간"},
                       {"action": "add", "text": "새 정책"}):
            body = json.dumps({"review_ref": review["review_ref"], "changes": [change]})
            self.assertEqual(self.query(number, "--input", "-", body=body)["reason"], "resume_answer_mismatch")
        screen = self.query(number, terminal=Terminal("정정 3 지연 시간은 2,500밀리초\n남은 항목\nn\n"), code=4)
        self.assertNotIn("기본 시간은 100밀리초", screen)
        self.assertIn("보류 1건", screen)
        self.assertIn("기본 요구 · 정정 4", screen)
        self.assertNotIn("확인 4", screen)
        remaining = screen.split("남은 항목 ·")[-1]
        self.assertIn("보정 적용", remaining)
        self.assertNotIn("지연 시간", remaining)
        self.assertIn("보류 0건", remaining)
        self.assertEqual(self.query(number, code=0)["review_ref"], review["review_ref"])
        self.query(number, terminal=Terminal("정정 3 지연 시간은 2,500밀리초\n정정 4 보정 적용 이후\n저장\n"), code=0)
        self.assertEqual(self.query(code=0)["records"], [])
        self.assertEqual(self.query(number)["reason"], "resume_not_found")
        self.send.assert_called_once()

    def test_resume_rejects_other_connections_and_changed_evidence_without_sending(self):
        first = self.reviewed_fixture()
        number = str(first["record"]["id"])
        self.args = self.args[:3] + ["--resume"]
        self.assertEqual(self.query("999")["reason"], "resume_not_found")
        self.code.write_bytes(b"\xff\xff")
        blocked = self.query(number)
        self.assertEqual(blocked["status"], "needs_input")
        self.assertNotIn("wiki_root", blocked)
        self.assertNotIn("project_root", blocked)
        self.code.write_bytes(b"limit = 101\n")
        self.assertEqual(self.query(number)["reason"], "resume_source_changed")
        internal = self.root / "docs"
        internal.mkdir()
        self.connect_wiki(internal)
        self.assertEqual(self.query(code=0)["records"], [])
        self.assertEqual(self.query(number)["reason"], "resume_not_found")
        self.args[-1] = "--review"
        self.assertEqual(self.query(number)["reason"], "review_not_found")
        self.send.assert_called_once()

    def test_resume_keeps_same_topic_candidates_separate_and_rejects_crossed_answers(self):
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        args = ("--recheck", str(first["record"]["id"]))
        second = self.query(*args, "--approve-analysis", self.query(*args)["analysis_ref"], code=0)
        self.use_local_review()
        self.args = self.args[:3] + ["--resume"]
        records = self.query(code=0)["records"]
        self.assertEqual([entry["id"] for entry in records], [first["record"]["id"], second["record"]["id"]])
        self.assertEqual(records[1]["recheck_of"], records[0]["id"])
        body = json.dumps({"review_ref": first["review_ref"], "changes": [
            {"item": 1, "action": "correct", "text": "10,000밀리초 초과"}]})
        self.assertEqual(self.query(str(records[1]["id"]), "--input", "-", body=body)["reason"], "review_changed")
        self.assertEqual(self.query(code=0)["records"], records)
        self.assertEqual(self.send.call_count, 2)

    def test_resume_does_not_guess_missing_scope_or_trust_changed_scope(self):
        first = self.reviewed_fixture()
        review_args = self.args
        self.args = self.args[:3] + ["--resume"]
        store = AnalysisStore.open(self.root, load_connection(self.root))
        with self.tx() as db:
            ref, body = db.execute("SELECT source_ref, candidate FROM requirement_analyses").fetchone()
        entry, = store.records(ref)
        result = json.loads(body)
        result["scope"]["includes"] = ["../other"]
        text = json.dumps(result)
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET candidate=?,result_sha256=?", (text, entry.digest(text)))
        self.assertEqual(self.query(str(entry.id))["reason"], "invalid_analysis_record")
        del result["scope"]
        text = json.dumps(result)
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET candidate=?,result_sha256=?", (text, entry.digest(text)))
        self.assertEqual(self.query(code=0)["records"], [])
        self.args[-1] = "--review"
        self.assertEqual(self.query(str(entry.id))["reason"], "review_not_found")
        self.args = review_args
        review = self.query(code=0)
        self.assertEqual(review["items"], first["items"])
        self.assertFalse(review["saved_scope"])
        screen = self.query(terminal=Terminal(""), code=0)
        self.assertIn("처음 지정한 --scope", screen)
        self.assertNotIn("--resume", screen)
        self.assertNotIn("--draft", screen)
        self.send.assert_called_once()

    def test_local_review_needs_no_handles_above_project_or_wiki(self):
        first = self.reviewed_fixture()
        original_open = files.open_existing
        opened = set()

        def restricted_open(api, path, **options):
            if path in self.root.parents or path in self.wiki.parents:
                raise Problem("file_access_denied", "작업 폴더의 상위 경로입니다.")
            opened.add(path)
            return original_open(api, path, **options)

        text = "15,000밀리초부터 대기 생략"
        request = {"review_ref": first["review_ref"], "changes": [
            {"action": "correct", "item": 1, "text": text}, {"action": "defer", "item": 3}]}
        with patch.object(files, "open_existing", side_effect=restricted_open):
            self.assertEqual(self.query(code=0)["review_ref"], first["review_ref"])
            saved = self.query("--input", "-", body=json.dumps(request, ensure_ascii=False), code=0)
            answers = self.query(code=0)["feedback"]["answers"]
        self.assertEqual(saved["feedback"]["answers"], answers)
        self.assertEqual(answers[0]["text"], text)
        self.assertEqual(answers[1]["decision"], "deferred")
        self.assertTrue({self.root, self.wiki, self.path.parent, self.path, self.root / ".gitignore"} <= opened)
        self.send.assert_called_once()

    def test_record_answers_without_modifying_analysis_or_wiki(self):
        first = self.reviewed_fixture()
        wiki = self.document.read_bytes()
        request = {"review_ref": first["review_ref"], "confirm_remaining": True, "changes": [
            {"action": "correct", "item": 1, "text": "예외 시간은 90밀리초입니다."},
            {"action": "defer", "item": 3}, {"action": "add", "text": "시간은 밀리초 단위입니다."}]}
        response = self.query("--input", "-", body=json.dumps(request), code=0)
        self.assertNotEqual(first["review_ref"], response["review_ref"])
        self.assertEqual(first["analysis_ref"], response["analysis_ref"])
        self.assertEqual(first["items"], response["items"])
        answers = response["feedback"]["answers"]
        self.assertEqual([a["decision"] for a in answers], ["corrected", "confirmed", "deferred", "added"])
        self.assertEqual([a["item"] for a in answers], [1, 2, 3, 5])
        self.assertEqual(response["feedback"]["counts"]["pending"], 1)
        self.assertEqual(answers[0]["text"], request["changes"][0]["text"])
        self.assertEqual(response["feedback"]["draft"], {
            "from_candidate": [2], "from_user": [1, 5], "compare": [], "pending": [4], "deferred": [3]})
        self.assertEqual(response["targets"]["goal"], "all_core")
        self.assertEqual(response["targets"]["features"], ["primary"])
        self.assertEqual(len(response["items"]), 4)
        self.assertEqual(self.query("--input", "-", body=json.dumps(request))["reason"], "review_changed")
        self.assertEqual(self.query(code=0)["feedback"], response["feedback"])
        self.assertEqual(wiki, self.document.read_bytes())
        self.send.assert_called_once()

    def test_terminal_edits_save_one_revision_and_cancel_discards_draft(self):
        original = self.reviewed_fixture()
        for cancel in ("n\n", "N\n", ""):
            self.query("--edit", terminal=Terminal("보류 1\n" + cancel), code=4)
            self.assertEqual(self.query(code=0)["review_ref"], original["review_ref"])
        command = Terminal("확인 3\n정정 3 15,000밀리초 이상 대기 생략\n추가 예외 별도\n보류 1 4\n나머지 확인\n저장\n")
        screen = self.query("--edit", terminal=command, code=0)
        self.assertIn("기대 동작", screen)
        self.assertIn("15,000밀리초 이상 대기 생략", screen)
        self.assertIn("예외 별도", screen)
        result = self.query(code=0)
        self.assertEqual(result["feedback"]["revision"], 1)
        self.assertEqual(result["feedback"]["counts"]["confirmed"], 1)
        self.assertEqual(result["feedback"]["counts"]["deferred"], 2)
        self.assertEqual(result["items"], original["items"])
        self.send.assert_called_once()

    def test_review_preview_uses_current_answers_and_does_not_promote_withdrawn_text(self):
        initial = self.reviewed_fixture()
        actions = "정정 1 예외 시간은 90밀리초\n추가 임시 파일 제외\n보류 3 4\n나머지 확인\n보기\n취소\n"
        preview = self.query("--edit", terminal=Terminal(actions), code=4)
        self.assertIn("1. [정정] 예외 시간은 90밀리초", preview)
        self.assertIn("원래 관찰 · 시간을 100으로 설정합니다. (code/primary/rules.py:1)", preview)
        self.assertIn("5. [추가] 임시 파일 제외", preview)
        self.assertEqual(self.query(code=0)["review_ref"], initial["review_ref"])
        self.query("--edit", terminal=Terminal(actions.replace("취소", "저장")), code=0)
        screen = self.query("--edit", terminal=Terminal("보류 1 5\n저장\n"), code=0)
        saved = self.query(code=0)
        self.assertEqual(saved["feedback"]["draft"], {
            "from_candidate": [2], "from_user": [], "compare": [], "pending": [], "deferred": [1, 3, 4, 5]})
        self.assertEqual(saved["status"], "deferred")
        self.assertEqual(saved["items"], initial["items"])
        final = screen.rsplit("채택한 기대 동작", 1)[-1]
        self.assertIn("2. [확인] 기본 시간은 100밀리초입니다.", final)
        self.assertNotIn("예외 시간은 90밀리초", final.split("보류한 항목")[0])
        self.assertIn("이전 의견 · 예외 시간은 90밀리초", final)
        self.assertIn("임시 파일 제외", final)
        self.send.assert_called_once()

    def test_answers_do_not_clear_uncited_sources_or_expand_selected_goal(self):
        self.args[-2:-2] = ["--document", "rules.md"]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.use_local_review()
        body = json.dumps({"review_ref": first["review_ref"], "confirm_remaining": True})
        saved = self.query("--input", "-", body=body, code=0)
        self.assertEqual(saved["feedback"]["counts"]["pending"], 0)
        self.assertEqual(saved["status"], "needs_review")
        self.assertEqual(saved["review"]["uncited_sources"], first["review"]["uncited_sources"])
        self.assertEqual(saved["targets"]["goal"], "selected")
        self.assertEqual([doc["path"] for doc in saved["targets"]["documents"]], ["rules.md"])
        self.assertEqual(self.query(code=0)["targets"], saved["targets"])
        display = self.query(terminal=Terminal(""), code=0)
        self.assertIn("선택 문서 1개", display)
        self.assertIn("미답변은 없지만", display)
        self.assertIn("wiki/rules.md:1~2", display)
        self.send.assert_called_once()

    def test_verified_context_and_boundary_test_do_not_require_another_answer_or_analysis(self):
        (self.code.parent / "test_rules.py").write_text("assert total(1) == 100\n", encoding="utf-8")
        self.document.write_bytes(b"# Api\nPeriods in ms\n# Extra\nEXCLUDED_SECOND\n")
        self.candidate["source_checks"] = [
            {"role": "context", "related": [1], "reason": "시간 표시 단위입니다.",
             "evidence": {"source": 3, "line": 2, "quote": "Periods in ms"}},
            {"role": "verification", "related": [1], "reason": "한 개의 합계를 검사합니다.",
             "evidence": {"source": 2, "line": 1, "quote": "total(1)"}}]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        schema, prompt = self.send.call_args.args[-2:]
        self.assertIn("source_checks", schema["required"])
        self.assertIn(b"source_checks", prompt)
        self.assertEqual(first["status"], "needs_review")
        self.assertEqual(first["review"]["uncited_sources"], [])
        checks = first["review"]["source_checks"]
        self.assertEqual([x["role"] for x in checks], ["context", "verification"])
        self.assertEqual(checks[0]["evidence"], {"root": "wiki", "path": "rules.md", "line": 2})
        self.assertEqual(len(first["items"]), 1)
        self.assertNotIn("Periods in ms", str(first))
        self.assertNotIn(b"Periods in ms", self.path.read_bytes())
        self.use_local_review()
        body = json.dumps({"review_ref": first["review_ref"], "confirm_remaining": True})
        saved = self.query("--input", "-", body=body, code=0)
        self.assertEqual(saved["status"], "reviewed")
        self.assertEqual(self.query(code=0)["review"], first["review"])
        screen = self.query(terminal=Terminal(""), code=0)
        self.assertIn("검사 근거", screen)
        self.assertIn("참고 자료", screen)
        self.assertNotIn("미답변은 없지만", screen)
        self.assertNotIn("Periods in ms", screen)
        self.send.assert_called_once()

    def test_many_optional_references_use_local_review_without_more_requests(self):
        self.code.write_bytes(b"limit = 100\nvalidate()\nsave()\narchive()\nnotify()\n")
        names = ["검사", "저장", "보존", "알림"]
        self.candidate["source_checks"] = [
            {"role": "outside_scope", "reason": f"{name} 내부 처리는 확인하지 않았습니다.", "related": [1],
             "evidence": {"source": 1, "line": index, "quote": call}}
            for index, (name, call) in enumerate(zip(names, ("validate()", "save()", "archive()", "notify()")), 2)]
        output = self.query(terminal=Terminal("y\n"), code=0)
        self.assertIn("전체 연결 확인 · oneploom reconstruct --review 1", output)
        self.assertIn("저장 내부 처리", output)
        self.assertNotIn("알림 내부 처리", output)
        self.args = self.args[:3] + ["--review", "1"]
        screen = self.query(terminal=Terminal(""), code=0)
        for name in names:
            self.assertEqual(screen.count(f"{name} 내부 처리"), 1)
        self.send.assert_called_once()

    def test_missing_condition_holds_only_affected_claim_despite_all_sources_being_cited(self):
        self.candidate["items"].append({"basis": "documented", "statement": "기본값은 100밀리초입니다.",
                                        "evidence": [{"source": 2, "line": 2, "quote": "100"}]})
        self.code.write_bytes(b"limit = 100\nif count < 0: raise ValueError()\n")
        self.candidate["source_checks"] = [
            {"role": "unresolved", "related": [1], "reason": "음수 수량 예외가 요약에서 빠졌습니다.",
             "evidence": {"source": 1, "line": 2, "quote": "count < 0"}}]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.use_local_review()
        body = json.dumps({"review_ref": first["review_ref"], "confirm_remaining": True})
        result = self.query("--input", "-", body=body, code=0)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["review"]["uncited_sources"], [])
        self.assertEqual(result["review"]["unresolved_items"], [1])
        self.assertEqual(result["feedback"]["draft"]["from_candidate"], [1, 2])
        self.assertIn("음수 수량", self.query(terminal=Terminal(""), code=0))
        task = {"review_ref": result["review_ref"], "changes": [{"action": "defer", "item": 1}]}
        deferred = self.query("--input", "-", body=json.dumps(task), code=0)
        self.assertEqual(deferred["status"], "deferred")
        self.assertEqual(deferred["feedback"]["draft"]["from_candidate"], [2])
        self.assertEqual(deferred["review"], result["review"])
        self.send.assert_called_once()

    def test_previous_review_without_source_checks_keeps_its_opinions_and_gaps(self):
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.use_local_review()
        store = AnalysisStore.open(self.root, load_connection(self.root))
        with self.tx() as db:
            source_ref, text = db.execute("SELECT source_ref, candidate FROM requirement_analyses").fetchone()
        original = json.loads(text)
        original.pop("source_checks")
        text = json.dumps(original)
        entry, = store.records(source_ref)
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET candidate=?,result_sha256=?", (text, entry.digest(text)))
        reopened = self.query(code=0)
        body = json.dumps({"review_ref": reopened["review_ref"], "confirm_remaining": True})
        final = self.query("--input", "-", body=body, code=0)
        self.assertEqual(final["review"], first["review"])
        self.assertEqual(final["status"], "needs_review")
        self.assertEqual(self.query(code=0)["feedback"]["counts"]["confirmed"], 1)
        self.send.assert_called_once()

    def test_corrected_threshold_keeps_conflicting_observations_for_comparison(self):
        self.code.write_bytes(b"def lag(total):\n    if total < 0: raise ValueError\n    return 0 if total >= 25000 else 2500\n")
        self.document.write_bytes(b"# Api\nNo delay from 15000; regular lag 2500\n# Extra\nEXCLUDED_SECOND\n")
        wiki = {"source": 2, "line": 2, "quote": "15000"}
        code = {"source": 1, "line": 3, "quote": "25000"}
        self.candidate["items"] = [
            {"basis": "documented", "statement": "문서는 15,000밀리초 기준입니다.", "evidence": [wiki]},
            {"basis": "observed", "statement": "코드는 25,000밀리초 기준입니다.", "evidence": [code]},
            {"basis": "observed", "statement": "음수는 거절합니다.",
             "evidence": [{"source": 1, "line": 2, "quote": "ValueError"}]},
            {"basis": "conflict", "statement": "대기 생략 기준이 다릅니다.", "evidence": [wiki, code]},
            {"basis": "documented", "statement": "기본 지연 시간은 2,500밀리초입니다.",
             "evidence": [dict(wiki, quote="2500")]}]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.use_local_review()
        changes = [{"action": "correct", "item": 4, "text": "15,000밀리초부터 대기 생략"}]
        body = json.dumps({"review_ref": first["review_ref"], "changes": changes, "confirm_remaining": True})
        result = self.query("--input", "-", body=body, code=0)
        self.assertEqual(result["status"], "reviewed")
        draft = result["feedback"]["draft"]
        self.assertEqual(draft["from_user"], [4])
        self.assertEqual(draft["from_candidate"], [3])
        self.assertEqual(draft["compare"], [{"item": i, "conflicts": [4]} for i in (1, 2, 5)])
        self.assertEqual(result["feedback"]["counts"]["confirmed"], 4)
        self.assertEqual(result["items"], first["items"])
        self.assertEqual(self.query(code=0)["feedback"]["draft"], draft)
        screen = self.query(terminal=Terminal(""), code=0)
        accepted, compared = screen.split("충돌과 근거가 겹치는 확인 항목")
        self.assertNotIn("25,000밀리초", accepted)
        self.assertIn("15,000밀리초부터 대기 생략", accepted)
        self.assertIn("25,000밀리초", compared)
        self.assertIn("2,500밀리초", compared)
        self.assertIn("음수는 거절", accepted)
        self.query("--edit", terminal=Terminal("보류 4\n저장\n"), code=0)
        self.args = self.args[:3] + ["--resume", str(first["record"]["id"])]
        screen = self.query(terminal=Terminal("취소\n"), code=4)
        self.assertIn("문서는 15,000밀리초", screen)
        self.assertIn("코드는 25,000밀리초", screen)
        self.assertIn("기본 요구 · 정정 4", screen)
        self.assertNotIn("음수는 거절", screen)
        self.send.assert_called_once()

    def test_missing_boundary_test_is_not_a_missing_policy(self):
        self.candidate["items"].append({"basis": "documented", "statement": "기본값은 100밀리초입니다.",
                                        "evidence": [{"source": 2, "line": 2, "quote": "100"}]})
        self.candidate["source_checks"] = [
            {"role": "verification_gap", "related": [1, 2], "reason": "0밀리초 경계 검사는 확인하지 못했습니다.",
             "evidence": self.candidate["items"][0]["evidence"][0]}]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.assertEqual(first["review"]["unresolved_items"], [])
        self.use_local_review()
        body = json.dumps({"review_ref": first["review_ref"], "confirm_remaining": True})
        current = self.query("--input", "-", body=body, code=0)
        self.assertEqual(current["status"], "reviewed")
        self.assertEqual(current["review"]["source_checks"][0]["role"], "verification_gap")
        display = self.query(terminal=Terminal(""), code=0)
        self.assertIn("검증 미확인", display)
        self.assertIn("0밀리초 경계 검사", display)
        self.send.assert_called_once()

    def test_lagdback_rejects_bad_inputs_and_preserves_original(self):
        ref = self.reviewed_fixture()["review_ref"]
        for change in ({"action": "confirm", "item": True}, {"action": "confirm", "item": 900},
                       {"action": "add", "text": "invalid\nline"}, {"action": "correct", "item": 1, "text": " "},
                       {"action": "add", "text": "token=" + "EXCLUDED_FAKE"}, {"action": "correct", "item": 1,
                       "text": str(self.base)}, {"action": "defer", "item": 1, "extra": 2}):
            body = json.dumps({"review_ref": ref, "changes": [change]})
            self.assertEqual(self.query("--input", "-", body=body, code=2)["reason"], "invalid_feedback")
        for body in ('{"review_ref":"a","review_ref":"b"}', "[]", "", json.dumps({"review_ref": ref}),
                     json.dumps({"review_ref": ref, "changes": [{"action": "confirm", "item": 1},
                                                               {"action": "defer", "item": 1}]})):
            self.assertEqual(self.query("--input", "-", body=body, code=2)["reason"], "invalid_feedback")
        self.assertEqual(self.query(code=0)["review_ref"], ref)
        self.send.assert_called_once()

    def test_old_approval_cannot_override_a_concurrent_review_or_damaged_feedback(self):
        first = self.reviewed_fixture()
        task = {"review_ref": first["review_ref"], "changes": [{"action": "defer", "item": 1}]}
        original = AnalysisStore.save_feedback

        def race(store, entry, before, after):
            original(store, entry, before, before.apply(first["items"], [], True))
            original(store, entry, before, after)

        with patch.object(AnalysisStore, "save_feedback", race):
            self.assertEqual(self.query("--input", "-", body=json.dumps(task))["reason"], "review_changed")
        self.assertEqual(self.query(code=0)["feedback"]["counts"]["confirmed"], 2)
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET feedback='[]'")
        self.assertEqual(self.query()["reason"], "invalid_analysis_record")
        self.send.assert_called_once()

    def test_conflict_requires_expectation_and_decisions_do_not_imply_wiki_approval(self):
        self.candidate["items"].append({"basis": "conflict", "statement": "시간 적용 기준이 다릅니다.",
            "evidence": [self.candidate["items"][0]["evidence"][0], {"source": 2, "line": 2, "quote": "100"}]})
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.use_local_review()
        data = {"review_ref": first["review_ref"], "confirm_remaining": True}
        partial = self.query("--input", "-", body=json.dumps(data), code=0)
        self.assertEqual(partial["status"], "needs_review")
        self.assertEqual(partial["feedback"]["counts"]["pending"], 1)
        data = {"review_ref": partial["review_ref"], "changes": [{"action": "defer", "item": 2}]}
        deferred = self.query("--input", "-", body=json.dumps(data), code=0)
        self.assertEqual(deferred["status"], "deferred")
        data = {"review_ref": deferred["review_ref"], "changes": [
            {"action": "correct", "item": 2, "text": "예외 조건에서는 90밀리초로 확정합니다."}]}
        result = self.query("--input", "-", body=json.dumps(data), code=0)
        self.assertEqual(result["status"], "reviewed")
        self.assertEqual(result["items"], first["items"])
        self.assertEqual(result["review"]["conflicts"], 1)
        self.assertEqual(self.query(code=0)["status"], "reviewed")
        self.assertIn("100", self.document.read_text())
        self.send.assert_called_once()

    def test_recheck_keeps_original_opinions_private_and_reuses_each_request(self):
        previous = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        initial = str(previous["record"]["id"])
        self.assertIsNone(previous["record"]["recheck_of"])
        analysis_args = self.args
        self.args = self.args[:3] + self.args[4:-2] + ["--review", initial]
        correction = "기존 기획안 한정 80밀리초"
        future = "새로운 시간 120밀리초"
        stored = self.query("--input", "-", body=json.dumps({"review_ref": previous["review_ref"],
                            "changes": [{"action": "correct", "item": 1, "text": correction},
                                        {"action": "schedule", "item": 1, "start": "2027-03", "text": future}]}), code=0)
        self.args = analysis_args
        args = ["--recheck", initial]
        request = self.query(*args)
        self.assertIn("추가 검토", request["message"])
        self.assertEqual(request["recheck_of"], int(initial))
        self.assertNotIn(correction, str(request))
        self.assertNotEqual(request["analysis_ref"], previous["analysis_ref"])
        self.assertEqual(self.query(*args, "--approve-analysis", previous["analysis_ref"])["reason"], "analysis_changed")
        self.assertIn("Enter=취소", self.query(*args, terminal=Terminal("\n"), code=4))
        self.send.assert_called_once()

        self.candidate["items"].append({"basis": "documented", "statement": "시간은 100밀리초입니다.",
                                        "evidence": [{"source": 2, "line": 2, "quote": "100"}]})
        extra = self.query(*args, "--approve-analysis", request["analysis_ref"], code=0)
        self.assertEqual(extra["record"]["recheck_of"], int(initial))
        self.assertEqual(extra["review"]["uncited_sources"], [])
        self.assertEqual(extra["feedback"]["draft"]["pending"], [1, 2])
        prompt = self.send.call_args.args[-1].decode()
        self.assertIn("미인용 자료 번호: 2", prompt)
        for private in (correction, future, previous["items"][0]["statement"], "EXCLUDED_"):
            self.assertNotIn(private, prompt)
        self.assertTrue(self.query(*args, code=0)["reused"])
        self.assertEqual(self.query(code=0)["feedback"], stored["feedback"])
        self.assertEqual(self.send.call_count, 2)
        self.use_local_review()
        self.assertEqual(self.query()["records"], [extra["record"], previous["record"]])
        self.assertEqual(self.query(initial, code=0)["feedback"], stored["feedback"])
        self.assertEqual(self.query(str(extra["record"]["id"]), code=0)["items"], extra["items"])
        self.assertIn("추가 검토", self.query(terminal=Terminal("")))

    def test_future_rule_only_reaches_fresh_analysis_through_the_approved_wiki(self):
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        original = self.args
        self.args = original[:3] + ["--resume", number]
        req = {"review_ref": first["review_ref"],
               "changes": [{"action": "confirm", "item": 1},
                           {"action": "schedule", "item": 1, "start": "2027-04", "text": "시간 120밀리초"}]}
        self.query("--input", "-", body=json.dumps(req), code=0)
        self.args = original[:3] + ["--draft", number]
        self.assertIn("2027-04부터 시간 120밀리초", self.query(code=0)["additions"][0]["markdown"])
        self.send.assert_called_once()
        self.args = original
        self.assertTrue(self.query(code=0)["reused"])
        self.args = original[:3] + ["--draft", number]
        self.query("--apply", terminal=Terminal("y\n"), code=0)
        self.args = original
        self.assertEqual(self.query("--recheck", number)["reason"], "review_not_found")
        request = self.query()
        self.assertNotEqual(request["analysis_ref"], first["analysis_ref"])
        self.query("--approve-analysis", request["analysis_ref"], code=0)
        prompt = self.send.call_args.args[-1].decode()
        self.assertEqual(prompt.count("2027-04부터 시간 120밀리초"), 1)
        for private in ("review_ref", "EXCLUDED_", "scheduled", first["review_ref"]):
            self.assertNotIn(private, prompt)
        self.assertEqual(self.send.call_count, 2)

    def test_recheck_is_scoped_and_an_unreceived_recheck_requires_its_own_retry(self):
        self.assertEqual(self.query("--recheck", "1")["reason"], "review_not_found")
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        flags = ["--recheck", str(first["record"]["id"])]
        self.code.write_bytes(b"limit = 200\n")
        self.assertEqual(self.query(*flags)["reason"], "review_not_found")
        self.code.write_bytes(b"limit = 100\n")
        self.assertEqual(self.query(*flags, "--retry")["reason"], "retry_unavailable")
        ref = self.query(*flags)["analysis_ref"]
        self.send.side_effect = Problem("analysis_unconfirmed", "미수신", 3)
        self.assertEqual(self.query(*flags, "--approve-analysis", ref)["reason"], "analysis_unconfirmed")
        self.send.side_effect = None
        self.assertEqual(self.query(*flags)["reason"], "analysis_pending")
        self.assertEqual(self.query("--recheck", "2")["reason"], "analysis_pending")
        self.assertEqual(self.query("--retry")["reason"], "retry_unavailable")
        self.assertEqual(self.query(code=0)["items"], first["items"])
        self.assertEqual(self.send.call_count, 2)
        retry = self.query(*flags, "--retry")
        self.assertEqual(retry["previous_attempts"], 1)
        new = self.query(*flags, "--retry", "--approve-analysis", retry["analysis_ref"], code=0)
        self.assertEqual(new["record"]["attempts"], 2)
        self.assertEqual(new["record"]["recheck_of"], first["record"]["id"])
        self.assertEqual(self.send.call_count, 3)

    def test_recheck_in_same_chat_requires_the_new_request_reference(self):
        self.chat_catalog()
        ref = self.query()["analysis_ref"]
        first = self.query("--approve-analysis", ref, code=0)
        flags = ["--recheck", str(first["record"]["id"])]
        plan = self.query(*flags, code=0)
        self.assertEqual(plan["required"], "continue_analysis")
        self.assertIn("추가 검토", plan["message"])
        self.assertEqual(self.query(*flags, "--continue-analysis", ref)["reason"], "analysis_changed")
        extra = self.query(*flags, "--continue-analysis", plan["analysis_ref"], code=0)
        self.assertEqual(extra["record"]["recheck_of"], first["record"]["id"])
        self.assertNotEqual(extra["review_ref"], first["review_ref"])
        self.assertEqual(self.send.call_count, 2)

    def test_one_explicit_retry_per_approval_after_lost_result(self):
        self.assertEqual(self.query("--retry")["reason"], "retry_unavailable")
        self.send.side_effect = Problem("analysis_unconfirmed", "미수신", 3)
        first = self.query()["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", first)["reason"], "analysis_unconfirmed")
        self.assertEqual(self.query("--retry", "--approve-analysis", first)["reason"], "analysis_changed")
        retry = self.query("--retry")
        self.assertEqual(retry["previous_attempts"], 1)
        self.assertIn("추가 비용", retry["message"])
        self.assertIn("Enter=취소", self.query("--retry", terminal=Terminal("\n"), code=4))
        self.send.assert_called_once()
        self.query("--retry", "--approve-analysis", retry["analysis_ref"])
        self.assertEqual(self.query("--retry", "--approve-analysis", retry["analysis_ref"])["reason"], "analysis_changed")
        self.send.side_effect = None
        current = self.query("--retry")
        self.assertEqual(current["previous_attempts"], 2)
        self.query("--retry", "--approve-analysis", current["analysis_ref"], code=0)
        self.assertEqual(self.query("--retry")["reason"], "retry_unavailable")
        self.assertTrue(self.query(code=0)["reused"])
        self.use_local_review()
        self.assertEqual(self.query(code=0)["record"]["attempts"], 3)
        self.assertEqual(self.send.call_count, 3)

    def test_chat_retry_requires_consent_and_a_changed_source_cannot_be_retried(self):
        self.chat_catalog()
        self.send.side_effect = Problem("analysis_unconfirmed", "미수신", 3)
        self.query("--approve-analysis", self.query()["analysis_ref"])
        retry = self.query("--retry")
        self.assertEqual(retry["required"], "analysis_consent")
        self.assertIn("이번 재전송", retry["chat_consent"])
        self.assertEqual(retry["model_scope"], "once")
        self.assertNotIn("model_help", retry)
        self.code.write_bytes(b"limit = 900\n")
        self.assertEqual(self.query("--retry", "--approve-analysis", retry["analysis_ref"])["reason"], "retry_unavailable")
        self.send.assert_called_once()

    def test_retry_of_one_time_choice_keeps_chat_default(self):
        self.chat_catalog()
        request, self.args = self.args, self.args[:3]
        self.query("--set-chat-model", "--model-id", "first", code=0)
        self.args = request + ["--model-id", "simple"]
        self.send.side_effect = KeyboardInterrupt
        self.query("--approve-analysis", self.query()["analysis_ref"], code=4)
        self.send.side_effect = None
        retry = self.query("--retry")
        self.query("--retry", "--approve-analysis", retry["analysis_ref"], code=0)
        self.args = self.args[:3]
        settings = self.query("--models", "--chat", code=0)
        self.assertEqual(settings["analysis"]["model_id"], "first")
        self.assertEqual(self.send.call_count, 2)

    def test_unconfirmed_is_not_an_empty_or_successful_review(self):
        self.send.side_effect = KeyboardInterrupt
        self.query("--approve-analysis", self.query()["analysis_ref"], code=4)
        self.use_local_review()
        result = self.query()
        self.assertEqual(result["required"], "check_previous_attempt")
        self.assertFalse(result["records"][0]["received"])
        self.assertNotIn("items", result)
        self.send.assert_called_once()

    def test_reuse_after_explicit_consent_is_not_a_second_call_or_wiki_write(self):
        before = self.files()
        view = self.query()
        self.assertEqual(view["required"], "analysis_consent")
        self.assertEqual(view["common_instructions"], ["Codex 공통 AGENTS.md"])
        self.assertEqual(view["omitted_guidance"], 1)
        self.assertEqual(self.files(), before)
        self.send.assert_not_called()
        result = self.query("--approve-analysis", view["analysis_ref"], code=0)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["analysis"], view["analysis"])
        self.assertEqual(result["analysis"]["quality"], "not_verified")
        self.assertEqual(result["review"], {
            "conflicts": 0, "unknowns": 0, "source_count": 2,
            "source_checks": [], "unresolved_items": [],
            "uncited_sources": [{"root": "wiki", "path": "rules.md", "first": 1, "last": 2}],
        })
        self.assertEqual(result["usage"], {"input_tokens": 135})
        self.assertFalse(result["reused"])
        prompt = self.send.call_args.args[-1]
        self.assertNotIn(b"EXCLUDED_", prompt)
        self.assertIn(b"limit = 100", prompt)
        again = self.query("--max-documents", "1", code=0)
        self.assertTrue(again["reused"])
        self.assertEqual(result["items"], again["items"])
        self.assertEqual(result["review"], again["review"])
        self.assertEqual(result["analysis"], again["analysis"])
        self.send.assert_called_once()
        self.assertNotIn(b"limit = 100", self.path.read_bytes())
        self.assertEqual(self.document.read_bytes(), b"# Api\n100\n# Extra\nEXCLUDED_SECOND\n")

    def test_review_distinguishes_sections_of_the_same_file_and_unresolved_claims(self):
        self.document.write_bytes(b"# Common\r\nms\r\n# Api\r\n90\r\n# Extra\r\nEXCLUDED_SECOND\r\n")
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", role=role, scope=scope, path="rules.md", section=title)
            for role, scope, title in (("contract", "common", "Common"), ("requirements", "primary", "Api"),
                                       ("requirements", "second", "Extra"))]})
        view = self.query()
        self.assertEqual([(s["first"], s["last"]) for s in view["sources"] if s["root"] == "wiki"],
                         [(1, 2), (3, 4)])
        code = self.candidate["items"][0]["evidence"][0]
        self.candidate["items"].extend([
            {"basis": "conflict", "statement": "시간이 서로 다릅니다.",
             "evidence": [code, {"source": 3, "line": 4, "quote": "90"}]},
            {"basis": "unknown", "statement": "변경 시점은 알 수 없습니다.", "evidence": [code]},
        ])
        result = self.query("--approve-analysis", view["analysis_ref"], code=0)
        self.assertEqual(result["review"], {
            "conflicts": 1, "unknowns": 1, "source_count": 3,
            "source_checks": [], "unresolved_items": [],
            "uncited_sources": [{"root": "wiki", "path": "rules.md", "first": 1, "last": 2}],
        })
        text = self.query(terminal=Terminal(""), code=0)
        self.assertIn("충돌 1건", text)
        self.assertIn("미확인 1건", text)
        self.assertIn("wiki/rules.md:1~2", text)
        self.assertIn("Simple", text)
        self.assertIn("추가 분석", text)
        self.send.assert_called_once()

    def test_citing_every_source_does_not_confirm_the_model_or_the_requirements(self):
        self.candidate["items"].append({"basis": "unknown", "statement": "정책의 승인 여부는 미확인입니다.",
                                        "evidence": [{"source": 2, "line": 2, "quote": "100"}]})
        view = self.query()
        result = self.query("--approve-analysis", view["analysis_ref"], code=0)
        self.assertEqual(result["review"]["uncited_sources"], [])
        self.assertEqual(result["review"]["unknowns"], 1)
        self.assertEqual(result["analysis"]["quality"], "not_verified")
        self.assertEqual(result["status"], "needs_review")
        self.send.assert_called_once()

    def test_model_and_effort_changes_cannot_reuse_consent_or_candidate(self):
        self.args[-1] = "second"
        view = self.query("--effort", "small")
        ref = view["analysis_ref"]
        result = self.query("--effort", "small", "--approve-analysis", ref, code=0)
        self.assertEqual(result["analysis"]["effort"], "small")
        for model, effort in (("second", "large"), ("first", "suggested")):
            with self.subTest(model=model, effort=effort):
                self.args[-1] = model
                changed = self.query("--effort", effort, "--approve-analysis", ref)
                self.assertEqual(changed["reason"], "analysis_changed")
                new = self.query("--effort", effort)
                self.assertEqual(new["required"], "analysis_consent")
                self.assertNotEqual(new["analysis_ref"], ref)
        self.send.assert_called_once()

    def test_enter_eof_and_explicit_no_leave_no_record(self):
        before = self.files()
        for answer, code in (("\n", 4), ("N\n", 4), ("", 3)):
            output = self.query(terminal=Terminal(answer), code=code)
            self.assertIn("Enter=취소", output)
            self.assertIn("oneploom reconstruct --models", output)
            self.assertIn("--model-id", output)
            self.assertIn("--effort", output)
            self.assertIn("Codex 공통 AGENTS.md", output)
            self.assertIn("토큰", output)
        self.assertEqual(self.files(), before)
        self.send.assert_not_called()

    def test_terminal_consent_rechecks_before_sending(self):
        response = self.query(terminal=Terminal("Y\n"), code=0)
        self.assertIn("primary/rules.py:1", response.replace("\\", "/"))
        self.assertIn("미확인", response)
        self.assertEqual(self.policy.call_count, 2)
        self.send.assert_called_once()

    def test_same_length_edit_or_changed_policy_rejects_old_consent(self):
        ref = self.query()["analysis_ref"]
        self.code.write_bytes(b"limit = 200\n")
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_changed")
        self.code.write_bytes(b"limit = 100\n")
        self.policy.return_value = Policy("changed", ("Codex 공통 AGENTS.md",))
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_changed")
        self.send.assert_not_called()

    def test_policy_change_while_waiting_at_terminal(self):
        self.policy.side_effect = [Policy("a", ()), Policy("b", ())]
        self.assertIn("변경", self.query(terminal=Terminal("y\n")))
        self.send.assert_not_called()

    def test_source_edited_after_sending_cannot_be_published_as_current(self):
        def edit(*args):
            self.code.write_bytes(b"limit = 900\n")
            return self.candidate, None
        self.send.side_effect = edit
        ref = self.query()["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "source_changed")
        self.assertNotEqual(self.query()["analysis_ref"], ref)
        self.send.assert_called_once()

    def test_invalid_reply_blocks_resubmission_without_spending_again(self):
        self.candidate["items"][0]["evidence"][0]["source"] = 888
        self.assert_pending("invalid_candidate")

    def test_invalid_citation_reports_usage_and_recovery_without_echoing_model_text(self):
        self.candidate["items"][0]["evidence"][0]["quote"] = "WRONG_PRIVATE_QUOTE"
        self.send.return_value = self.candidate, {"input_tokens": 71, "output_tokens": 13}
        error = self.query("--approve-analysis", self.query()["analysis_ref"])
        self.assertEqual(error["reason"], "invalid_candidate")
        self.assertEqual(error["stage"], "analysis_rejected")
        self.assertEqual(error["usage"], {"input_tokens": 71, "output_tokens": 13})
        for detail in ("인용", "71", "13", "--review", "--retry"):
            self.assertIn(detail, error["message"])
        self.assertNotIn("WRONG_PRIVATE_QUOTE", str(error))
        self.assertNotIn(b"WRONG_PRIVATE_QUOTE", self.path.read_bytes())
        self.assertEqual(self.query()["reason"], "analysis_pending")
        self.send.assert_called_once()

    def test_rejected_link_at_terminal_preserves_the_pending_attempt(self):
        self.candidate["source_checks"] = [{"role": "verification", "related": [1],
                                             "reason": "DUPLICATED_PRIVATE_REASON",
                                             "evidence": self.candidate["items"][0]["evidence"][0]}]
        self.send.return_value = self.candidate, None
        error = self.query(terminal=Terminal("y\n"))
        self.assertIn("중복", error)
        self.assertIn("미확인", error)
        self.assertNotIn("DUPLICATED_PRIVATE_REASON", error)
        self.assertEqual(self.query()["reason"], "analysis_pending")
        self.send.assert_called_once()

    def test_lost_reply_is_not_a_free_retry(self):
        self.send.side_effect = Problem("analysis_unconfirmed", "상태 확인", 3)
        self.assert_pending("analysis_unconfirmed")

    def test_unconfirmed_requirements_scope_is_bound_to_its_attempt(self):
        self.send.side_effect = KeyboardInterrupt
        self.assert_pending("user_cancelled", code=4)
        self.args = self.args[:3] + ["--resume"]
        row, = self.query(code=0)["records"]
        self.assertIn("요구사항 분석", self.query(str(row["id"]))["message"])
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET pending_scope='{}'")
        self.assertEqual(self.query()["reason"], "invalid_analysis_record")
        self.send.assert_called_once()

    def test_cancelled_process_never_silently_restarts(self):
        self.send.side_effect = KeyboardInterrupt
        self.assert_pending("user_cancelled", code=4)

    def assert_pending(self, reason, code=3):
        ref = self.query()["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", ref, code=code)["reason"], reason)
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_pending")
        self.send.assert_called_once()

    def test_modifying_stored_result_does_not_replay_or_resend(self):
        ref = self.query()["analysis_ref"]
        self.query("--approve-analysis", ref, code=0)
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET candidate='{}'")
        self.assertEqual(self.query()["reason"], "invalid_analysis_record")
        self.send.assert_called_once()
