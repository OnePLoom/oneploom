"""사용자가 본 문장만 실제 WIKI에 넣고 승인, 미결 질문과 사용자 편집을 보존한다."""

import json
import os
import unittest
from unittest.mock import patch

from oneploom.commands.arguments import parse_args
from oneploom.commands.prompts import confirm
from oneploom.errors import Problem
from oneploom.installation import editing
from oneploom.installation.wiki_edits import approve_documents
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
    def test_first_review_marks_shared_text_and_preserves_it_when_only_one_feature_is_selected(self):
        shared = self.wiki / "common.md"
        original = b"# Shared\nShared rule\n"
        shared.write_bytes(original)
        entries = json.loads(self.mapping.read_bytes())["entries"]
        entries.append(dict(root="wiki", role="requirements", scope="common", path=shared.name, section="Shared"))
        self.write_json(self.mapping, {"entries": entries})
        self.args.extend(["--document", shared.name, "--document", self.document.name])
        notice = self.query()
        review = self.open_review(notice=notice)
        refs = {s["path"]: s for s in review["sources"] if s["root"] == "wiki"}
        common = refs[shared.name]["source"]
        direct = refs[self.document.name]["source"]
        pages = self.local("--review", "1", "--source", str(common), "--source", str(direct), code=0)
        for docs in (notice["targets"]["documents"], refs.values(), pages["sources"]):
            access = {doc["path"]: doc["references"][0].get("read_only", False) for doc in docs}
            self.assertEqual(access, {shared.name: True, self.document.name: False})
        wrong = self.page("# Shared\nchanged\n", scope="common", source=common)
        self.assertEqual(self.correct(review, self.result([wrong]), code=3)["reason"], "manuscript_target")
        self.correct(review, self.result([self.page(source=direct)]))
        preview = self.local("--draft", "1", code=0)
        self.assertEqual([p["path"] for p in preview["documents"]], [self.document.name])
        self.approve_plan(preview)
        self.assertEqual(shared.read_bytes(), original)
        self.assertIn("기본 조건", self.document.read_text(encoding="utf-8"))

    def prepare(self):
        page = self.page("# Api\n지연 시간은 사용자가 정한 값을 유지합니다.\n")
        page["evidence"].append({"source": 2, "line": 2})
        self.final = self.result([page])
        self.number = str(self.submit()["record"]["id"])
        self.use_local_review()
        self.review_args = self.args
        self.args = self.args[:3] + ["--draft", self.number]
        return self.query(code=0)

    def approval(self, plan):
        if plan.get("continue_batch"):
            return json.dumps({"plan_ref": plan["plan_ref"], "decision": "continue"})
        return json.dumps({"plan_ref": plan["plan_ref"], "decision": "approved",
                           "evidence": {"channel": "agent", "response": "y"}})

    def test_feature_reads_only_linked_parent_rule_but_writes_its_own_section(self):
        parent = self.wiki / "group.md"
        original = b"# Shared\nSHARED_RULE\n# Other\nEXCLUDED_NEIGHBOR\n"
        parent.write_bytes(original)
        entries = json.loads(self.mapping.read_bytes())["entries"]
        entries[0]["context"] = ["group"]
        entries.extend([dict(root="wiki", role="requirements", scope="group", path=parent.name, section="Shared"),
                        dict(root="wiki", role="development", scope="group", path=parent.name, section="Other")])
        self.write_json(self.mapping, {"entries": entries})
        registered = self.mapping.read_bytes()
        previous = self.args
        self.args = previous[:3] + ["--choices"] + previous[4:previous.index("--model-id")]
        choices = self.query(code=0)
        shared, = [doc for doc in choices["documents"] if doc["path"] == parent.name]
        self.assertTrue(shared["references"][0]["read_only"])
        self.assertIn("참고용", self.query(terminal=Terminal(), code=0))
        self.args = previous
        limited = self.query("--document", "rules.md")
        self.assertNotIn(parent.name, {s["path"] for s in limited["sources"]})
        notice = self.query()
        target = next(i for i, source in enumerate(notice["sources"], 1) if source["path"] == "rules.md")
        self.final = self.result([self.page("# Api\n100으로 설정\n", source=target)])
        result = self.submit(notice=notice)
        self.assertNotIn("completion", result)
        number = str(result["record"]["id"])
        self.args = self.args[:3]
        review = self.query("--review", number, code=0)
        shared, = review["unchanged_wiki"]
        self.assertTrue(shared["references"][0]["read_only"])
        self.assertEqual(shared["markdown"], "# Shared\nSHARED_RULE\n")
        self.assertNotIn("EXCLUDED_NEIGHBOR", str(review))
        self.args += ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual([d["path"] for d in plan["documents"]], ["rules.md"])
        self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        self.assertEqual(parent.read_bytes(), original)
        self.assertEqual(self.mapping.read_bytes(), registered)
        changed = self.document.read_text(encoding="utf8")
        self.assertIn("100으로 설정", changed)
        self.assertTrue(changed.endswith("# Extra\nEXCLUDED_SECOND\n"))

    def test_private_backup_stays_with_the_user_who_can_reopen_the_document(self):
        plan = self.prepare()
        original = self.document.read_bytes()
        copies = set((self.root / ".oneploom/state").glob("edit-*"))
        with patch("oneploom.commands.reconstruct.profile_mismatch", return_value=True):
            self.assertEqual(self.query(code=0)["plan_ref"], plan["plan_ref"])
            request = self.query("--apply", "--input", "-", body=self.approval(plan))
        self.assertEqual((request["required"], request["context_action"]), ("user_context", "apply_draft"))
        self.assertEqual(self.document.read_bytes(), original)
        self.assertEqual(set((self.root / ".oneploom/state").glob("edit-*")), copies)

        self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        saved = self.document.read_bytes()
        denied = Problem("file_access_denied", "private copy")
        with patch("oneploom.installation.wiki_edits.read_before_image", side_effect=denied):
            self.assertEqual(self.query()["reason"], "wiki_backup_access_denied")
            with patch("oneploom.commands.reconstruct.profile_mismatch", return_value=True):
                request = self.query()
                self.assertEqual((request["required"], request["context_action"]), ("user_context", "lookup"))
                for review in (self.args[:3] + ["--review"], self.review_args):
                    with self.subTest(scoped="--scope" in review), patch.object(self, "args", review):
                        request = self.query(self.number)
                        self.assertEqual(request["required"], "user_context")
                        self.assertEqual(request["context_action"], "lookup")
                        request = self.query(self.number, "--input", "-", body="{}")
                        self.assertEqual(request["context_action"], "save_review")
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(self.document.read_bytes(), saved)

    def test_next_save_clears_only_the_previous_work_file_without_another_review(self):
        plan = self.prepare()
        with self.workspace_only(), patch.object(editing, "prepared_file_removal", side_effect=Problem("file_busy", "busy")):
            saved = self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        self.assertEqual(saved["cleanup"], "pending")
        work, = (self.root / ".oneploom/state").glob("edit-*/after")
        written = self.document.read_bytes()
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertTrue(work.exists())
        with self.workspace_only():
            self.query("--apply", terminal=Terminal(""), code=0)
        self.assertFalse(work.exists())
        self.assertTrue(work.with_name("before").exists())
        with self.tx() as db:
            self.assertTrue(db.execute("SELECT 1 FROM resource_holds WHERE artifact_id IS NOT NULL "
                                       "AND released_at IS NULL").fetchone())
        self.assertEqual(self.document.read_bytes(), written)

    def test_changed_unselected_section_preserved_and_old_approval_rejected(self):
        plan = self.prepare()
        self.query("--apply", terminal=Terminal("\n"), code=4)
        original = self.document.read_bytes() + b"manual work\n"
        self.document.write_bytes(original)
        self.query("--apply", "--input", "-", body=self.approval(plan))
        self.assertEqual(self.document.read_bytes(), original)
        new = self.query(code=0)
        self.assertNotEqual(new["plan_ref"], plan["plan_ref"])
        self.query("--apply", "--input", "-", body=self.approval(new), code=0)
        self.assertTrue(self.document.read_bytes().endswith(b"# Extra\nEXCLUDED_SECOND\nmanual work\n"))

    def test_saving_a_new_answer_invalidates_an_unapplied_plan(self):
        plan = self.prepare()
        original = self.document.read_bytes()
        draft = self.args
        self.args = draft[:3]
        review = self.query("--review", "1", code=0)
        self.correct(review, self.result([self.page()]))
        self.args = draft
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        self.assertEqual(self.document.read_bytes(), original)
        self.assertEqual(self.edits(), [])

    def interrupt(self, where, plan):
        def stop(*args, **kwargs):
            raise KeyboardInterrupt

        with patch.object(editing, where, new=stop):
            response = self.query("--apply", "--input", "-", body=self.approval(plan), code=4)
        self.assertEqual(response["reason"], "user_cancelled")

    def edits(self):
        with self.tx() as db:
            return db.execute("SELECT attempt_id,result_json FROM file_edits").fetchall()

    def test_approval_without_the_reviewed_document_version_cannot_write(self):
        original = self.document.read_bytes()
        plan = self.prepare()

        def omit_version(store, task, files, evidence):
            del task["request"]["document_batch"]
            return approve_documents(store, task, files, evidence)

        with patch("oneploom.commands.document_drafts.approve_documents", side_effect=omit_version):
            error = self.query("--apply", "--input", "-", body=self.approval(plan))
        self.assertEqual(error["reason"], "review_changed")
        self.assertEqual(self.edits(), [])
        self.assertEqual(self.document.read_bytes(), original)
        self.query("--apply", "--input", "-", body=self.approval(plan), code=0)

    def test_before_writing_reuses_the_approved_edit_after_checking_the_original_inputs(self):
        original = self.document.read_bytes()
        plan = self.prepare()
        self.interrupt("_prepare_copy", plan)
        before = self.edits()
        self.assertEqual(self.document.read_bytes(), original)
        ready = self.query(code=0)
        self.assertTrue(ready["continue_batch"])
        self.assertEqual(ready["plan_ref"], plan["plan_ref"])
        code = self.code.read_bytes()
        self.code.write_bytes(b"limit = 200\n")
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(ready))["reason"],
                         "resume_source_changed")
        self.assertEqual(self.document.read_bytes(), original)
        self.assertEqual(self.edits(), before)
        self.code.write_bytes(code)
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(ready), code=0)["status"], "applied")
        self.assertEqual([r[0] for r in self.edits()], [before[0][0]])
        self.assertEqual(self.document.read_text(encoding="utf8").count("지연 시간"), 1)

    def test_after_writing_only_confirms_the_result_and_never_rewrites_the_document(self):
        plan = self.prepare()
        self.interrupt("_result", plan)
        current = self.document.read_bytes()
        self.assertEqual(current.count("지연 시간".encode()), 1)
        pending = self.edits()
        self.assertIsNone(pending[0][1])
        draft = self.args
        self.args = draft[:3] + ["--resume"]
        self.assertTrue(self.query(code=0)["records"][0]["write_pending"])
        self.assertIn("--draft " + self.number, self.query(self.number)["message"])
        self.args = draft
        ready = self.query(code=0)
        self.assertTrue(ready["continue_batch"])
        self.assertEqual(ready["plan_ref"], plan["plan_ref"])
        self.query("--apply", "--input", "-", body=self.approval(plan), code=2)
        self.assertEqual(self.edits(), pending)
        with patch.object(editing, "_write_body", side_effect=AssertionError("unexpected second write")):
            done = self.query("--apply", "--input", "-", body=self.approval(ready), code=0)
        self.assertEqual((done["status"], done["cleanup"]), ("applied", "complete"))
        self.assertNotIn("completion", done)
        self.assertEqual(self.document.read_bytes(), current)
        self.assertEqual([r[0] for r in self.edits()], [pending[0][0]])
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.args = draft[:3] + ["--resume"]
        self.assertEqual(self.query(code=0)["records"], [])

    def test_incomplete_or_new_user_content_is_never_replaced_by_retry(self):
        plan = self.prepare()
        self.interrupt("_result", plan)
        ready = self.query(code=0)
        pending = self.edits()
        for changed in (b"# Api\n\xf0", self.document.read_bytes() + b"team note\n"):
            self.document.write_bytes(changed)
            failed = self.query("--apply", "--input", "-", body=self.approval(ready))
            self.assertEqual(failed["reason"], "edit_recovery_required")
            self.assertIn(".oneploom/state/edit-", failed["message"])
            self.assertNotIn("team note", failed["message"])
            self.assertEqual(self.document.read_bytes(), changed)
            self.assertEqual(self.edits(), pending)

    def test_edit_during_approval_cannot_be_replaced_and_map_cannot_be_retargeted(self):
        self.prepare()
        original = self.mapping.read_bytes()
        self.mapping.write_bytes(original.replace(b'Api"', b'Other"'))
        self.query()
        self.mapping.write_bytes(original)
        updated = self.document.read_bytes() + b"team note after preview\n"

        def user_edit(*args, **kwargs):
            self.document.write_bytes(updated)
            return confirm(*args, **kwargs)

        with patch("oneploom.commands.drafts.confirm", side_effect=user_edit):
            self.query("--apply", terminal=Terminal("y\n"))
        self.assertEqual(self.edits(), [])
        self.assertEqual(self.document.read_bytes(), updated)

    def test_restore_failure_keeps_original_and_resumes_only_approved_change(self):
        original = self.document.read_bytes()
        plan = self.prepare()
        write = editing._write_body

        def fail_document(stream, path, content):
            if path == self.document and content != original:
                raise OSError("save failed")
            return write(stream, path, content)

        with patch.object(editing, "_write_body", side_effect=fail_document):
            response = self.query("--apply", "--input", "-", body=self.approval(plan))
            self.assertEqual(response["reason"], "document_write_pending")
        self.assertEqual(self.document.read_bytes(), original)
        draft = self.args
        self.args = draft[:3] + ["--resume"]
        row, = self.query(code=0)["records"]
        self.assertTrue(row["write_pending"])
        self.assertEqual(row["remaining"], [])
        self.args = draft
        self.assertTrue(self.query(code=0)["continue_batch"])
        self.query("--apply", terminal=Terminal(), code=0)
        self.assertEqual(len(self.edits()), 1)
        self.assertTrue(self.document.read_bytes().endswith(b"# Extra\nEXCLUDED_SECOND\n"))
