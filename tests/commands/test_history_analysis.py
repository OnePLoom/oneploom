"""실제 Git 이력으로 문서별 원문·동의·저장 경계를 검사한다."""

from dataclasses import replace
import json
import os
import subprocess
import unittest

from oneploom.errors import Problem
from oneploom.wiki import commit_notes, manuscript
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


class SelectedNotesTests(unittest.TestCase):
    def test_one_commit_with_independent_edits_needs_the_selected_location(self):
        target = {"source": 0, "role": "decision", "scope": "primary"}
        parts = [{"root": "history", "path": "abc/after/" + path, "commit": "abc", "first": 1,
                  "text": "first\ncontext\nsecond\n", "changed": [[1, 1], [3, 3]]} for path in ("a", "b")]
        choice = commit_notes.select(target, [("abc", 2, "취소")], parts)
        evidence = [{"source": 1, "line": 1}, {"source": 3, "line": 2}]
        judgement = {"relation": "supported", "statement": "취소 시 원래 선택을 유지했다.", "evidence": evidence}
        candidate = dict(choice.verify({"items": [judgement]}), revision=0)
        for source, line in ((1, 1), (1, 2), (1, 3), (2, 1)):
            with self.subTest(source=source, line=line):
                page = dict(target, evidence=[{"source": source, "line": line}])
                edition = manuscript.Edition("original", 1, {"pages": [page]})
                self.assertEqual(commit_notes.pending(candidate, edition, parts), (source, line) != (1, 1))

    def test_each_selected_explanation_requires_a_verdict_and_matching_locations(self):
        changes = [{"root": "history", "path": f"{key}/after/example", "changed": [[4, 4]], "commit": key,
                    "first": 3, "text": "context\nupdate\n"} for key in ("a", "b")]
        selection = commit_notes.select({"path": "existing.md"}, [("a", 9, "First reason"), ("b", 5, "Unclear")],
                                        changes)
        note = {"source": 3, "line": 9}
        other = {"source": 4, "line": 5}
        proof = {"source": 1, "line": 4}
        supported = {"relation": "supported", "statement": "변경에 명시된 이유", "evidence": [note, proof]}
        excluded = {"relation": "insufficient", "statement": "배경을 설명하지 않았다.", "evidence": [other]}
        for bad in ([], [supported], [excluded],
                    [excluded, dict(supported, evidence=[note, dict(proof, line=3)])],
                    [excluded, dict(supported, evidence=[note, dict(proof, source=2)])],
                    [excluded, dict(supported, evidence=[note, other, proof])],
                    [excluded, dict(supported, statement="First reason")]):
            with self.subTest(items=bad), self.assertRaises(Problem):
                selection.verify({"items": bad})
        result = selection.verify({"items": [supported, excluded]})
        self.assertEqual([i["statement"] for i in result["items"]], [supported["statement"]])
        self.assertEqual([i["statement"] for i in result["excluded"]], [excluded["statement"]])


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
        number, _ = source["text"].splitlines()[0].split("|", 1)
        self.assertEqual(int(number), source["first"])
        return {"source": source["source"], "line": int(number)}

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
            return {"items": [{"relation": "supported", "statement": "당시 반올림을 위해 시간을 바꿨다.",
                               "evidence": refs}]}, {}
        self.assertNotIn(b"Two unrelated changes", prompt)
        self.assertNotIn(b"Staff planning", prompt)
        self.assertNotIn(b"Reason for rounding", prompt)
        data = json.loads(prompt[prompt.index(b'{"allow_features"'):])
        self.prior = [s for s in data["sources"] if s["root"] == "history"]
        if self.prior:
            self.final = self.result([self.page("# 과거 변경\n\n기준이 변경됐다.\n", source=0, role="contract",
                                               ref=self.prior[0]["source"])])
            self.final["pages"][0]["evidence"][0]["line"] = self.prior[0]["first"]
        else:
            self.final = self.result([self.page()])
        return super().respond(*args)

    def approve(self, *flags):
        notice = self.query(*flags)
        return self.query(*flags, "--approve-analysis", notice["analysis_ref"], code=0)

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
        item = result["manuscript"]["pages"][0]
        self.assertEqual(item["evidence"][0]["source"], self.prior[0]["source"])
        self.assertEqual(self.prior[0]["path"], self.revision + "/before/primary/rules.py")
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
        explicit = self.query("--document", "rules.md", "--history", "1")
        self.assertNotIn("changes", explicit)
        self.assertIn("요구사항 문서만", explicit["history_notice"])
        self.assertEqual(explicit["history_notice"],
                         self.query("--plan", "--document", "rules.md", "--history", "1", code=0)["history_notice"])
        self.assertEqual(plan["changes"]["commits"], [self.revision])
        self.send.assert_not_called()
        result = self.approve("--history", "1")
        self.assertEqual(plan["changes"], result["changes"])
        checked = self.approve("--requirements", "--recheck", "1")
        self.assertEqual(checked["record"]["recheck_of"], 1)
        self.assertNotIn("changes", checked)
        self.assertEqual(self.send.call_count, 6)
        self.assertEqual(self.prior, [])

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
        self.assertTrue(self.query(code=0)["reused"])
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

    def test_shallow_boundary_is_not_evidence_of_a_file_addition(self):
        self.code.write_bytes(self.code.read_bytes() + b"allow_changes = False\n")
        latest = self.commit("Limit permissions")
        (self.root / ".git/shallow").write_bytes(self.revision.encode() + b"\n")
        result = self.approve("--history", "2")
        self.assertEqual(result["changes"]["commits"], [latest])
        self.assertEqual([s["side"] for s in self.prior], ["before", "after"])
        self.assertTrue(result["changes"]["shallow"])
        self.assertTrue(result["completion"]["history_gap"])
        self.assertEqual(result["completion"]["status"], "incomplete")
        self.assertTrue(self.query("--history", "2", code=0)["reused"])
        self.assertEqual(self.send.call_count, 3)

    def test_shallow_head_only_allows_current_review_without_sending_a_false_addition(self):
        (self.root / ".git/shallow").write_bytes(self.revision.encode() + b"\n")
        result = self.approve("--history", "2")
        self.assertEqual(result["changes"]["commits"], [])
        self.assertEqual(self.prior, [])
        self.assertTrue(result["completion"]["history_gap"])
        self.assertEqual(result["completion"]["status"], "incomplete")
        self.assertEqual(result["manuscript"], self.final)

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
        self.assertNotIn(older, notice["changes"]["commits"])
        self.assertNotIn(recent, notice["changes"]["commits"])
        self.send.assert_not_called()
        record = self.query("--approve-analysis", notice["analysis_ref"], code=0)
        for request in self.send.call_args_list:
            body = request.args[-1]
            self.assertNotIn(b"private.py", body)
            self.assertNotIn(b"image.bin", body)
            self.assertIn(b'"withheld"', body)
        self.args = self.args[:3]
        plan = self.query("--draft", "1", code=0)
        applied = self.approve_plan(plan)
        self.assertTrue((self.wiki / "contracts/primary.md").is_file())
        for result in (record, plan, applied, self.query("--review", "1", code=0)):
            self.assertEqual(result["completion"]["withheld"], counts)
            self.assertEqual(result["completion"]["status"], "incomplete")
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(held.read_bytes(), b"token=EXCLUDED_VALUE\n")

    def test_single_oversize_line_never_splits_a_history_pair_or_blocks_other_sources(self):
        past = self.code.parent / "report.html"
        line = b"EXCLUDED_" + b"[] " * 35000
        past.write_bytes(line)
        created = self.commit("generated")
        past.write_bytes(b"short version\n")
        replaced = self.commit("replaced")
        (self.code.parent / "table.txt").write_bytes(b"start\n" + line + b"\nend\n")
        notice = self.query()
        self.assertEqual(notice["stage"], "analysis_consent")
        self.assertEqual(notice["withheld"], {"split_required": 1})
        self.assertEqual(notice["changes"]["skipped"], 2)
        self.assertTrue({created, replaced}.isdisjoint(notice["changes"]["commits"]))
        self.assertIn(self.revision, notice["changes"]["commits"])
        record = self.query("--approve-analysis", notice["analysis_ref"], code=0)
        for request in self.send.call_args_list:
            self.assertNotIn(b"table.txt", request.args[-1])
            self.assertIn(b"short version", request.args[-1])
        self.assertTrue(record["completion"]["history_gap"])
        self.assertEqual(record["completion"]["status"], "incomplete")

    def test_sensitive_old_blob_omits_both_sides_without_blocking_current_requirements(self):
        self.code.write_bytes(b"password = EXCLUDED_SECRET\n")
        self.commit("old")
        self.code.write_bytes(b"limit = 100\n")
        self.commit("new")
        result = self.approve("--history", "2")
        self.assertEqual(self.prior, [])
        self.assertEqual(result["changes"]["skipped"], 2)
        self.assertTrue(result["changes"]["findings"])
        self.assertTrue(result["completion"]["history_gap"])
        self.assertEqual(result["completion"]["status"], "incomplete")
        self.assertEqual(result["manuscript"], self.final)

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
        item, = review["decision_evidence"][0]["items"]
        self.assertTrue(review["decision_review"])
        self.assertEqual(review["excluded_notes"], [])
        self.assertIn("당시 반올림", item["statement"])
        self.assertNotIn("Reason for rounding", str(review))
        self.assertNotIn(b"Reason for rounding", self.path.read_bytes())
        self.assertNotIn("당시 반올림", str(self.query("--draft", "1", code=0)))
        other = self.correct(review, dict(review["manuscript"], review="다른 문서의 변경을 확인했습니다."))
        self.assertTrue(other["decision_review"])
        self.assertEqual(self.query("--draft", "1", code=0)["completion"]["status"], "needs_review")
        decision = self.page(f"# 당시 설명\n\n{item['statement']} ({self.revision})\n", source=0, role="decision")
        pages = [*other["manuscript"]["pages"], decision]
        wrong = self.correct(other, self.result(pages))
        self.assertTrue(wrong["decision_review"])
        history = next(s for s in review["sources"] if s["root"] == "history"
                       and s["path"].startswith(self.revision + "/") and s["changed"])
        decision["evidence"] = [{"source": history["source"], "line": history["changed"][0][0]}]
        done = self.correct(wrong, self.result(pages))
        self.assertFalse(done["decision_review"])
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
