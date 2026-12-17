"""실제 Git 이력으로 문서별 원문·동의·저장 경계를 검사한다."""

from dataclasses import replace
import json
import os
import subprocess
import unittest

from oneploom.wiki import commit_notes, details
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows 연결과 Git 이력")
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
        self.send.side_effect = self.respond

    def _first_line(self, source):
        number, text = source["text"].splitlines()[0].split("|", 1)
        self.assertEqual(int(number), source["first"])
        return {"source": source["source"], "line": int(number), "quote": text}

    def respond(self, *args):
        schema, prompt = args[-2:]
        self.assertNotIn(b"EXCLUDED_", prompt)
        self.assertNotIn(b"example.invalid", prompt)
        if schema == commit_notes.SCHEMA:
            data = json.loads(prompt[prompt.index(b'{"target":'):])
            self.assertIn(b"Reason for rounding", prompt)
            self.assertNotIn(b"Two unrelated changes", prompt)
            self.assertNotIn(b"Staff planning", prompt)
            self.assertNotIn(b"rules.md", prompt)
            refs = [self._first_line(s) for s in data["sources"]]
            return {"items": [{"statement": "당시 반올림을 위해 시간을 바꿨다.", "evidence": refs}]}, {}
        self.assertNotIn(b"Two unrelated changes", prompt)
        self.assertNotIn(b"Staff planning", prompt)
        if "source_checks" in schema["properties"]:
            self.assertNotIn(b"limit = 50", prompt)
            self.assertNotIn(b"Reason for rounding", prompt)
            return self.candidate, {}
        data = json.loads(prompt[prompt.index(b'{"targets":'):])
        sources = data["sources"]
        if schema == details.ROUTING:
            self.assertNotIn(b"Reason for rounding", prompt)
            self.prior = [s for s in sources if s["root"] == "history"]
            indexes = [s["source"] for s in self.prior if s["commit"] == self.revision and s["side"] == "after"]
            return {"routes": [
                {"target": goal["target"], "status": "needed" if indexes and goal["role"] == "contract" else "insufficient",
                 "reason": "계약 변경을 확인합니다.", "sources": indexes if goal["role"] == "contract" else [],
                 "related": [], "owner": 0, "standalone": True} for goal in data["targets"]]}, {}
        self.assert_document_request(schema, prompt)
        self.assertNotIn(b"Reason for rounding", prompt)
        refs = [self._first_line(s) for s in sources]
        return {"items": [{"basis": "observed", "statement": "기본 시간이 50밀리초에서 100밀리초로 변경됐다.",
                           "related": [], "evidence": refs}]}, {}

    def approve(self, *flags):
        notice = self.query(*flags)
        return self.query(*flags, "--approve-analysis", notice["analysis_ref"], code=0)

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
        result = self.query("--approve-analysis", notice["analysis_ref"], code=0)
        self.assertTrue(self.prior)
        self.assertTrue(all(row["file"] == "primary/rules.py" for row in self.prior))
        self.assertIn("인증", result["security_review"])

    def test_selected_changes_have_distinct_time_and_reopen_without_sending(self):
        notice = self.query("--history", "1")
        self.assertEqual(notice["changes"]["commits"], [self.revision])
        self.assertIn("커밋 제목", notice["conditions"])
        self.assertEqual(self.query("--no-history", "--approve-analysis", notice["analysis_ref"])["reason"],
                         "analysis_changed")
        self.send.assert_not_called()
        result = self.approve("--history", "1")
        self.assertEqual([p["side"] for p in self.prior], ["before", "after"])
        self.assertTrue(result["changes"]["more"])
        self.assertIn("--history", result["changes"]["action"])
        item = result["details"]["documents"][0]["items"][0]
        self.assertEqual(item["basis"], "historical")
        self.assertEqual(item["evidence"][0]["path"], self.revision + "/before/primary/rules.py")
        self.args = self.args[:3]
        reopened = self.query("--review", "1", code=0)
        self.assertEqual(reopened["changes"], result["changes"])
        self.assertEqual(self.send.call_count, 3)
        draft = self.query("--draft", "1", code=0)
        self.assertIn("과거 변경", str(draft))
        self.assertNotIn("Reason for rounding", str(draft))
        self.assertNotIn(b"EXCLUDED_", self.path.read_bytes())

    def test_plan_and_recheck_preserve_scope_without_sending_history_for_requirements(self):
        plan = self.query("--plan", "--history", "1", code=0)
        self.assertEqual(plan["changes"]["commits"], [self.revision])
        self.send.assert_not_called()
        result = self.approve("--history", "1")
        self.assertEqual(plan["changes"], result["changes"])
        checked = self.approve("--requirements", "--recheck", "1")
        self.assertEqual(checked["record"]["recheck_of"], 1)
        self.assertNotIn("changes", checked)
        self.assertEqual(self.send.call_count, 4)

    def test_plan_explains_why_the_old_path_is_outside_the_selected_history(self):
        self.code.rename(self.code.with_name("current.py"))
        move = self.commit("Move the file")
        plan = self.query("--plan", code=0)
        self.assertEqual(plan["changes"]["commits"], [move])
        self.assertIn("현재 경로", plan["changes"]["scope"])
        self.assertNotIn("changes", self.query("--plan", "--no-history", code=0))
        self.send.assert_not_called()

    def test_default_excludes_descriptions_and_no_history_excludes_changes(self):
        first = self.approve()
        self.assertEqual(len(first["changes"]["commits"]), 2)
        self.assertEqual(self.query(code=0)["details"]["started"], [])
        analyze = self.args
        self.args = analyze[:-2] + ["--review"]
        self.assertEqual(self.query(code=0)["changes"], first["changes"])
        self.args = analyze
        self.assertEqual(self.send.call_count, 3)
        second = self.approve("--no-history")
        self.assertEqual(self.prior, [])
        self.assertNotIn("changes", second)
        self.assertNotEqual(first["record"]["id"], second["record"]["id"])
        self.args = self.args[:-2] + ["--review"]
        self.assertEqual(self.query()["reason"], "review_history_choice")
        self.assertEqual(self.query("1", code=0)["changes"], first["changes"])
        self.assertNotIn("changes", self.query("2", code=0))

    def test_sensitive_old_blob_omits_both_sides_without_blocking_current_requirements(self):
        self.code.write_bytes(b"password = EXCLUDED_SECRET\n")
        self.commit("old")
        self.code.write_bytes(b"limit = 100\n")
        self.commit("new")
        result = self.approve("--history", "2")
        self.assertEqual(self.prior, [])
        self.assertEqual(result["changes"]["skipped"], 2)
        self.assertTrue(result["changes"]["findings"])
        self.assertEqual(result["items"][0]["basis"], "observed")

    def test_revision_change_invalidates_consent_before_any_send(self):
        notice = self.query()
        self.code.write_bytes(b"limit = 60\n")
        self.commit("first change")
        self.code.write_bytes(b"limit = 100\n")
        self.commit("revert")
        self.assertEqual(self.query("--approve-analysis", notice["analysis_ref"])["reason"], "analysis_changed")
        self.send.assert_not_called()

    def notes(self, answer, *, code=0, retry=False):
        return self.query("--resume", "1", "--commit-notes", "--model-id", "simple",
                          *(["--retry"] if retry else []), terminal=Terminal(answer), code=code)

    def test_note_selection_and_approval_have_separate_boundaries_and_no_raw_copies(self):
        self.approve()
        self.policy.return_value = replace(self.policy.return_value, fingerprint="changed",
                                           chat_hooks=("SessionStart · .codex/team.py",))
        self.args = self.args[:3]
        self.assertEqual(self.query("--resume", "1", "--commit-notes", code=2)["reason"], "invalid_commit_notes")
        self.notes("\n", code=4)
        self.assertIn(".codex/team.py", self.notes("1\n2\n\n", code=4))
        self.assertEqual(self.send.call_count, 3)
        self.assertIn("당시 반올림", self.notes("1\n2\ny\n"))
        self.assertEqual(self.send.call_count, 4)
        self.assertIn("재사용", self.notes("1\n2\n"))
        review = self.query("--review", "1", code=0)
        self.assertEqual(review["details"]["note_results"][0]["count"], 1)
        self.assertNotIn("Reason for rounding", str(review))
        self.assertNotIn(b"Reason for rounding", self.path.read_bytes())
        plan = self.query("--draft", "1", code=0)
        self.assertIn("당시 설명", str(plan))
        request = {"plan_ref": plan["plan_ref"], "decision": "approved",
                   "evidence": {"channel": "agent", "response": "y"}}
        self.query("--draft", "1", "--apply", "--input", "-", body=json.dumps(request), code=0)
        doc = (self.wiki / "decisions/primary.md").read_text(encoding="utf-8")
        self.assertIn(self.revision, doc)
        self.assertNotIn("Reason for rounding", doc)
        self.assertNotIn("Staff planning", doc)
        self.assertIn("당시 설명", doc)
        self.assertEqual(self.code.read_bytes(), b"limit = 100\n")
        self.assertEqual(self.send.call_count, 4)

    def test_notes_interrupted_no_implicit_retry(self):
        self.approve()
        self.args = self.args[:3]
        self.send.side_effect = KeyboardInterrupt
        self.notes("1\n2\ny\n", code=4)
        self.send.side_effect = self.respond
        self.notes("1\n2\n", code=3)
        self.assertEqual(self.send.call_count, 4)
        self.assertIn("당시 반올림", self.notes("1\n2\ny\n", retry=True))
        self.assertEqual(self.send.call_count, 5)

    def test_unsafe_description_never_displayed_or_sent(self):
        self.code.write_bytes(b"limit = 75\n")
        self.commit("token = EXCLUDED_DESCRIPTION")
        self.code.write_bytes(b"limit = 100\n")
        self.revision = self.commit("back")
        self.approve()
        self.args = self.args[:3]
        self.assertIn("보류", self.notes("2\n", code=3))
        self.assertEqual(self.send.call_count, 3)
