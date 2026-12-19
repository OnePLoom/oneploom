"""첫 요구사항 저장과 위치표 연결은 한 번 승인하고 파일별로 확인한다."""

import json
import os
import unittest
from unittest.mock import patch

from oneploom.installation import editing
from oneploom.wiki.mapping import locate_documents
from oneploom.wiki.registration import binding
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows 문서 복원 및 파일 변경 기록")
class RegistrationCommandTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.mapping.unlink()
        self.document.unlink()
        self.document = self.wiki / "REQUIREMENTS.md"
        self.args = [v for v in self.args if v not in ("--feature", "primary")]

    def prepare(self, *, answer=True):
        pages = [self.page("# 요구사항\n\n- 시간을 100으로 설정합니다.\n", scope="common", source=0)]
        self.final = self.result(pages if answer else [])
        self.number = str(self.submit()["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--draft", self.number]

    def apply(self, plan, *, code=0):
        decision = {"plan_ref": plan["plan_ref"], "decision": "approved",
                    "evidence": {"channel": "agent", "response": "y"}}
        return self.query("--apply", "--input", "-", body=json.dumps(decision), code=code)

    def test_empty_wiki_preview_cancel_apply_lookup_and_repeat(self):
        original = self.code.read_bytes()
        self.prepare()
        plan = self.query(code=0)
        self.assertEqual(plan["documents"][0]["path"], "REQUIREMENTS.md")
        self.assertEqual(plan["registration"], {"path": "map.json", "action": "create", "entries": [binding()]})
        screen = self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertIn("map.json", screen)
        self.assertIn("# 요구사항", screen)
        self.assertEqual(list(self.wiki.iterdir()), [])
        self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertIn("시간을 100", self.document.read_text(encoding="utf8"))
        found = locate_documents(self.root, self.wiki, roles=["requirements"])
        self.assertEqual(found["issues"], [])
        self.assertEqual(found["entries"][0]["path"], str(self.document))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(self.code.read_bytes(), original)

    def test_no_accepted_claim_creates_neither_file(self):
        self.prepare(answer=False)
        plan = self.query(code=0)
        self.assertEqual(plan["status"], "unchanged")
        self.assertNotIn("registration", plan)
        self.assertNotIn("plan_ref", plan)
        self.assertFalse(list(self.wiki.iterdir()))

    def interrupt_before_map(self):
        self.prepare()
        plan = self.query(code=0)
        save = editing.apply_file_edit

        def stop(journal, content):
            if journal.change_id == "requirements-map":
                raise KeyboardInterrupt
            return save(journal, content)

        with patch("oneploom.commands.document_drafts.apply_file_edit", side_effect=stop):
            self.assertEqual(self.apply(plan, code=4)["reason"], "user_cancelled")
        self.assertTrue(self.document.exists())
        return plan

    def test_interruption_between_files_reuses_approval_and_does_not_rewrite_document(self):
        first = self.interrupt_before_map()
        self.assertFalse(self.mapping.exists())
        draft = self.args
        self.args = draft[:3] + ["--resume"]
        record, = self.query(code=0)["records"]
        self.assertTrue(record["write_pending"])
        self.args = draft
        plan = self.query(code=0)
        self.assertTrue(plan["continue_batch"])
        self.assertNotIn("followup", plan)
        self.assertEqual(first["plan_ref"], plan["plan_ref"])
        request = json.dumps({"plan_ref": plan["plan_ref"], "decision": "continue"})
        with patch.object(editing, "_write_body", wraps=editing._write_body) as write:
            saved = self.query("--apply", "--input", "-", body=request, code=0)
            self.assertEqual(saved["status"], "applied")
            self.assertEqual([call.args[1] for call in write.call_args_list], [self.mapping])
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(DISTINCT attempt_id), count(result_json) FROM file_edits").fetchone(),
                             (1, 2))
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_user_edits_after_interruption_keep_the_index_pending(self):
        self.interrupt_before_map()
        self.document.write_text("team change", encoding="utf8")
        self.assertEqual(self.query()["reason"], "resume_source_changed")
        self.assertFalse(self.mapping.exists())
        self.assertEqual(self.document.read_bytes(), b"team change")

    def index_for_existing_document(self):
        guide = self.wiki / "design.md"
        guide.write_bytes(b"# Current architecture\n")
        body = ('{\r\n  "entries": [\r\n    {"role":"architecture","scope":"common",'
                '"root":"wiki","path":"design.md"}\r\n  ]\r\n}\r\n').encode("utf-8-sig")
        self.mapping.write_bytes(body)
        return body

    def test_existing_map_is_preserved_and_only_its_missing_entry_is_approved(self):
        original = self.index_for_existing_document()
        self.prepare()
        plan = self.query(code=0)
        self.assertEqual(plan["registration"]["action"], "modify")
        self.mapping.write_bytes(original + b" ")
        self.assertEqual(self.apply(plan, code=3)["reason"], "draft_changed")
        self.assertFalse(self.document.exists())
        self.assertEqual(self.mapping.read_bytes(), original + b" ")
        self.query("--apply", terminal=Terminal("y\n"), code=0)
        saved = self.mapping.read_bytes()
        self.assertEqual(saved.replace(b",\r\n    " + json.dumps(binding()).encode(), b""), original + b" ")
        self.assertEqual(json.loads(saved)["entries"][-1], binding())
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(self.mapping.read_bytes(), saved)

    def test_restored_map_keeps_the_same_pair_pending_and_retries_only_the_index(self):
        original = self.index_for_existing_document()
        self.prepare()
        plan = self.query(code=0)
        write = editing._write_body

        def fail_index(stream, path, content):
            if path == self.mapping and content != original:
                raise OSError("simulated save failure")
            return write(stream, path, content)

        with patch.object(editing, "_write_body", side_effect=fail_index):
            self.assertEqual(self.apply(plan, code=3)["reason"], "registration_pending")
        self.assertEqual(self.mapping.read_bytes(), original)
        with patch("oneploom.commands.drafts.confirm", side_effect=AssertionError("second approval")):
            self.query("--apply", terminal=Terminal(), code=0)
        self.assertEqual(json.loads(self.mapping.read_bytes())["entries"][-1], binding())
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_map_result_recovery_after_writing_does_not_rewrite_either_file(self):
        self.prepare()
        plan = self.query(code=0)
        finish = editing._result

        def stop(journal, *args):
            if journal.change_id == "requirements-map":
                raise KeyboardInterrupt
            return finish(journal, *args)

        with patch.object(editing, "_result", side_effect=stop):
            self.apply(plan, code=4)
        with patch.object(editing, "_write_body", side_effect=AssertionError("duplicate write")):
            self.query("--apply", terminal=Terminal(), code=0)
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def blocked_registration(self):
        current = self.open_review()
        draft = self.result([self.page("# 요구사항\n\n기존 설정을 사용합니다.\n", scope="common", source=0)])
        rejected = self.correct(current, draft, code=3)
        original = self.local("--review", "1", code=0)
        self.assertEqual(original["review_ref"], current["review_ref"])
        self.assertNotIn("manuscript", original)
        return rejected["reason"]

    def test_an_unregistered_markdown_is_not_evidence_of_an_empty_wiki(self):
        guide = self.wiki / "policy.md"
        guide.write_bytes(b"# Team rules\n")
        self.assertEqual(self.blocked_registration(), "registration_unclear")
        self.assertEqual(list(self.wiki.iterdir()), [guide])

    def test_ignored_future_path_prevents_both_writes(self):
        (self.wiki / ".gitignore").write_bytes(b"map.json\n")
        self.assertEqual(self.blocked_registration(), "wiki_target_excluded")
        self.assertFalse(self.mapping.exists())
        self.assertFalse(self.document.exists())

    def test_an_explicit_exclusion_covers_a_missing_path_in_the_internal_wiki(self):
        self.wiki = self.root / "docs"
        self.wiki.mkdir()
        self.connect_wiki(self.wiki)
        self.args[4:4] = ["--exclude", str(self.wiki / "REQUIREMENTS.md")]
        self.assertEqual(self.blocked_registration(), "wiki_target_excluded")
        self.assertEqual(list(self.wiki.iterdir()), [])

    def test_code_requirement_outside_selected_scope_prevents_a_second_copy(self):
        (self.root / "REQUIREMENTS.md").write_bytes(b"# Code requirements\n")
        self.assertEqual(self.blocked_registration(), "registration_unclear")
        self.assertEqual(list(self.wiki.iterdir()), [])

    def test_edited_index_during_interruption_prevents_old_registration(self):
        original = self.index_for_existing_document()
        self.interrupt_before_map()
        self.mapping.write_bytes(original + b" ")
        self.assertEqual(self.query()["reason"], "resume_source_changed")
        self.assertEqual(self.mapping.read_bytes(), original + b" ")
        self.assertEqual(self.document.read_bytes().count(b"100"), 1)

    def test_record_before_document_result_can_be_completed_without_duplicate_write(self):
        self.prepare()
        plan = self.query(code=0)
        with patch.object(editing, "_result", side_effect=KeyboardInterrupt):
            self.apply(plan, code=4)
        self.assertTrue(self.document.is_file())
        self.assertFalse(self.mapping.exists())
        with patch.object(editing, "_write_body", wraps=editing._write_body) as write:
            self.query("--apply", terminal=Terminal(), code=0)
            self.assertEqual([call.args[1] for call in write.call_args_list], [self.mapping])
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_interruption_during_backup_creation_reuses_the_same_original_and_journal(self):
        original = self.index_for_existing_document()
        self.prepare()
        plan = self.query(code=0)
        write = editing._write_body

        def stop(stream, path, content):
            if path.name == "before":
                raise KeyboardInterrupt
            return write(stream, path, content)

        with patch.object(editing, "_write_body", side_effect=stop):
            self.apply(plan, code=4)
        self.assertEqual(self.mapping.read_bytes(), original)
        self.query("--apply", terminal=Terminal(), code=0)
        self.assertEqual(json.loads(self.mapping.read_bytes())["entries"][-1], binding())
        self.assertEqual(self.query(code=0)["status"], "unchanged")
