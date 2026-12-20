"""실제 Git 이력으로 문서별 원문·동의·저장 경계를 검사한다."""

from dataclasses import replace
import os
import subprocess
import unittest
from unittest.mock import patch

from oneploom.codex.model_context import ModelContext
from tests.commands.requirements_fixture import RequirementsFixture
from tests.commands.test_reconstruction_plan import CATALOG
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows Git 변경분과 설명 선택")
class HistoryAnalysisTests(RequirementsFixture, unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
             "-c", "commit.gpgSign=false", *args], stderr=subprocess.PIPE)

    def commit(self, message):
        self.git("add", "--", "primary", "staff")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").decode().strip()

    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")
        self.staff = self.root / "staff"
        self.staff.mkdir()
        self.hidden = self.staff / "notes.txt"
        self.hidden.write_text("EXCLUDED_STAFF")
        self.code.write_bytes(b"# timing\nlimit = 50\n")
        self.commit("EXCLUDED_OLD_TITLE")
        self.code.write_bytes(b"limit = 100\n")
        self.hidden.write_text("EXCLUDED_ARCHIVE")
        self.revision = self.commit("Two unrelated changes\n\nReason for rounding\nStaff planning")

    def approve(self, *flags):
        notice = self.query(*flags)
        entry = self.query(*flags, "--approve-analysis", notice["analysis_ref"], code=0)
        record = str(entry["record"]["id"])
        review = self.local("--review", record, code=0)
        history = [str(s["source"]) for s in review["sources"] if s["root"] == "history"]
        self.prior = []
        if history:
            options = [arg for number in history for arg in ("--source", number)]
            self.prior = self.local("--review", record, *options, code=0)["sources"]
        self.assertNotIn("Reason for rounding", str(self.prior))
        self.assertNotIn("Staff planning", str(self.prior))
        return review

    def test_project_handler_is_not_product_history_and_nested_user_code_still_is(self):
        handler = self.root / "oneploom/followup.py"
        user = self.code.parent / "oneploom/followup.py"
        for path in (handler, user):
            path.parent.mkdir()
        for version in ("before", "after"):
            handler.write_text("EXCLUDED_HANDLER_" + version)
            user.write_text("workflow_" + version)
            self.git("add", "oneploom")
            self.commit(version)
        self.args.extend(["--scope", str(handler.parent)])
        self.approve("--history", "1")
        self.assertEqual([item["file"] for item in self.prior], ["primary/oneploom/followup.py"] * 2)
        self.assertIn("workflow_before", self.prior[0]["text"])
        self.assertIn("workflow_after", self.prior[1]["text"])

    def test_secret_profiles_stay_out_of_current_sources_and_history(self):
        private = self.code.with_name("application-secret.prod.YAML")
        private.write_bytes(b"days: EXCLUDED_OLD")
        self.commit("add profile")
        private.write_bytes(b"days: EXCLUDED_CURRENT")
        self.code.write_bytes(b"limit = 100\n# primary\n")
        self.revision = self.commit("adjust both profiles")
        notice = self.query()
        self.assertNotIn(private.name, str(notice["sources"]))
        self.assertIn("--exclude", notice["conditions"])
        result = self.approve()
        self.assertTrue(self.prior)
        self.assertTrue(all(row["file"] == "primary/rules.py" for row in self.prior))
        self.assertIn("인증", result["security_review"])

    def test_selected_changes_have_distinct_time_and_reopen_without_sending(self):
        notice = self.query("--history", "1")
        self.assertNotIn("history", notice)
        self.assertEqual(notice["changes"]["commits"], [self.revision])
        self.assertIn("커밋 제목", notice["conditions"])
        self.assertEqual(self.query("--no-history", "--approve-analysis", notice["analysis_ref"])["reason"],
                         "analysis_changed")
        result = self.approve("--history", "1")
        self.assertEqual([p["side"] for p in self.prior], ["before", "after"])
        self.assertTrue(result["changes"]["more"])
        self.assertIn("--history", result["changes"]["action"])
        self.assertEqual(self.prior[0]["path"], self.revision + "/before/primary/rules.py")
        self.assertIn("limit = 50", self.prior[0]["text"])
        self.assertIn("limit = 100", self.prior[1]["text"])
        page = self.page("# Api\n과거 변경과 현재 값을 구별한다.\n", ref=self.prior[0]["source"])
        self.correct(result, self.result([page]))
        reopened = self.local("--review", "1", code=0)
        self.assertEqual(reopened["changes"], result["changes"])
        draft = self.local("--draft", "1", code=0)
        self.assertIn("과거 변경", str(draft))
        self.assertNotIn("Reason for rounding", str(draft))
        self.assertNotIn(b"EXCLUDED_", self.path.read_bytes())

    def test_first_actual_history_in_chat_needs_permission_after_current_document(self):
        self.args = self.args[:-2] + ["--chat"]
        ctx = ModelContext("simple-engine", None, "설정", "account", "thread")
        self.catalog.return_value = replace(CATALOG, context=ctx)
        self.approve("--document", "rules.md")
        self.assertEqual(self.prior, [])
        notice = self.query()
        self.assertEqual(notice["required"], "analysis_consent")
        self.assertNotIn("history", notice)
        self.approve()
        self.assertEqual(list(dict.fromkeys(s["commit"] for s in self.prior)), notice["changes"]["commits"])
        self.code.write_bytes(b"limit = 100\n# next\n")
        following = self.query(code=0)
        self.assertEqual(following["required"], "continue_analysis")
        self.assertNotIn("history", following)

    def test_plan_and_recheck_preserve_scope_without_sending_history_for_requirements(self):
        plan = self.query("--plan", "--history", "1", code=0)
        self.assertNotIn("history", plan)
        explicit = self.query("--document", "rules.md", "--history", "1")
        self.assertNotIn("changes", explicit)
        self.assertIn("요구사항 문서만", explicit["history_notice"])
        self.assertEqual(explicit["history_notice"],
                         self.query("--plan", "--document", "rules.md", "--history", "1", code=0)["history_notice"])
        self.assertEqual(plan["changes"]["commits"], [self.revision])
        result = self.approve("--history", "1")
        self.assertEqual(plan["changes"], result["changes"])
        self.correct(result, self.final)
        checked = self.approve("--requirements", "--recheck", "1")
        self.assertEqual(checked["record"]["recheck_of"], 1)
        self.assertNotIn("changes", checked)
        self.assertEqual(self.prior, [])

    def test_plan_explains_why_the_old_path_is_outside_the_selected_history(self):
        self.code.rename(self.code.with_name("current.py"))
        move = self.commit("Move the file")
        plan = self.query("--plan", code=0)
        self.assertEqual(plan["changes"]["commits"], [move])
        self.assertIn("현재 경로", plan["changes"]["scope"])
        self.assertNotIn("changes", self.query("--plan", "--no-history", code=0))

    def test_default_excludes_descriptions_and_no_history_excludes_changes(self):
        first = self.approve()
        self.assertEqual(len(first["changes"]["commits"]), 2)
        self.assertTrue(self.allow()["reused"])
        analyze = self.args
        self.args = analyze[:-2] + ["--review"]
        self.assertEqual(self.query(code=0)["changes"], first["changes"])
        self.args = analyze
        second = self.approve("--no-history")
        self.assertEqual(self.prior, [])
        self.assertNotIn("changes", second)
        self.assertNotEqual(first["record"]["id"], second["record"]["id"])
        self.args = self.args[:-2] + ["--review"]
        self.assertEqual(self.query()["reason"], "review_history_choice")
        self.assertEqual(self.query("1", code=0)["changes"], first["changes"])
        self.assertNotIn("changes", self.query("2", code=0))

    def test_shallow_boundary_is_not_evidence_of_a_file_addition(self):
        self.code.write_bytes(self.code.read_bytes() + b"allow_changes = False\n")
        latest = self.commit("Limit permissions")
        (self.root / ".git/shallow").write_bytes(self.revision.encode() + b"\n")
        result = self.approve("--history", "2")
        self.assertEqual(result["changes"]["commits"], [latest])
        self.assertEqual([s["side"] for s in self.prior], ["before", "after"])
        self.assertTrue(result["changes"]["shallow"])
        self.assertIn("action", result["changes"])

    def test_shallow_head_only_allows_current_review_without_sending_a_false_addition(self):
        (self.root / ".git/shallow").write_bytes(self.revision.encode() + b"\n")
        result = self.approve("--history", "2")
        self.assertEqual(result["changes"]["commits"], [])
        self.assertEqual(self.prior, [])

    def test_held_code_and_its_history_stay_out_through_save_and_reopen(self):
        held = self.code.parent / "private.py"
        held.write_bytes(b"EXCLUDED_PREVIOUS\n")
        older = self.commit("Former code")
        held.write_bytes(b"token=EXCLUDED_VALUE\n")
        (self.code.parent / "image.bin").write_bytes(b"\x00EXCLUDED_IMAGE")
        recent = self.commit("Update")
        counts = {"sensitive_content": 1, "binary": 1}
        notice = self.query()
        self.assertEqual(notice["stage"], "analysis_consent")
        self.assertEqual(notice["withheld"], counts)
        self.assertIn("primary/rules.py", str(notice["sources"]))
        for reply in (self.query("--plan"), notice):
            for private in (older, recent, held.name, "image.bin", "skip.py"):
                self.assertNotIn(private, str(reply))
        record = self.approve()
        contract = self.page("# 계약\n공개된 기본값\n", source=0, role="contract")
        self.correct(record, self.result([self.page(), contract], remaining=["비공개 설정 확인"]))
        plan = self.local("--draft", "1", code=0)
        applied = self.approve_plan(plan)
        self.assertTrue((self.wiki / "contracts/primary.md").is_file())
        for result in (record, plan, applied, self.local("--review", "1", code=0)):
            self.assertEqual(result["withheld"], counts)
            for private in (held.name, "image.bin", "skip.py"):
                self.assertNotIn(private, str(result))
        self.assertEqual(held.read_bytes(), b"token=EXCLUDED_VALUE\n")

    def test_long_line_is_available_on_request_without_an_arbitrary_model_budget(self):
        long_line = "[] " * 35000
        past = self.code.parent / "report.html"
        past.write_bytes(long_line.encode())
        created = self.commit("generated")
        past.write_bytes(b"short version\n")
        replaced = self.commit("replaced")
        result = self.approve()
        self.assertTrue({created, replaced}.issubset(result["changes"]["commits"]))
        prior = next(s for s in self.prior if s["commit"] == replaced and s["side"] == "before")
        self.assertEqual(prior["text"], "1|" + long_line)

    def test_sensitive_old_blob_omits_both_sides_without_blocking_current_requirements(self):
        self.code.write_bytes(b"password = EXCLUDED_SECRET\n")
        self.commit("old")
        self.code.write_bytes(b"limit = 100\n")
        self.commit("new")
        result = self.approve("--history", "2")
        self.assertEqual(self.prior, [])
        self.assertEqual(result["changes"]["skipped"], 2)
        self.assertTrue(result["changes"]["findings"])

    def test_repeated_code_uses_the_actual_git_ranges_and_excludes_the_unsafe_pair(self):
        other = self.code.with_name("other.py")
        other.write_bytes(b'dbPassword=";EXCLUDED_SECRET"\n')
        rows = [b"dispatch(default)\n"] * 350
        self.code.write_bytes(b"".join(rows))
        self.commit("register")
        other.write_bytes(b"# current copy\n")
        rows[50] = b"dispatch(first)\n"
        rows[190] = b"dispatch(second)\n"
        self.code.write_bytes(b"".join(rows))
        self.commit("adjust")
        result = self.approve("--history", "1")
        self.assertEqual(result["changes"]["skipped"], 1)
        # 이전 줄은 전부 같아서 Git이 어느 두 줄을 삭제로 표시할지는 고정하지 않는다.
        before = [s for s in self.prior if s["side"] == "before"]
        after = [s for s in self.prior if s["side"] == "after"]
        self.assertEqual(sum(b - a + 1 for s in before for a, b in s["changed"]), 2)
        self.assertEqual([s["changed"] for s in after], [[[51, 51]], [[191, 191]]])
        self.assertEqual([s["first"] for s in after], [43, 183])
        self.assertTrue(all(len(s["text"].splitlines()) == 17 for s in after))

    def test_revision_change_invalidates_consent_before_any_send(self):
        notice = self.query()
        self.code.write_bytes(b"limit = 60\n")
        self.commit("first change")
        self.code.write_bytes(b"limit = 100\n")
        self.commit("revert")
        self.assertEqual(self.query("--approve-analysis", notice["analysis_ref"])["reason"], "analysis_changed")

    def notes(self, answer, *, code=0):
        return self.local("--resume", "1", "--commit-notes", terminal=Terminal(answer), code=code)

    def test_only_chosen_lines_reach_the_same_review_once_without_storing_message_text(self):
        record = self.approve()
        self.assertEqual(self.local("--resume", "1", "--commit-notes", code=2)["reason"], "invalid_commit_notes")
        self.notes("\n", code=4)
        self.notes("1\n2\n\n", code=4)
        tokens = []

        def open_selection(root, connection, args, number, *, notes):
            tokens.append(notes)
            self.assertEqual(number, 1)
            self.assertNotIn(b"Reason for rounding", self.path.read_bytes())
            self.assertNotIn(b"Staff planning", self.path.read_bytes())
            result = self.local("--review", "1", "--notes", notes, code=0)["sources"]
            self.assertEqual(result["lines"], [{"commit": self.revision, "line": 3, "text": "Reason for rounding"}])
            self.assertEqual(result["target"]["path"], "decisions/primary.md")
            self.assertEqual(self.local("--review", "1", "--notes", notes)["reason"], "review_changed")
            return {"operation": "wiki.reconstruct", "stage": "conversation", "message": "검토"}, 0

        with patch("oneploom.commands.publication.terminal", side_effect=open_selection):
            self.notes("1\n2\ny\n")
        self.assertEqual(len(tokens), 1)
        self.assertNotIn("Reason for rounding", str(self.local("--review", "1", code=0)))
        self.assertNotIn(b"Reason for rounding", self.path.read_bytes())
        history = next(s for s in self.prior if s["commit"] == self.revision and s["changed"])
        decision = self.page(f"# 결정 근거\n\n당시의 배경을 기록합니다. ({self.revision})\n", source=0, role="decision")
        decision["evidence"] = [{"source": history["source"], "line": history["changed"][0][0]}]
        self.correct(record, self.result([decision]))
        self.approve_plan(self.local("--draft", "1", code=0))
        doc = (self.wiki / "decisions/primary.md").read_text(encoding="utf-8")
        self.assertIn(self.revision, doc)
        self.assertNotIn("Staff planning", doc)

    def test_an_interrupted_notes_session_cannot_reuse_an_unread_selection(self):
        self.approve()
        with patch("oneploom.commands.publication.terminal", side_effect=KeyboardInterrupt) as launch:
            self.notes("1\n2\ny\n", code=4)
        key = launch.call_args.kwargs["notes"]
        self.assertEqual(self.local("--review", "1", "--notes", key)["reason"], "review_changed")

    def test_unsafe_description_never_displayed_or_sent(self):
        self.code.write_bytes(b"limit = 75\n")
        self.commit("token = EXCLUDED_DESCRIPTION")
        self.code.write_bytes(b"limit = 100\n")
        self.revision = self.commit("back")
        self.approve()
        self.args = self.args[:3]
        self.assertIn("보류", self.notes("2\n", code=3))
