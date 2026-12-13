"""같은 명령으로 검토한 문서와 연결을 승인하고 중단된 파일부터 이어간다."""

import json
import os
import unittest
from unittest.mock import patch

from oneploom.installation import editing
from oneploom.wiki import details
from oneploom.wiki.mapping import locate_documents
from oneploom.wiki.requirements import SCHEMA
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows WIKI 문서 저장")
class DocumentDraftTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")
        self.send.side_effect = self.respond
        self.contract = self.wiki / "contracts/payment.md"
        self.design = self.wiki / "features/payment.md"
        self.changes = ["계산기는 주문에서 단가를 읽는다.", "단가는 정수다."]
        self.extra = []

    def respond(self, *args):
        schema, prompt = args[-2:]
        if schema == SCHEMA:
            return self.candidate, {}
        if schema == details.ROUTING:
            routes = []
            for goal in json.loads(prompt[prompt.index(b'{"targets":'):])["targets"]:
                wanted = goal["role"] in ("architecture", "contract")
                routes.append({"target": goal["target"], "status": "needed" if wanted else "insufficient",
                               "sources": [1], "related": [1], "reason": "구현을 대조합니다.",
                               "owner": next(iter(goal["existing"]), 0), "standalone": goal["role"] == "contract"})
            return {"routes": routes}, {}
        self.assertEqual(schema, details.DOCUMENT)
        kind = int(b'"role":"contract"' in prompt.split(b'"requirements"')[0])
        item = {**self.candidate["items"][0], "statement": self.changes[kind], "related": [1]}
        return {"items": [item, *self.extra]}, {}

    def prepare(self, *, confirm=True):
        result = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.number = str(result["record"]["id"])
        self.args = self.args[:3]
        if confirm:
            self.query("--review", self.number, "--edit", terminal=Terminal("확인 1\n저장\n"), code=0)
        self.args += ["--draft", self.number]
        self.send.side_effect = AssertionError("no AI during draft or application")
        return self.query(code=0)

    def apply(self, plan, *, code=0, resume=False):
        decision = {"plan_ref": plan["plan_ref"], "decision": "continue" if resume else "approved"}
        if not resume:
            decision["evidence"] = {"channel": "agent", "response": "y"}
        return self.query("--apply", "--input", "-", body=json.dumps(decision), code=code)

    def test_single_approval_registers_and_reopens_all_selected_documents(self):
        before = self.mapping.read_bytes(), self.document.read_bytes(), self.code.read_bytes()
        plan = self.prepare()
        self.assertEqual([d["path"] for d in plan["documents"]], ["features/payment.md", "contracts/payment.md"])
        self.assertEqual(len(plan["registration"]["entries"]), 2)
        shown = self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertIn("contracts/payment.md", shown)
        self.assertEqual(before, (self.mapping.read_bytes(), self.document.read_bytes(), self.code.read_bytes()))
        self.assertFalse(self.design.exists())
        self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertIn("100으로", self.document.read_text(encoding="utf8"))
        self.assertTrue(self.document.read_bytes().endswith(b"# Return\nEXCLUDED_REFUND\n"))
        for path, value in zip((self.design, self.contract), self.changes):
            text = path.read_text(encoding="utf8")
            self.assertEqual(text.count(value), 1)
            self.assertIn("code/payment/order.py:1", text)
        found = locate_documents(self.root, self.wiki, roles=["contract"], scopes=["payment"])
        self.assertEqual(found["issues"], [])
        self.assertEqual(found["entries"][0]["path"], str(self.contract))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(before[2], self.code.read_bytes())
        self.assertEqual(self.send.call_count, 4)

    def test_without_user_confirmation_only_observations_not_policies_can_be_approved(self):
        before = self.document.read_bytes()
        self.extra.append({**self.candidate["items"][0], "statement": "할인 여부가 불명확하다.",
                           "basis": "unknown", "related": []})
        plan = self.prepare(confirm=False)
        self.assertEqual(plan["remaining"], [1])
        self.assertTrue(plan["documents"][0]["held"])
        self.apply(plan)
        self.assertEqual(self.document.read_bytes(), before)
        self.assertNotIn("할인", self.design.read_text(encoding="utf8"))
        self.assertIn("구현 관찰", self.contract.read_text(encoding="utf8"))

    def test_existing_sections_preserve_other_owners_and_do_not_create_replacements(self):
        self.contract = self.wiki / "contract.md"
        self.contract.write_bytes(b"# Sale\r\nValue\r\n# Return\r\nEXCLUDED_RETURN\r\n")
        data = json.loads(self.mapping.read_bytes())
        data["entries"].extend(dict(root="wiki", scope=scope, path="contract.md", role="contract", section=title)
                               for scope, title in (("payment", "Sale"), ("refund", "Return")))
        self.write_json(self.mapping, data)
        plan = self.prepare()
        self.assertEqual(len(plan["registration"]["entries"]), 1)
        self.apply(plan)
        original = self.contract.read_bytes()
        self.assertEqual(original.count(self.changes[1].encode()), 1)
        self.assertTrue(original.endswith(b"# Return\r\nEXCLUDED_RETURN\r\n"))
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_first_requirements_and_details_share_the_new_map(self):
        self.document.unlink()
        self.mapping.unlink()
        self.args = [value for value in self.args if value not in ("--feature", "payment")]
        plan = self.prepare()
        self.assertEqual(len(plan["registration"]["entries"]), 3)
        self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(len(json.loads(self.mapping.read_bytes())["entries"]), 3)

    def test_analysis_advancing_during_prompt_invalidates_entire_approval(self):
        self.prepare()
        original = self.mapping.read_bytes(), self.document.read_bytes()

        def change_during_prompt(*args, **kwargs):
            with self.tx(write=True) as db:
                db.execute("INSERT INTO document_analyses(analysis_id,unit,input_ref) VALUES(?,3,?)",
                           (self.number, "a" * 64))
            return "y", True

        with patch("oneploom.commands.drafts.confirm", side_effect=change_during_prompt):
            output = self.query("--apply", terminal=Terminal("y\n"), code=3)
        self.assertIn("검토한 후보나 의견이 바뀌었습니다", output)
        self.assertFalse(self.design.exists())
        self.assertEqual(original, (self.mapping.read_bytes(), self.document.read_bytes()))

    def interrupt(self, stop_at):
        plan = self.prepare()
        save = editing.apply_file_edit

        def stop(journal, content):
            if journal.change_id == stop_at:
                raise KeyboardInterrupt
            return save(journal, content)

        with patch("oneploom.commands.document_drafts.apply_file_edit", side_effect=stop):
            self.assertEqual(self.apply(plan, code=4)["reason"], "user_cancelled")
        return plan

    def test_continue_between_documents_skips_written_files(self):
        first = self.interrupt("document-2")
        original = self.design.stat().st_mtime_ns
        self.assertFalse(self.contract.exists())
        plan = self.query(code=0)
        self.assertTrue(plan["continue_batch"])
        self.assertEqual(plan["plan_ref"], first["plan_ref"])
        self.assertEqual(self.apply(plan, resume=True)["status"], "applied")
        self.assertEqual(self.design.stat().st_mtime_ns, original)
        self.assertEqual(self.document.read_text(encoding="utf8").count("100으로"), 1)
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_written_map_without_result_is_recorded_without_duplicate_writes(self):
        plan = self.prepare()
        finish = editing._result

        def stop(journal, *args):
            if journal.change_id == "requirements-map":
                raise KeyboardInterrupt
            return finish(journal, *args)

        with patch.object(editing, "_result", side_effect=stop):
            self.apply(plan, code=4)
        with patch.object(editing, "_write_body", side_effect=AssertionError("duplicate write")):
            self.assertEqual(self.apply(plan, resume=True)["status"], "applied")
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_user_file_at_new_target_and_old_approval_are_preserved(self):
        proposal = self.prepare()
        self.design.parent.mkdir()
        self.design.write_bytes(b"# Team\n")
        self.assertEqual(self.apply(proposal, code=3)["reason"], "draft_changed")
        plan = self.query(code=0)
        self.assertTrue(plan["blocked"])
        self.assertEqual(len(plan["registration"]["entries"]), 1)
        self.apply(plan)
        self.assertTrue(self.contract.exists())
        self.assertEqual(self.design.read_bytes(), b"# Team\n")

    def test_user_changes_between_documents_prevent_publication_of_the_map(self):
        before = self.mapping.read_bytes()
        self.interrupt("requirements-map")
        self.design.write_bytes(b"user edit")
        self.assertEqual(self.query()["reason"], "resume_source_changed")
        self.assertEqual(self.design.read_bytes(), b"user edit")
        self.assertEqual(self.mapping.read_bytes(), before)
