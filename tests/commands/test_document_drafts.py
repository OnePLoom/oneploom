"""같은 명령으로 검토한 문서와 연결을 승인하고 중단된 파일부터 이어간다."""

import json
import os
import unittest
from unittest.mock import patch

from oneploom.installation import editing
from oneploom.wiki.mapping import locate_documents
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows WIKI 문서 저장")
class DocumentDraftTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")
        self.contract = self.wiki / "contracts/primary.md"
        self.design = self.wiki / "design/primary.md"
        self.final = self.result([self.page("# 구조\n\n기존 설정을 읽는다.\n", source=0, role="architecture"),
                                  self.page("# 계약\n\n입력은 정수다.\n", role="contract", source=0),
                                  self.page("# Api\n\n100으로 설정한다.\n")])

    def prepare(self):
        self.record = self.analyze()
        self.number = str(self.record["record"]["id"])
        self.args = self.args[:3] + ["--draft", self.number]
        self.send.side_effect = AssertionError("no AI during draft or application")
        return self.query(code=0)

    def apply(self, plan, *, code=0, resume=False):
        decision = {"plan_ref": plan["plan_ref"], "decision": "continue" if resume else "approved"}
        if not resume:
            decision["evidence"] = {"channel": "agent", "response": "y"}
        return self.query("--apply", "--input", "-", body=json.dumps(decision), code=code)

    def test_first_map_links_common_and_parent_child_with_multiple_roles(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        common = self.page("# 안내\n\n[상위](features/group/README.md)\n", scope="common", source=0)
        parent = self.page("# 상위\n\n## 요구사항\n\n[하위](child.md)\n", scope="group", source=0)
        child = self.page("# 하위\n\n## 요구사항\n\n기능 설명\n\n## 구현과 검증\n\n자료 형식을 검사한다.\n",
                          scope="child", parent="group", source=0)
        child["detail_roles"] = ["contract", "evidence"]
        self.final = self.result([common, parent, child], questions=["다른 흐름의 조건을 정할까요?"])
        plan = self.prepare()
        self.assertEqual(len(plan["registration"]["entries"]), 5)
        self.apply(plan)
        first = self.wiki / "features/group/README.md"
        second = first.with_name("child.md")
        self.assertEqual(second.read_bytes(), child["markdown"].encode())
        self.assertEqual(first.read_bytes(), parent["markdown"].encode())
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        found = locate_documents(self.root, self.wiki, roles=["contract", "evidence"], scopes=["child"])
        self.assertEqual(found["issues"], [])
        self.assertEqual({row["path"] for row in found["entries"]}, {str(second)})
        snapshot = first.stat().st_mtime_ns, second.stat().st_mtime_ns
        self.args = self.args[:3]
        extra = self.page("# 추가\n\n## 요구사항\n\n추가 흐름\n", scope="extra", parent="group", source=0)
        self.correct(self.record, self.result([common, parent, child, extra]), mode="--resume")
        more = self.query("--draft", self.number, code=0)
        self.assertEqual([d["path"] for d in more["documents"]], ["features/group/extra.md"])
        self.approve_plan(more)
        self.assertEqual((first.stat().st_mtime_ns, second.stat().st_mtime_ns), snapshot)
        self.assertEqual(self.query("--draft", self.number, code=0)["status"], "unchanged")

    def test_orphan_child_cannot_be_registered_or_overwrite_an_existing_file(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        self.final = self.result([self.page("# 문서\n## 요구사항\n설명\n", source=0, scope="child", parent="missing")])
        self.analyze()
        self.args = self.args[:3]
        self.assertEqual(self.query("--draft", "1")["reason"], "registration_unclear")
        self.assertEqual(list(self.wiki.iterdir()), [])

    def test_two_selected_sections_remain_addressable_after_first_save_changes_offsets(self):
        entries = json.loads(self.mapping.read_bytes())["entries"]
        entries.append(dict(root="wiki", scope="primary", role="contract", path="rules.md", section="Other"))
        self.write_json(self.mapping, {"entries": entries})
        end = b"# Extra\r\nEXCLUDED_SECOND\r\n"
        self.document.write_bytes(b"\xef\xbb\xbf# Api\n100\n" + end + b"# Other\nshape\n")
        first = self.page("# Api\n\n첫 조건\n이후 조건\n")
        last = self.page("# Other\n추가 규칙\n", source=3, role="contract")
        self.final = self.result([first, last], questions=["예외를 추가할까요?"])
        self.apply(self.prepare())
        self.args = self.args[:3]
        revised = dict(last, markdown="# Other\n아래 예외를 적용한다.\n")
        self.correct(self.record, self.result([first, revised]), mode="--resume")
        self.approve_plan(self.query("--draft", "1", code=0))
        self.assertEqual(self.document.read_bytes(), b"\xef\xbb\xbf" + first["markdown"].encode() +
                         end + revised["markdown"].encode())

    def test_exact_selection_rejects_malformed_section_before_replacing_revision(self):
        first = self.analyze()
        self.args = self.args[:3]
        for invalid in ("# Changed\n본문\n", "# Api\n잘못된 절\n# Extra\n", "# Api\n마지막 개행 없음"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.correct(first, self.result([self.page(invalid)]), code=3)["reason"],
                                 "manuscript_target")
                self.assertEqual(self.query("--review", "1", code=0)["review_ref"], first["review_ref"])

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
        first = self.interrupt("page-2")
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
        self.assertEqual(self.apply(proposal, code=3)["reason"], "manuscript_target")
        self.assertFalse(self.contract.exists())
        self.args = self.args[:3]
        self.correct(self.record, self.result(self.final["pages"][1:], remaining=["기존 팀 문서 확인"]))
        plan = self.query("--draft", "1", code=0)
        self.assertEqual(len(plan["registration"]["entries"]), 1)
        self.approve_plan(plan)
        self.assertTrue(self.contract.exists())
        self.assertEqual(self.design.read_bytes(), b"# Team\n")

    def test_user_changes_between_documents_prevent_publication_of_the_map(self):
        before = self.mapping.read_bytes()
        self.interrupt("requirements-map")
        self.design.write_bytes(b"user edit")
        self.assertEqual(self.query()["reason"], "resume_source_changed")
        self.assertEqual(self.design.read_bytes(), b"user edit")
        self.assertEqual(self.mapping.read_bytes(), before)
