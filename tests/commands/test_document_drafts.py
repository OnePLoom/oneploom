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

    def test_first_feature_without_entry_point_is_repaired_before_registration(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        group = self.page("# 상위\n\n## 요구사항\n\n기본 조건\n", source=0, scope="group")
        self.final = self.result([group])
        result = self.analyze()
        self.assertEqual(result["completion"]["missing_requirements"], ["common"])
        self.args = self.args[:3]
        self.assertEqual(self.query("--draft", "1")["reason"], "missing_entry_point")
        self.assertEqual(list(self.wiki.iterdir()), [])
        common = self.page("# 안내\n\n[상위](features/group/README.md)\n", source=0, scope="common")
        self.correct(result, self.result([common, group]))
        applied = self.approve_plan(self.query("--draft", "1", code=0))
        self.assertEqual(applied["completion"]["status"], "complete")
        self.assertTrue((self.wiki / "REQUIREMENTS.md").is_file())
        self.assertEqual(self.send.call_count, 3)

    def test_missing_feature_heading_can_be_fixed_in_the_same_review(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        common = self.page("# 안내\n\n[항목](features/group/README.md)\n", scope="common", source=0)
        group = self.page("# 항목\n\n조건\n", scope="group", source=0)
        self.final = self.result([common, group])
        record = self.analyze()
        self.args = self.args[:3]
        refused = self.query("--draft", "1")
        self.assertEqual(refused["reason"], "manuscript_target")
        for text in ("group", "## 요구사항", "--review 1"):
            self.assertIn(text, refused["message"])
        self.assertEqual(list(self.wiki.iterdir()), [])
        revision = dict(group, markdown="# 항목\n\n## 요구사항\n\n조건\n")
        self.correct(record, self.result([common, revision]))
        self.approve_plan(self.query("--draft", "1", code=0))
        self.assertEqual((self.wiki / "features/group/README.md").read_text(encoding="utf-8"), revision["markdown"])
        self.assertEqual(self.send.call_count, 3)

    def test_broken_body_links_stay_pending_until_corrected_in_the_same_review(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        entry = self.page("# 조건\n\n- [흐름][이동]\n- [상세](features/group/README.md#old)\n\n[이동]:\n  features/old.md\n",
                          scope="common", source=0)
        feature = self.page("# 흐름\n\n## 요구사항\n\n기본값을 사용한다.\n", scope="group", source=0)
        self.final = self.result([entry, feature], questions=["어떤 기준을 사용할까요?"])
        original = self.args
        draft = self.prepare()
        applied = self.apply(draft)
        self.args = self.args[:3]
        answer = dict(feature, markdown="# 흐름\n\n## 요구사항\n\n프로젝트의 기준을 사용한다.\n")
        revision = self.correct(self.record, self.result([entry, answer]), mode="--resume")
        next_plan = self.query("--draft", "1", code=0)
        saved = self.approve_plan(next_plan)
        self.assertEqual([r["id"] for r in self.query("--resume", code=0)["records"]], [1])
        review = self.query("--review", "1", code=0)
        resume = self.query("--resume", "1", code=0)
        again = self.query("--draft", "1", code=0)
        self.args = original
        repeated = self.query(code=0)
        self.assertTrue(repeated["reused"])
        for result in self.record, draft, applied, revision, next_plan, saved, review, resume, again, repeated:
            self.assertEqual(result["completion"]["status"], "needs_review")
            self.assertEqual(result["completion"]["unverified_links"], [
                {"path": "REQUIREMENTS.md", "line": 3, "reason": "path"},
                {"path": "REQUIREMENTS.md", "line": 4, "reason": "heading"}])
        self.args = self.args[:3]
        shown = self.query("--review", "1", terminal=Terminal(), code=0)
        self.assertIn("REQUIREMENTS.md 3행", shown)
        self.assertIn("--review " + self.number, shown)
        changed = dict(entry, markdown="# 조건\n\n[흐름](features/group/README.md#요구사항)\n")
        self.correct(review, self.result([changed, answer]))
        corrected = self.query("--draft", self.number, code=0)
        self.assertEqual([d["path"] for d in corrected["documents"]], ["REQUIREMENTS.md"])
        self.assertEqual(self.approve_plan(corrected)["completion"]["status"], "complete")
        self.assertEqual(self.query("--draft", self.number, code=0)["completion"]["status"], "complete")
        self.assertEqual(self.query("--resume", code=0)["records"], [])
        self.assertEqual(self.send.call_count, 3)

    def test_withdrawing_an_edit_keeps_the_published_file_and_its_pending_links(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        original = self.args
        entry = self.page("# 안내\n\n[항목](features/group/README.md)\n", source=0, scope="common")
        group = self.page("# 항목\n\n[소개](lost.md)\n\n## 요구사항\n\n[참고](lost.md)\n", source=0, scope="group")
        self.final = self.result([entry, group])
        self.apply(self.prepare())
        self.args = self.args[:3]
        changed = dict(entry, markdown=entry["markdown"] + "\n세부 조건은 항목에서 관리한다.\n")
        self.correct(self.record, self.result([changed]), withdraw=(2,))
        applied = self.approve_plan(self.query("--draft", self.number, code=0))
        review = self.query("--review", self.number, code=0)
        self.args = original
        repeated = self.query(code=0)
        self.assertTrue(repeated["reused"])
        self.args = original[:3]
        for result in applied, review, repeated:
            self.assertEqual(result["completion"]["status"], "needs_review")
            self.assertEqual(result["completion"]["unverified_links"],
                             [{"path": "features/group/README.md", "line": line, "reason": "path"}
                              for line in (3, 7)])
        self.assertEqual([s["markdown"] for s in review["unchanged_wiki"]], [group["markdown"]])
        self.assertEqual((self.wiki / "features/group/README.md").read_bytes(), group["markdown"].encode())
        self.assertEqual([r["id"] for r in self.query("--resume", code=0)["records"]], [1])
        fixed = dict(group, markdown=group["markdown"].replace("lost.md", "../../REQUIREMENTS.md"))
        # 이번에는 이미 저장한 공통 문서를 그대로 둔다. 실제로 남아 있으므로 누락으로 보지 않는다.
        self.correct(review, self.result([fixed]), withdraw=(1,))
        self.assertEqual(self.approve_plan(self.query("--draft", self.number, code=0))["completion"]["status"], "complete")
        self.assertEqual((self.wiki / "REQUIREMENTS.md").read_bytes(), changed["markdown"].encode())
        self.assertEqual(self.query("--resume", code=0)["records"], [])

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
        # 파일이 모두 남아 있어도 팀이 역할 하나를 해제했다면 이전 연결을 재사용하지 않는다.
        mapping = json.loads(self.mapping.read_bytes())
        mapping["entries"] = [e for e in mapping["entries"] if e["role"] != "contract"]
        self.write_json(self.mapping, mapping)
        self.assertEqual(self.query("--draft", self.number)["reason"], "resume_source_changed")
        self.assertEqual(json.loads(self.mapping.read_bytes()), mapping)

    def test_document_limit_counts_only_changes_and_reuses_the_approved_result(self):
        design, contract, rule = self.final["pages"]
        rule["evidence"].append({"source": 2, "line": 1})
        self.final = self.result([rule, contract], remaining=["구조"])
        original = self.args
        self.args = original + ["--max-documents", "1"]
        first = self.prepare()
        self.args = original[:3]
        completed = self.result([rule, contract, design])
        self.assertEqual(self.correct(self.record, completed, code=3)["reason"], "document_limit")
        self.assertEqual(self.approve_plan(first)["completion"]["status"], "incomplete")
        saved = self.contract.stat().st_mtime_ns
        self.args = original
        remaining = self.query(code=0)
        self.assertTrue(remaining["reused"])
        self.assertEqual(remaining["manuscript"]["remaining"], ["구조"])
        self.args = original[:3]
        updated = self.correct(remaining, completed, mode="--resume")
        second = self.query("--draft", "1", code=0)
        self.assertEqual([d["path"] for d in second["documents"]], ["design/primary.md"])
        self.assertNotIn("followup_notice", second)
        self.assertEqual(self.approve_plan(second)["completion"]["status"], "complete")
        self.assertEqual(self.contract.stat().st_mtime_ns, saved)
        self.args = original
        self.assertEqual(self.query(code=0)["manuscript"], completed)
        self.args = original[:3]
        expanded = self.result(completed["pages"] + [
            self.page("# 안내\n\n작업 순서를 확인한다.\n", role="development", source=0),
            self.page("# 확인\n\n경계를 검사한다.\n", role="evidence", source=0)])
        self.correct(updated, expanded)
        followup = self.query("--draft", "1", code=0)
        self.assertIn("2개", followup["followup_notice"])
        self.assertEqual(self.approve_plan(second, code=3)["reason"], "draft_changed")
        self.assertEqual(self.approve_plan(followup)["completion"]["status"], "complete")
        self.args = original
        self.design.write_bytes(b"# Local edit\n")
        self.assertEqual(self.query()["required"], "analysis_consent")
        self.assertEqual(self.design.read_bytes(), b"# Local edit\n")
        self.assertEqual(self.send.call_count, 3)

    def test_orphan_child_cannot_be_registered_or_overwrite_an_existing_file(self):
        self.mapping.unlink()
        self.document.unlink()
        self.args = [v for v in self.args if v not in ("--feature", "primary")]
        self.final = self.result([self.page("# 문서\n## 요구사항\n설명\n", source=0, scope="child", parent="missing")])
        self.analyze()
        self.args = self.args[:3]
        self.assertEqual(self.query("--draft", "1")["reason"], "registration_unclear")
        self.assertEqual(list(self.wiki.iterdir()), [])

    def test_moving_text_between_selected_sections_never_exposes_the_middle_section(self):
        entries = json.loads(self.mapping.read_bytes())["entries"]
        entries.append(dict(root="wiki", scope="primary", role="contract", path="rules.md", section="Other"))
        self.write_json(self.mapping, {"entries": entries})
        middle = b"# Extra\r\nEXCLUDED_SECOND\r\n"
        moved = "- A\n- B\n- C\n- D\n- E\n"
        first, last = "# Api\n", "# Other\n"
        before = first.encode() + middle + (last + moved).encode()
        self.document.write_bytes(before)
        self.final = self.result([], questions=["어디에 둘까요?"])
        initial = self.analyze()
        self.args = self.args[:3]
        updated = self.result([self.page(first + moved), self.page(last, source=3, role="contract")])
        receipt = self.correct(initial, updated, mode="--resume")
        plan = self.query("--draft", "1", code=0)
        self.assertEqual(self.document.read_bytes(), before)
        for answer in (initial, receipt, plan, self.query("--draft", "1", terminal=Terminal(), code=0)):
            self.assertNotIn("EXCLUDED_SECOND", str(answer))
        self.assertEqual(receipt["removed_lines"], {"rules.md": moved.splitlines()})
        diff = plan["documents"][0]["diff"]
        self.assertIn("@@ -1,0 +2,5 @@", diff)
        self.assertIn("@@ -5,5 +9,0 @@", diff)
        self.assertNotIn("EXCLUDED_SECOND", str(self.approve_plan(plan)))
        self.assertEqual(self.document.read_bytes(), (first + moved).encode() + middle + last.encode())
        self.assertEqual(self.query("--draft", "1", code=0)["documents"], [])
        self.assertEqual(self.send.call_count, 3)

    def test_second_answer_shows_an_unsaved_condition_dropped_from_a_reordered_page(self):
        design, contract, rule = self.final["pages"]
        self.final["questions"] = ["중단 후에는?", "완료 후에는?"]
        initial = self.analyze()
        self.args = self.args[:3]
        first = "중단하면 같은 작업에서 이어간다.\n"
        last = "완료한 작업은 열람만 허용한다.\n"
        pending = dict(contract, markdown=contract["markdown"] + first)
        self.correct(initial, self.result([design, pending, rule], questions=["완료 후에는?"]), mode="--resume")
        before = self.query("--draft", "1", code=0)
        reopened = self.query("--resume", "1", code=0)
        answer = dict(contract, markdown=contract["markdown"] + last)
        edited = self.correct(reopened, self.result([answer, rule, design]), mode="--resume")
        self.assertEqual(edited["removed_lines"], {"rules.md": ["100"]})
        self.assertEqual(edited["previous_removed_lines"], {"1": [first.strip()]})
        self.assertNotIn("EXCLUDED_SECOND", str(edited))
        self.assertFalse(self.contract.exists())
        self.assertEqual(self.approve_plan(before, code=3)["reason"], "draft_changed")
        complete = dict(pending, markdown=pending["markdown"] + last)
        fixed = self.correct(edited, self.result([complete, design, rule]))
        self.assertEqual(fixed["previous_removed_lines"], {})
        self.approve_plan(self.query("--draft", "1", code=0))
        self.assertEqual(self.contract.read_bytes(), complete["markdown"].encode())
        self.assertEqual(self.query("--review", "1", code=0)["manuscript"]["pages"][0], complete)
        self.assertEqual(self.send.call_count, 3)

    def test_unanswered_question_keeps_its_next_action_after_terminal_preview_and_save(self):
        self.final["questions"] = ["중단 후에는?"]
        self.final["remaining"] = ["연결 확인"]
        self.prepare()
        for flags, terminal in (((), Terminal()), (("--apply",), Terminal("y\n")), ((), Terminal())):
            output = self.query(*flags, code=0, terminal=terminal)
            self.assertIn("$oneploom-reconstruct --resume 1", output)
            self.assertIn("$oneploom-reconstruct --review 1", output)
        self.assertEqual(self.send.call_count, 3)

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

    def test_unchanged_section_keeps_its_original_line_endings_in_a_shared_document(self):
        entries = json.loads(self.mapping.read_bytes())["entries"]
        entries.append(dict(root="wiki", scope="primary", role="contract", path="rules.md", section="Other"))
        self.write_json(self.mapping, {"entries": entries})
        first = b"\xef\xbb\xbf# Api\r\n100\r\n# Extra\r\nEXCLUDED_SECOND\r\n"
        original = first + b"# Other\r\nshape"
        self.document.write_bytes(original)
        same = self.page("# Api\n100\n")
        last = self.page("# Other\nshape\n", source=3, role="contract")
        self.final = self.result([same, last])
        initial = self.analyze()
        self.args = self.args[:3]
        self.assertEqual(self.query("--draft", "1", code=0)["documents"], [])
        self.assertEqual(self.document.read_bytes(), original)
        changed = dict(last, markdown="# Other\r\nnew shape")
        self.correct(initial, self.result([same, changed]))
        plan = self.query("--draft", "1", code=0)
        self.assertEqual(plan["documents"][0]["diff"][-2:], ["-shape", "+new shape"])
        self.approve_plan(plan)
        self.assertEqual(self.document.read_bytes(), first + b"# Other\r\nnew shape")

    def test_exact_selection_rejects_malformed_section_before_replacing_revision(self):
        first = self.analyze()
        self.args = self.args[:3]
        for invalid in ("# Changed\n본문\n", "# Api\n잘못된 절\n# Extra\n", "# Api\n마지막 개행 없음"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.correct(first, self.result([self.page(invalid)]), code=3, withdraw=(1, 2))["reason"],
                                 "manuscript_target")
                self.assertEqual(self.query("--review", "1", code=0)["review_ref"], first["review_ref"])

    def test_next_request_can_only_read_the_section_that_was_approved(self):
        original = b"\xef\xbb\xbf# Team\r\n\r\n## Api\r\nOld.\r\n"
        private = b"## Internal\r\nEXCLUDED_PRIVATE\r\n"
        self.document.write_bytes(original + private)
        entries = json.loads(self.mapping.read_bytes())["entries"]
        self.write_json(self.mapping, {"entries": entries[:1]})
        self.final = self.result([self.page("# Api\nChanged.\n")])
        request = self.args
        first = self.analyze()
        self.args = request[:3]
        rejected = self.query("--draft", "1")
        self.assertEqual(rejected["reason"], "manuscript_target")
        self.assertIn("--review 1", rejected["message"])
        for body in ("## Api\n```text\nChanged.\n", "## Api\n<!--\n", "## Api\n## Other\nChanged.\n"):
            with self.subTest(body=body):
                result = self.correct(first, self.result([self.page(body)]), code=3)
                self.assertEqual(result["reason"], "manuscript_target")
                self.assertEqual(self.query("--review", "1", code=0)["review_ref"], first["review_ref"])
                self.assertEqual(self.document.read_bytes(), original + private)
        revised = "## Api\n\n### Details\n```text\n## Nested example\n```\n"
        self.final = self.result([self.page(revised)])
        self.correct(first, self.final)
        self.approve_plan(self.query("--draft", "1", code=0))
        self.assertEqual(self.document.read_bytes(), original.split(b"##")[0] + revised.encode() + private)
        self.assertEqual(self.send.call_count, 3)
        self.args = request
        self.code.write_bytes(b"enabled = True\n")
        self.analyze()
        self.assertGreater(self.send.call_count, 3)
        for call in self.send.call_args_list:
            self.assertNotIn(b"EXCLUDED_PRIVATE", call.args[-1])
        self.args = request[:3]
        self.assertEqual(self.query("--draft", "2", code=0)["documents"], [])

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

    def test_answer_cannot_silently_drop_other_proposals_from_the_reviewed_revision(self):
        self.final["questions"] = ["기존 기준은 무엇인가요?"]
        record = self.analyze()
        self.args = self.args[:3]
        update = self.result([self.page("# Api\n변경한 조건\n")])
        body = {"review_ref": record["review_ref"], "manuscript": update}
        before = self.document.read_bytes()
        for extra in ({}, {"withdraw_pages": [1]}, {"withdraw_pages": [1, 2, 2]}, {"withdraw_pages": [True, 2]},
                      {"withdraw_pages": [3, 2]}, {"withdraw_pages": "12"}):
            with self.subTest(extra=extra):
                rejected = self.query("--resume", "1", "--input", "-", body=json.dumps(body | extra))
                self.assertEqual(rejected["reason"], "review_pages_missing")
        previous = self.query("--resume", "1", code=0)
        self.assertEqual(previous["review_ref"], record["review_ref"])
        self.assertEqual(previous["manuscript"], self.final)
        self.assertEqual(previous["removed_lines"], {"rules.md": ["100"]})
        self.assertNotIn("EXCLUDED_SECOND", str(previous))
        update["pages"].extend(reversed(self.final["pages"][:2]))
        saved = self.correct(previous, update, mode="--resume")
        self.assertEqual(self.query("--review", "1", code=0)["manuscript"], update)
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(self.document.read_bytes(), before)
        self.assertEqual(self.send.call_count, 3)

    def test_user_file_at_new_target_and_old_approval_are_preserved(self):
        proposal = self.prepare()
        self.design.parent.mkdir()
        self.design.write_bytes(b"# Team\n")
        self.assertEqual(self.apply(proposal, code=3)["reason"], "manuscript_target")
        self.assertFalse(self.contract.exists())
        self.args = self.args[:3]
        self.correct(self.record, self.result(self.final["pages"][1:], remaining=["기존 팀 문서 확인"]), withdraw=(1,))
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
