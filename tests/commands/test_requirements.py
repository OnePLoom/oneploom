import contextlib
from dataclasses import replace
import json
import os
import unittest
from unittest.mock import patch

from oneploom.codex.analysis import Policy
from oneploom.codex.model_context import ModelContext
from oneploom.codex.runtime import Launch
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.wiki import analysis_store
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
                        ["--requirements", "--recheck", str(2**63)],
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
        self.enterContext(patch("oneploom.commands.requirements.read_model_catalog", self.lookup))
        return self.lookup.return_value

    def test_held_code_does_not_license_unsafe_documents_or_transfer_a_later_edit(self):
        blocked = self.code.with_name("other.py")
        blocked.write_bytes(b"password=PRIVATE\n")
        notice = self.query()
        self.assertEqual(notice["withheld"], {"sensitive_content": 1})
        blocked.write_bytes(b"print(123456789)\n")
        changed = self.query("--approve-analysis", notice["analysis_ref"])
        self.assertEqual(changed["reason"], "analysis_changed")
        blocked.write_bytes(b"password=PRIVATE\n")
        self.document.write_bytes(b"# Api\nsecret=PRIVATE\n")
        both = self.query()
        self.assertEqual(both["stage"], "plan")
        self.assertNotIn("analysis_ref", both)
        self.assertNotIn("PRIVATE", str(both))
        self.document.write_bytes(b"# Api\nRule\n")
        self.code.write_bytes(b"password=PRIVATE\n")
        self.assertNotIn("analysis_ref", self.query())
        self.send.assert_not_called()

    def test_credentials_in_the_wiki_or_the_draft_are_not_forwarded(self):
        old = self.document.read_bytes()
        self.document.write_bytes(b"# Api\n- **Password**: EXCLUDED_ORIGINAL\n")
        self.assertNotIn("analysis_ref", self.query())
        self.send.assert_not_called()
        self.document.write_bytes(old)
        self.final = self.result([self.page("# Api\n| 계정 | 비밀번호 |\n| --- | --- |\n| a | EXCLUDED_DRAFT |\n")])
        notice = self.query()
        refused = self.query("--approve-analysis", notice["analysis_ref"])
        self.assertEqual(refused["reason"], "invalid_manuscript")
        self.assertIn("민감 정보", refused["message"])
        self.assertEqual(self.query()["reason"], "analysis_pending")
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.document.read_bytes(), old)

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
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.query("--continue-analysis", first["analysis_ref"])["reason"], "analysis_changed")
        self.query("--continue-analysis", second["analysis_ref"], code=0)
        self.assertEqual(self.send.call_count, 6)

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
        self.assertEqual(self.send.call_count, 3)

    def test_terminal_default_cancels_startup_review_and_one_answer_can_complete_it(self):
        self.policy.return_value = Policy("one", (), "a" * 64, ("SessionStart · .codex/team.py",))
        text = self.query(terminal=Terminal("\n"), code=4)
        self.assertIn(".codex/team.py", text)
        self.assertIn("일반 대화용 알림", text)
        self.assertEqual(text.count("Enter=취소"), 1)
        self.send.assert_not_called()
        self.query(terminal=Terminal("y\n"), code=0)
        self.assertEqual(self.send.call_count, 3)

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
        self.assertEqual(self.send.call_count, 3)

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
        self.assertEqual(self.send.call_count, 3)

    def test_display_name_change_does_not_trigger_new_analysis(self):
        catalog = self.chat_catalog()
        first = self.query()
        self.query("--approve-analysis", first["analysis_ref"], code=0)
        models = tuple(replace(m, name="Updated") for m in catalog.models)
        self.lookup.return_value = replace(catalog, models=models)
        result = self.query(code=0)
        self.assertTrue(result["reused"])
        self.assertEqual(result["analysis"]["name"], "Updated")
        self.assertEqual(self.send.call_count, 3)

    def test_review_keeps_original_scope_and_opens_questions_without_model_or_parent_access(self):
        self.final = self.result([], questions=["첫 번째 조건", "다음 조건"])
        original = self.analyze()
        self.use_local_review()
        self.args = self.args[:3]
        with self.workspace_only(), contextlib.chdir(self.root / "primary"):
            row, = self.query("--resume", code=0)["records"]
            self.assertEqual(row["remaining"], [1, 2])
            visible = self.query("--resume", str(row["id"]), code=0)
            self.assertEqual(visible["manuscript"], original["manuscript"])
            self.assertEqual([s["path"] for s in visible["sources"]], ["primary/rules.py", "rules.md"])
            section, = visible["unchanged_wiki"]
            self.assertEqual((section["source"], section["markdown"]), (2, "# Api\n100\n"))
            self.assertFalse(section["references"][0]["read_only"])
            self.assertNotIn("limit = 100", str(visible))
            partial = self.result([self.page()], questions=["다음 조건"])
            newer = self.correct(original, partial, mode="--resume")
            self.assertNotIn("unchanged_wiki", newer)
            self.assertEqual(self.correct(original, self.final, code=3)["reason"], "review_changed")
            reopened = self.query("--resume", "1", code=0)
            self.assertEqual(reopened["manuscript"], partial)
            self.assertEqual(reopened["unchanged_wiki"], [])
            answered = self.correct(newer, self.result([self.page()]), mode="--resume")
            self.assertEqual(answered["completion"]["status"], "needs_review")
            self.assertEqual(answered["completion"]["uncited"],
                             [{"source": 2, "path": "rules.md", "first": 1, "last": 2}])
            self.assertEqual(self.query("--resume", code=0)["records"][0]["remaining"], [])
            cited = self.result([self.page()])
            cited["review_evidence"] = [{"source": 2, "line": 2}]
            self.correct(answered, cited, mode="--resume")
            self.assertEqual(self.query("--resume", code=0)["records"], [])
            closed = self.query("--resume", "1", code=3)
            self.assertEqual(closed["reason"], "resume_not_found")
            self.assertIn("--review 1", closed["message"])
            self.assertEqual(self.query("--review", "1", code=0)["revision"], 3)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.document.read_bytes(), b"# Api\n100\n# Extra\nEXCLUDED_SECOND\n")

    def test_different_analyses_and_changed_source_cannot_receive_an_old_answer(self):
        self.final = self.result([], questions=["확인할 조건"])
        first = self.analyze()
        self.args[-1] = "second"
        self.args += ["--effort", "small"]
        second = self.analyze()
        self.args = self.args[:-2]
        self.use_local_review()
        self.assertEqual(len(self.query()["records"]), 2)
        self.args = self.args[:3]
        crossed = dict(first, record=second["record"])
        self.assertEqual(self.correct(crossed, self.result([]), code=3)["reason"], "review_changed")
        self.code.write_bytes(b"limit = 200\n")
        self.assertEqual(self.query("--resume", "1")["reason"], "resume_source_changed")
        self.assertEqual(self.send.call_count, 6)

    def test_review_and_explicit_recheck_after_publication_only_send_the_current_section(self):
        self.document.write_bytes(b"# Api\nPREVIOUS_TEXT\n# Extra\nEXCLUDED_SECOND\n")
        self.final = self.result([self.page("# Api\nPUBLISHED_TEXT\n")], questions=["PRIVATE_QUESTION"])
        first = self.analyze()
        request = self.args
        self.args = request[:3]
        self.approve_plan(self.query("--draft", "1", code=0))
        published = self.document.read_bytes()
        self.args = request[:3] + request[4:request.index("--model-id")]
        self.assertEqual(self.query("--review", code=0)["manuscript"], first["manuscript"])
        self.args = request
        self.final = self.result([self.page("# Api\nNEW_REVIEW\n")])
        check = ("--recheck", "1")
        notice = self.query(*check)
        self.assertIn("저장한 문구", notice["conditions"])
        self.assertEqual(self.query(*check, "--approve-analysis", first["analysis_ref"])["reason"], "analysis_changed")
        second = self.query(*check, "--approve-analysis", notice["analysis_ref"], code=0)
        self.assertEqual(second["record"]["recheck_of"], 1)
        self.assertTrue(self.query(*check, code=0)["reused"])
        self.assertEqual(self.query(code=0)["record"]["id"], 1)
        self.assertEqual(self.send.call_count, 6)
        for call in self.send.call_args_list[3:]:
            self.assertIn(b"PUBLISHED_TEXT", call.args[-1])
            for private in (b"PREVIOUS_TEXT", b"EXCLUDED_SECOND", b"PRIVATE_QUESTION"):
                self.assertNotIn(private, call.args[-1])
        self.assertEqual(self.document.read_bytes(), published)
        self.args = request[:3] + request[4:request.index("--model-id")]
        self.assertEqual({r["id"] for r in self.query("--review")["records"]}, {1, 2})
        self.args = request
        self.document.write_bytes(published.replace(b"PUBLISHED_TEXT", b"PERSONAL_EDITS"))
        self.assertEqual(self.query(*check)["reason"], "review_not_found")
        self.assertEqual(self.send.call_count, 6)

    def test_recheck_keeps_original_decision_private_and_separate(self):
        original = self.analyze()
        request = self.args
        self.args = request[:3]
        updated = self.result([self.page("# Api\nPRIVATE_DECISION\n")], questions=["기존 질문"])
        self.correct(original, updated)
        self.args = request
        notice = self.query("--recheck", "1")
        self.assertIn("추가 검토", notice["message"])
        self.assertEqual(self.query("--recheck", "1", "--approve-analysis", original["analysis_ref"])["reason"],
                         "analysis_changed")
        second = self.query("--recheck", "1", "--approve-analysis", notice["analysis_ref"], code=0)
        self.assertEqual(second["record"]["recheck_of"], 1)
        self.assertTrue(self.query("--recheck", "1", code=0)["reused"])
        self.assertEqual(self.send.call_count, 6)
        for call in self.send.call_args_list:
            self.assertNotIn(b"PRIVATE_DECISION", call.args[-1])
        self.args = request[:3]
        self.assertEqual(self.query("--review", "1", code=0)["manuscript"], updated)
        self.assertEqual(self.query("--review", "2", code=0)["manuscript"], self.final)
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET feedback='{}' WHERE analysis_id=1")
        self.assertEqual(self.query("--review", "1")["reason"], "invalid_manuscript")

    def test_previous_manuscript_format_does_not_hide_current_questions(self):
        self.final["questions"] = ["기준을 확인할까요?"]
        self.analyze()
        with self.tx(write=True) as db:
            entry = analysis_store.AnalysisRecord(*db.execute(analysis_store._RECORD).fetchone())
            data = json.loads(db.execute("SELECT candidate FROM requirement_analyses").fetchone()[0])
            for key in ("limitations", "review_evidence"):
                del data["manuscript"][key]
            previous = json.dumps(data)
            entry = replace(entry, input_ref="a" * 64)
            db.execute("UPDATE requirement_analyses SET candidate=?,result_sha256=?,input_ref=?",
                       (previous, entry.digest(previous), entry.input_ref))
        self.analyze()
        self.args = self.args[:3]
        current, = self.query("--resume", code=0)["records"]
        self.assertEqual(current["id"], 2)
        self.assertEqual(self.query("--review", "1")["reason"], "old_analysis")
        self.assertEqual(self.query("--resume", "2", code=0)["manuscript"], self.final)
        self.assertEqual(self.send.call_count, 6)

    def test_terminal_answer_opens_only_after_confirmation_and_passes_no_reply(self):
        self.final = self.result([], questions=["원문과 다른 기본 정책을 적용하나요?"])
        self.analyze()
        self.args = self.args[:3]
        with patch("oneploom.commands.publication.prepare_launch") as prepare:
            self.query("--review", "1", "--edit", terminal=Terminal("\n"), code=4)
            prepare.assert_not_called()
            prepare.return_value = Launch(("codex",), self.root, None, "", "", None, (), None, ())
            with patch("oneploom.commands.publication.run_launch", return_value=0) as launch:
                self.query("--resume", "1", "--edit", terminal=Terminal("y\n"), code=0)
                prepare.assert_called_once()
                command = launch.call_args.args[0].command
                self.assertEqual(command[:-1], ("codex",))
                self.assertTrue(command[-1].startswith("$oneploom-reconstruct --resume 1 "))
                self.assertNotIn(self.final["questions"][0], command[-1])
        self.assertEqual(self.send.call_count, 3)

    def test_repeated_request_never_resends_or_writes(self):
        before = self.document.read_bytes()
        first = self.analyze()
        again = self.query(code=0)
        self.assertTrue(again["reused"])
        self.assertEqual(again["review_ref"], first["review_ref"])
        self.assertEqual(again["usage"]["input_tokens"], 135)
        self.assertEqual(again["usage"]["requests"], 3)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.document.read_bytes(), before)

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
        self.assertEqual(self.send.call_count, 3)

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
        self.assertIn("primary/rules.py", response.replace("\\", "/"))
        self.assertIn("3회", response)
        self.assertGreaterEqual(self.policy.call_count, 4)
        self.assertEqual(self.send.call_count, 3)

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
            return self.respond(*args)
        self.send.side_effect = edit
        ref = self.query()["analysis_ref"]
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "source_changed")
        self.assertNotEqual(self.query()["analysis_ref"], ref)
        self.send.assert_called_once()

    def test_invalid_reply_blocks_resubmission_without_spending_again(self):
        self.send.side_effect = None
        self.send.return_value = ({"findings": "private-reply", "evidence": [{"source": 888, "line": 1}]},
                                  {"input_tokens": 555})
        self.assert_pending("invalid_manuscript")

    def test_rejected_link_at_terminal_preserves_the_pending_attempt(self):
        self.send.side_effect = None
        self.send.return_value = ({"findings": "private-reply", "evidence": [{"source": 1, "line": 101}]},
                                  {"input_tokens": 555})
        text = self.query(terminal=Terminal("y\n"))
        self.assertIn("555", text)
        self.assertIn("--retry", text)
        self.assertNotIn("private-reply", text)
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
        self.assertEqual(self.send.call_count, 3)
