from dataclasses import replace
import json
import os
import unittest
from unittest.mock import patch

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
        context = ModelContext("second-engine", "large", "현재 대화 설정", "account-A", "thread-A")
        self.catalog.return_value = replace(CATALOG, context=context)
        return self.catalog.return_value

    def test_chat_does_not_repeat_private_paths_from_diagnostics_or_saved_scope(self):
        self.chat_catalog()
        self.args.remove("--requirements")
        held = self.code.parent / "local_settings.py"
        held.write_bytes(b"token=EXCLUDED_VALUE\n")
        self.args[self.args.index("--scope") + 1] = str(held)
        blocked = self.query()
        self.assertNotIn("analysis_ref", blocked)
        self.assertEqual(blocked["findings"], {"sensitive_content": 1})

        self.args.extend(["--scope", str(self.code)])
        plan = self.query("--plan")
        notice = self.query()
        self.assertEqual(notice["withheld"], blocked["findings"])
        review = self.open_review(notice=notice)
        pending = self.local("--resume", code=0)
        self.assertEqual(pending["records"][0]["id"], review["record"]["id"])
        resumed = self.local("--resume", str(review["record"]["id"]), code=0)
        self.assertEqual(resumed["sources"], review["sources"])
        self.assertIn("primary/rules.py", str(review["sources"]))
        for reply in (blocked, plan, notice, review, pending, resumed):
            for hidden in (held.name, "skip.py"):
                self.assertNotIn(hidden, str(reply))

        # 표시에서 뺀 경로도 로컬에서 다시 대조한다. 보류가 풀렸다고 예전 동의로 열지 않는다.
        held.write_bytes(b"public = True\n")
        changed = self.local("--review", str(review["record"]["id"]))
        self.assertEqual(changed["reason"], "resume_source_changed")

    def test_consent_authorizes_reading_only_and_never_launches_a_second_chat(self):
        self.chat_catalog()
        before = self.document.read_bytes()
        with patch("oneploom.commands.publication.prepare_launch", side_effect=AssertionError("extra launch")):
            notice = self.query()
            self.assertEqual(notice["required"], "analysis_consent")
            self.assertEqual(notice["analysis"]["effort"], "large")
            self.assertIn("/model", notice["model_help"])
            self.assertNotIn("account-A", str(notice))
            self.assertNotIn("thread-A", str(notice))
            self.assertEqual(self.query("--continue-analysis", notice["analysis_ref"])["reason"], "analysis_changed")
            self.assertEqual(self.local("--review", "1")["reason"], "review_not_found")
            entry = self.allow(notice=notice)
            self.assertFalse(entry["record"]["received"])
            self.assertNotIn("manuscript", entry)
            self.assertNotIn("usage", entry)
            self.assertEqual(self.local("--draft", "1")["reason"], "manuscript_required")
            waiting, = self.local("--resume", code=0)["records"]
            self.assertTrue(waiting["first_pending"])
            review = self.local("--review", "1", code=0)
            self.assertEqual([r["source"] for r in review["sources"]], [1, 2])
            self.assertTrue(self.correct(review, self.final)["review_saved"])
            self.assertEqual(self.local("--review", "1", code=0)["manuscript"], self.final)
            self.assertEqual(self.document.read_bytes(), before)

    def test_current_thread_can_continue_but_cannot_reuse_a_different_transfer(self):
        catalog = self.chat_catalog()
        notice = self.query()
        self.allow(notice=notice)
        other = self.root / "other"
        other.mkdir()
        (other / "module.py").write_bytes(b"available = True\n")
        self.args[self.args.index("--scope") + 1] = str(other)
        following = self.query(code=0)
        self.assertEqual(following["required"], "continue_analysis")
        self.assertEqual(self.query("--continue-analysis", notice["analysis_ref"])["reason"], "analysis_changed")
        self.query("--continue-analysis", following["analysis_ref"], code=0)
        for change in (dict(effort="small"), dict(account_key="account-B"), dict(thread_key="thread-B"),
                       dict(model="first-engine", effort="suggested")):
            with self.subTest(change=change):
                self.catalog.return_value = replace(catalog, context=replace(catalog.context, **change))
                self.assertEqual(self.query()["required"], "analysis_consent")
                self.assertEqual(self.query("--continue-analysis", following["analysis_ref"])["reason"], "analysis_changed")

    def test_first_consent_in_a_new_chat_is_kept_when_it_reopens_an_existing_record(self):
        catalog = self.chat_catalog()
        first = self.allow()
        self.catalog.return_value = replace(catalog, context=replace(catalog.context, thread_key="thread-B"))
        second = self.allow()
        self.assertTrue(second["reused"])
        self.assertEqual(first["record"], second["record"])
        self.assertEqual(self.query(code=0)["required"], "continue_analysis")

    def test_refusing_or_changing_source_before_approval_keeps_storage_empty(self):
        ref = self.query()["analysis_ref"]
        self.code.write_bytes(b"limit = 200\n")
        self.assertEqual(self.query("--approve-analysis", ref)["reason"], "analysis_changed")
        self.assertEqual(self.local("--resume", code=0)["records"], [])

    def test_only_authorized_sources_and_exact_line_ranges_are_visible(self):
        self.code.write_bytes(b"limit = 100\r\n\r\ncheck = limit > 1\nreturn_value = check\r")
        self.document.write_bytes(b"# Other\nEXCLUDED_FIRST\n# Api\nPublic\n# Extra\nEXCLUDED_SECOND\n")
        self.open_review()
        with self.workspace_only():
            self.catalog.side_effect = AssertionError("local access")
            self.discover.side_effect = AssertionError("local access")
            args = ["--review", "1", "--source"]
            parts = self.local(*args, "2", "--source", "1", "--source", "2", code=0)["sources"]
            self.assertEqual([p["source"] for p in parts], [2, 1])
            self.assertEqual(parts[0]["text"], "3|# Api\n4|Public\n")
            self.assertIn("1|limit = 100", parts[1]["text"])
            excerpt, = self.local(*args, "1", "--lines", "2-3", code=0)["sources"]
            self.assertEqual(excerpt["text"].splitlines(), ["", "3|check = limit > 1"])
            for number, interval in (("2", "2-4"), ("2", "3-5"), ("1", "3-1"), ("0", "1-2"), ("3", "1-2")):
                with self.subTest(number=number, lines=interval):
                    self.assertEqual(self.local(*args, number, "--lines", interval)["reason"], "invalid_source")
            self.code.write_bytes(b"new_input = True\n")
            self.assertEqual(self.local(*args, "1")["reason"], "resume_source_changed")

    def test_unsafe_draft_and_bad_citation_never_replace_the_pending_record(self):
        review = self.open_review()
        for page, reason in ((self.page("# Api\ncontact@example.invalid\n"), "sensitive_manuscript"),
                             (self.page(ref=99), "invalid_manuscript")):
            with self.subTest(reason=reason):
                error = self.correct(review, self.result([page]), code=3)
                self.assertEqual(error["reason"], reason)
                self.assertNotIn("@example", str(error))
                if reason == "sensitive_manuscript":
                    self.assertIn("pages[1].markdown", error["message"])
                    self.assertIn("2줄", error["message"])
                else:
                    self.assertIn("pages[1].evidence[1]", error["message"])
        self.assertEqual(self.local("--review", "1", code=0)["review_ref"], review["review_ref"])
        saved = self.correct(review, self.final)
        self.assertEqual(self.correct(review, self.final, code=3)["reason"], "review_changed")
        self.assertEqual(self.local("--review", "1", code=0)["review_ref"], saved["review_ref"])

    def test_recheck_uses_only_current_materials_and_keeps_the_decision_in_its_record(self):
        first = self.submit()
        self.correct(first, self.result([self.page("# Api\nPrior decision\n")]))
        self.args += ["--recheck", "1"]
        other = self.open_review()
        self.assertEqual(other["record"]["recheck_of"], 1)
        self.assertNotIn("Prior decision", str(other))
        self.assertNotIn("Prior decision", str(self.local("--review", "2", "--source", "2", code=0)))
        self.assertIn("Prior decision", str(self.local("--review", "1", code=0)))

    def test_terminal_selection_opens_one_interactive_conversation_with_no_original_text_in_prompt(self):
        launch = Launch(("codex",), self.root, None, "", "", None, (), None, ())
        self.args = self.args[:-1] + ["second", "--effort", "large"]
        with patch("oneploom.commands.publication.prepare_launch", return_value=launch) as prepare, \
                patch("oneploom.commands.publication.run_launch", return_value=0) as start:
            output = self.query(terminal=Terminal("Y\n"), code=0)
        self.assertIn("토큰", output)
        self.assertEqual(prepare.call_args.kwargs["arguments"],
                         ["--model=second-engine", '--config=model_reasoning_effort="large"'])
        start.assert_called_once()
        command = start.call_args.args[0].command
        self.assertEqual(command[:-1], ("codex",))
        self.assertTrue(command[-1].startswith("$oneploom-reconstruct --review 1 "))
        self.assertNotIn("rules.py", command[-1])
        self.assertFalse(self.local("--review", "1", code=0)["record"]["received"])

    def test_enter_eof_and_explicit_no_leave_no_record(self):
        before = self.files()
        for answer, code in (("\n", 4), ("N\n", 4), ("", 3)):
            output = self.query(terminal=Terminal(answer), code=code)
            self.assertIn("Enter=취소", output)
            self.assertIn("oneploom reconstruct --models", output)
            self.assertIn("--model-id", output)
            self.assertIn("--effort", output)
            self.assertIn("토큰", output)
        self.assertEqual(self.files(), before)

    def test_terminal_answer_opens_only_after_confirmation_and_passes_no_reply(self):
        self.final = self.result([], questions=["원문과 다른 기본 정책을 적용하나요?"])
        self.submit()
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
                self.assertTrue(command[-1].startswith("$oneploom-reconstruct --review 1 "))
                self.assertNotIn(self.final["questions"][0], command[-1])

    def test_windows_context_request_identifies_each_effect_without_executing_it(self):
        self.chat_catalog()
        self.args = self.args[:3]
        original = self.files()
        self.catalog.side_effect = Problem("codex_user_context_required", "원래 환경을 확인하세요.", 3)
        scope = ["--chat", "--scope", str(self.code)]
        cases = [
            (["--models", "--chat"], "lookup"),
            (["--plan", *scope], "lookup"),
            (["--requirements", *scope], "lookup"),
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
        self.assertEqual(self.catalog.call_count, len(cases))
        self.assertEqual(self.files(), original)

    def test_previous_manuscript_format_does_not_hide_current_questions(self):
        self.final["questions"] = ["기준을 확인할까요?"]
        self.submit()
        with self.tx(write=True) as db:
            entry = analysis_store.AnalysisRecord(*db.execute(analysis_store._RECORD).fetchone())
            data = json.loads(db.execute("SELECT candidate FROM requirement_analyses").fetchone()[0])
            for key in ("limitations", "review_evidence"):
                del data["manuscript"][key]
            previous = json.dumps(data)
            entry = replace(entry, input_ref="a" * 64)
            db.execute("UPDATE requirement_analyses SET candidate=?,result_sha256=?,input_ref=?",
                       (previous, entry.digest(previous), entry.input_ref))
        self.submit()
        self.args = self.args[:3]
        current, = self.query("--resume", code=0)["records"]
        self.assertEqual(current["id"], 2)
        self.assertEqual(self.query("--review", "1")["reason"], "old_analysis")
        self.assertEqual(self.query("--resume", "2", code=0)["manuscript"], self.final)

    def test_corrupt_local_record_does_not_provide_an_approval_target(self):
        self.submit()
        with self.tx(write=True) as db:
            db.execute("UPDATE requirement_analyses SET candidate='{}'")
        self.assertEqual(self.local("--review", "1")["reason"], "invalid_analysis_record")
