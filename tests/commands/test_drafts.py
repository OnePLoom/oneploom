"""사용자가 본 문장만 실제 WIKI에 넣고 승인, 미결 질문과 사용자 편집을 보존한다."""

import json
import os
import unittest
from unittest.mock import patch

from oneploom.commands.arguments import parse_args
from oneploom.commands.prompts import confirm
from oneploom.errors import Problem
from oneploom.installation import editing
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
    def prepare(self):
        first = self.reviewed_fixture()
        self.number = str(first["record"]["id"])
        self.review_args = self.args
        self.query(self.number, "--edit", terminal=Terminal("확인 2\n정정 3 지연 시간은 2,500밀리초입니다.\n보류 4\n저장\n"),
                   code=0)
        self.args = self.args[:3] + ["--draft", self.number]
        return self.query(code=0)

    def approval(self, plan):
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
        result = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        prompt = self.send.call_args.args[-1]
        self.assertIn(b"SHARED_RULE", prompt)
        self.assertNotIn(b"EXCLUDED_NEIGHBOR", prompt)
        self.assertNotIn(b"EXCLUDED_SECOND", prompt)
        number = str(result["record"]["id"])
        self.args = self.args[:3]
        self.query("--review", number, "--edit", terminal=Terminal("확인 1\n저장\n"), code=0)
        self.args += ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual((plan["path"], plan["scope"]), ("rules.md", "primary"))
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

    def test_questions_remain_resumable_after_a_correction_and_an_independent_write(self):
        self.code.write_bytes(b"limit = 100\nlag = 2500\n")
        lag = {"source": 1, "line": 2, "quote": "2500"}
        self.candidate["items"].insert(0, {"basis": "observed", "statement": "기본 지연 시간 2,500밀리초",
                                           "evidence": [lag]})
        self.candidate["source_checks"] = [
            {"role": "unresolved", "related": [1], "reason": reason, "evidence": lag}
            for reason in ("대기 생략의 경계가 불명확합니다.", "예외 시간을 확인해야 합니다.")]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        self.use_local_review()
        root = self.args[:3]
        self.args = root + ["--resume", number]
        self.query(terminal=Terminal("정정 1 기본 지연 시간 2,500밀리초\n확인 2\n저장\n"), code=0)
        self.args = root + ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual((plan["remaining"], plan["held"]), ([1], [1]))
        self.assertEqual([x["item"] for x in plan["additions"]], [2])
        self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        limit_only = self.document.read_bytes()
        self.args = root + ["--resume"]
        self.assertEqual(self.query(code=0)["records"][0]["remaining"], [1])
        self.assertIn("--resume " + number, self.query(terminal=Terminal(""), code=0))
        self.args.append(number)
        before = self.query(code=0)
        self.assertEqual(before["review"]["unresolved_items"], [1])
        self.assertTrue(before["can_resume"])
        screen = self.query(terminal=Terminal("답변 1.1 25,000밀리초 이상 대기 생략\n보기\n저장\n"), code=0)
        self.assertIn("1.1 [답변 완료]", screen)
        self.assertIn("1.2 [답변 대기]", screen)
        self.assertIn("답변 1.2", screen)
        partial = self.query(code=0)
        self.assertEqual(partial["review"]["unresolved_items"], [1])
        self.assertEqual(partial["review"]["questions"][0]["answer"], "25,000밀리초 이상 대기 생략")
        self.assertEqual(partial["review"]["source_checks"], first["review"]["source_checks"])
        self.assertEqual(self.document.read_bytes(), limit_only)
        reply = {"action": "answer", "item": 1, "question": 2, "text": "예외는 3,000밀리초 추가"}
        stale = json.dumps({"review_ref": before["review_ref"], "changes": [reply]})
        self.assertEqual(self.query("--input", "-", body=stale)["reason"], "review_changed")
        overwrite = json.dumps({"review_ref": partial["review_ref"], "changes": [dict(reply, question=1)]})
        self.assertEqual(self.query("--input", "-", body=overwrite)["reason"], "resume_answer_mismatch")
        screen = self.query(terminal=Terminal("답변 1.2 예외는 3,000밀리초 추가\n남은 항목\n취소\n"), code=4)
        self.assertIn("기본 지연 시간 2,500밀리초", screen)
        self.assertIn("1.2 [답변 대기]", screen)
        self.assertNotIn("1.1 [답변 완료]", screen)
        self.assertNotIn("시간을 100으로", screen)
        self.assertIn("답할 질문이 없습니다", screen)
        self.assertEqual(self.query(code=0)["review_ref"], partial["review_ref"])
        self.args = root + ["--draft", number]
        held = self.query(code=0)
        self.assertEqual(held["status"], "unchanged")
        self.assertEqual(held["review"]["source_checks"], first["review"]["source_checks"][1:])
        self.args = root + ["--resume", number]
        request = json.dumps({"review_ref": partial["review_ref"], "changes": [reply]})
        reviewed = self.query("--input", "-", body=request, code=0)
        self.assertFalse(reviewed["can_resume"])
        self.assertEqual(reviewed["review"]["unresolved_items"], [])
        self.assertEqual(self.document.read_bytes(), limit_only)
        self.args = root + ["--resume"]
        self.assertEqual(self.query(code=0)["records"], [])
        self.args = root + ["--draft", number]
        final = self.query(code=0)
        self.assertEqual([x["item"] for x in final["additions"]], [1])
        self.assertEqual(final["review"]["source_checks"], [])
        self.query("--apply", "--input", "-", body=self.approval(final), code=0)
        body = self.document.read_text(encoding="utf-8")
        for expected in ("기본 지연 시간 2,500밀리초", "25,000밀리초 이상 대기 생략", "예외는 3,000밀리초 추가", "시간을 100으로"):
            self.assertEqual(body.count(expected), 1)
        self.assertNotIn("경계가 불명확", body)
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.send.assert_called_once()

    def test_saved_answer_keeps_only_its_linked_contract_and_verification_in_view(self):
        contract = self.wiki / "terms.md"
        contract.write_bytes(b"# Api\nPeriod in ms\n# Extra\nEXCLUDED_CONTRACT\n")
        notes = self.wiki / "unused.md"
        notes.write_bytes(b"Unrelated note\n")
        entries = json.loads(self.mapping.read_bytes())["entries"]
        entries.extend(dict(root="wiki", role="contract", scope=scope, path=contract.name, section=section)
                       for scope, section in (("primary", "Api"), ("second", "Extra")))
        entries.append(dict(root="wiki", role="evidence", scope="primary", path=notes.name))
        self.write_json(self.mapping, {"entries": entries})
        self.code.write_bytes(b"limit = 100\nassert limit == 100\n")
        before = {p: p.read_bytes() for p in (self.mapping, self.code, contract, notes)}
        self.candidate["items"].append({"basis": "unknown", "statement": "환산 시점 미확인",
                                        "evidence": [{"source": 2, "line": 2, "quote": "100"}]})
        context = {"source": 3, "line": 2, "quote": "ms"}
        self.candidate["source_checks"] = [
            {"role": "context", "related": [1, 2], "reason": "계약의 시간 단위", "evidence": context},
            {"role": "unresolved", "related": [1], "reason": "단위는 무엇인가?", "evidence": context},
            {"role": "verification", "related": [1, 2], "reason": "시간 검사",
             "evidence": {"source": 1, "line": 2, "quote": "assert"}},
            {"role": "verification_gap", "related": [2], "reason": "별개 조건의 검사 부족",
             "evidence": {"source": 1, "line": 1, "quote": "limit"}}]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--resume", number]
        self.query(terminal=Terminal("정정 1 기본 시간은 100\n보류 2\n답변 1.1 밀리초 단위\n저장\n"), code=0)
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertNotIn("followup", plan)
        saved = self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        self.assertEqual(saved["status"], "applied")
        followup = saved["followup"]
        self.assertEqual(followup["items"], [1])
        self.assertEqual(followup["documents"], [
            {"path": contract.name, "line": 2, "items": [1],
             "references": [{"scope": "primary", "role": "contract", "section": "Api"}]}])
        self.assertEqual(followup["verification"], [
            {"role": "verification", "related": [1], "reason": "시간 검사",
             "evidence": {"root": "code", "path": "primary/rules.py", "line": 2}}])
        again = self.query(code=0)
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["followup"], followup)
        self.assertEqual(again["remaining"], [2])
        self.assertEqual([r["path"] for r in again["review"]["uncited_sources"]], [notes.name])
        screen = self.query(terminal=Terminal(""), code=0)
        self.assertIn("wiki/terms.md:2", screen)
        self.assertIn("primary/rules.py:2", screen)
        self.assertNotIn("별개 조건의 검사 부족", screen)
        self.assertNotIn("Period in ms", screen)
        self.assertIn("--resume " + number, screen)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.send.assert_called_once()
        contract.write_bytes(b"# Api\nChanged\n# Extra\nEXCLUDED_CONTRACT\n")
        self.assertEqual(self.query()["reason"], "resume_source_changed")

    def test_draft_links_shared_evidence_once_and_holds_only_the_unresolved_rule(self):
        self.code.write_bytes(b"limit = 100\nlag = 2500\nassert limit == 100\n")
        lag = {"source": 1, "line": 2, "quote": "lag"}
        self.candidate["items"].extend([
            {"basis": "observed", "statement": "지연 시간은 2,500밀리초입니다.", "evidence": [lag]},
            {"basis": "unknown", "statement": "보정 적용 시점", "evidence": [lag]}])
        self.candidate["source_checks"] = [
            {"role": "verification", "related": [1], "reason": "기본 시간 검사",
             "evidence": {"source": 1, "line": 3, "quote": "assert"}},
            {"role": "verification_gap", "related": [1, 2], "reason": "합계 검사는 확인하지 못했습니다.",
             "evidence": lag},
            {"role": "unresolved", "related": [2], "reason": "대기 생략 경계가 빠졌습니다.", "evidence": lag},
            {"role": "unresolved", "related": [3], "reason": "별도 보정 규칙", "evidence": lag}]
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--resume", number]
        self.query(terminal=Terminal("확인 1\n확인 2\n보류 3\n저장\n"), code=0)
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual([item["item"] for item in plan["additions"]], [1])
        self.assertEqual(plan["held"], [2, 3])
        self.assertEqual(plan["review"]["unresolved_items"], [2])
        self.assertEqual(plan["review"]["source_checks"], first["review"]["source_checks"][:3])
        self.assertEqual(plan["review"]["uncited_sources"], first["review"]["uncited_sources"])
        screen = self.query("--apply", terminal=Terminal("y\n"), code=0)
        self.assertIn("검사 근거", screen)
        self.assertEqual(screen.count("합계 검사는"), 1)
        self.assertIn("대기 생략 경계", screen)
        self.assertNotIn("별도 보정 규칙", screen)
        self.assertIn("wiki/rules.md:1~2", screen)
        self.assertIn("--resume " + number, screen)
        body = self.document.read_text(encoding="utf8")
        self.assertIn("시간을 100으로", body)
        for excluded in ("지연 시간", "합계 검사", "대기 생략", "보정", "rules.py"):
            self.assertNotIn(excluded, body)
        again = self.query(code=0)
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["review"]["unresolved_items"], [2])
        self.assertEqual(again["review"]["source_checks"], first["review"]["source_checks"][1:3])
        self.send.assert_called_once()

    def test_requirements_only_finish_after_verifying_all_selected_writes(self):
        self.candidate["items"].append({"basis": "documented", "statement": "기본 시간은 100밀리초입니다.",
                                        "evidence": [{"source": 2, "line": 2, "quote": "100"}]})
        candidate = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.assertEqual(candidate["completion"]["status"], "needs_review")
        number = str(candidate["record"]["id"])
        self.use_local_review()
        self.query(number, "--edit", terminal=Terminal("확인 1\n확인 2\n저장\n"), code=0)
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual(plan["completion"]["status"], "draft")
        updated = self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        self.assertEqual(updated["completion"]["status"], "complete")
        self.assertEqual(updated["completion"]["scope"], "requirements")
        self.assertIn("요청 범위 완료", self.query(terminal=Terminal(""), code=0))
        self.send.assert_called_once()

    def test_reviewed_but_blocked_item_explains_the_conflict_without_requesting_another_answer(self):
        self.candidate["items"].append({"basis": "conflict", "statement": "분 단위와 밀리초 단위가 다릅니다.",
                                        "evidence": [self.candidate["items"][0]["evidence"][0],
                                                     {"source": 2, "line": 2, "quote": "100"}]})
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--resume", number]
        self.query(terminal=Terminal("확인 1\n정정 2 시간은 밀리초로 표시합니다.\n저장\n"), code=0)
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual(plan["status"], "unchanged")
        self.assertEqual(plan["remaining"], [])
        self.assertEqual(plan["review"]["conflict_links"], [{"item": 1, "conflicts": [2]}])
        screen = self.query(terminal=Terminal(""), code=0)
        self.assertIn("1번과 인용 위치가 겹치는 충돌 항목: 2", screen)
        self.assertIn("--review " + number + " --edit", screen)
        self.assertNotIn("--resume", screen)
        self.assertNotIn("분 단위", self.document.read_text(encoding="utf8"))
        self.send.assert_called_once()

    def test_long_review_prioritizes_unresolved_conditions_and_keeps_all_links_in_json(self):
        for name in ("reader", "timer", "writer"):
            (self.code.parent / (name + ".py")).write_text("value = 0\n", encoding="utf-8")
        preview = self.query()
        source, = (number for number, entry in enumerate(preview["sources"], 1)
                   if entry["root"] == "code" and entry["path"] == "primary/rules.py")
        evidence = self.candidate["items"][0]["evidence"][0]
        evidence["source"] = source
        self.candidate["source_checks"] = [
            {"role": "verification_gap", "related": [1], "reason": f"검사 범위 {n}",
             "evidence": evidence} for n in range(3)]
        self.candidate["source_checks"].append({"role": "unresolved", "related": [1],
                                                "reason": "대기 시간 포함 여부를 확인하세요.",
                                                "evidence": evidence})
        first = self.query("--approve-analysis", preview["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--resume", number]
        self.query(terminal=Terminal("확인 1\n저장\n"), code=0)
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual(plan["status"], "unchanged")
        self.assertEqual(plan["remaining"], [1])
        self.assertEqual(len(plan["review"]["source_checks"]), 4)
        self.assertEqual(len(plan["review"]["uncited_sources"]), 4)
        screen = self.query(terminal=Terminal(""), code=0)
        self.assertIn("대기 시간 포함 여부", screen)
        self.assertEqual(screen.count("검사 범위"), 2)
        self.assertIn("전체 목록", screen)
        self.assertIn("--review " + number, screen)
        self.assertIn("--resume " + number, screen)
        self.send.assert_called_once()

    def test_resume_resolves_one_rule_with_a_new_effective_month_and_preserves_its_neighbor(self):
        original = "보존 기간은 7일이다."
        text = f"# Api\r\n{original} 지연 시간은 호출자가 지정한다.\r\n# Extra\r\nEXCLUDED_SECOND\r\n"
        self.document.write_bytes(text.encode("utf-8-sig"))
        self.candidate["items"][0].update(basis="conflict", statement="보존 기간의 불일치")
        self.candidate["items"][0]["evidence"].append({"source": 2, "line": 2, "quote": "7일"})
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        number = str(first["record"]["id"])
        self.use_local_review()
        self.args = self.args[:3] + ["--resume", number]
        changes = [{"action": "correct", "item": 1, "text": "보존 기간은 10일이다"},
                   {"action": "schedule", "item": 1, "start": "2027-01", "text": "보존 기간은 14일이다"},
                   {"action": "replace", "item": 1, "text": original}]
        request = json.dumps({"review_ref": first["review_ref"], "changes": changes})
        saved = self.query("--input", "-", body=request, code=0)
        self.assertEqual(saved["feedback"]["answers"][0]["scheduled"]["start"], "2027-01")
        self.assertNotIn(original, json.dumps(saved["feedback"], ensure_ascii=False))
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertEqual(plan["additions"], [])
        self.assertEqual(plan["replacements"][0]["before"], original)
        new = "2027-01 시행 전 기준 · 보존 기간은 10일이다 / 2027-01부터 보존 기간은 14일이다."
        screen = self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertIn(original, screen)
        self.assertIn(new, screen)
        self.assertEqual(self.document.read_bytes(), text.encode("utf-8-sig"))
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan), code=0)["status"], "applied")
        self.assertEqual(self.document.read_bytes(), text.replace(original, new).encode("utf-8-sig"))
        repeat = self.query(code=0)
        self.assertEqual((repeat["status"], repeat["reused"]), ("unchanged", [1]))
        self.send.assert_called_once()

    def test_terminal_keeps_a_dated_answer_local_until_the_exact_change_is_approved(self):
        first = self.reviewed_fixture()
        number = str(first["record"]["id"])
        self.args = self.args[:3] + ["--resume", number]
        screen = self.query(terminal=Terminal("정정 3 지연 시간 2,500밀리초\n시행 3 2027-02-29 지연 시간 500밀리초\n"
                                              "시행 3 2028-02-29 지연 시간 1,000밀리초\n보기\n저장\n"), code=0)
        self.assertIn("YYYY-MM", screen)
        self.assertIn("2028-02-29부터 지연 시간 1,000밀리초", screen)
        saved = self.query(code=0)
        self.assertEqual(saved["feedback"]["revision"], 1)
        self.assertEqual(saved["feedback"]["answers"][0]["scheduled"]["start"], "2028-02-29")
        self.args = self.args[:3] + ["--draft", number]
        plan = self.query(code=0)
        self.assertIn("2028-02-29부터 지연 시간 1,000밀리초", plan["additions"][0]["markdown"])
        self.assertNotIn("2027-02", str(plan))
        self.assertNotIn("지연 시간", self.document.read_text(encoding="utf8"))
        self.send.assert_called_once()

    def test_apply_and_resume_one_more_answer_without_rewriting_other_sections(self):
        code = self.code.read_bytes()
        index = self.mapping.read_bytes()
        original = self.document.read_bytes()
        plan = self.prepare()
        self.assertEqual(self.document.read_bytes(), original)
        self.assertEqual([item["item"] for item in plan["additions"]], [3])
        self.assertEqual(plan["held"], [1, 4])
        self.assertEqual(plan["completion"]["pending_requirements"], [1, 4])
        self.assertEqual(plan["completion"]["scope"], "requirements")
        self.assertEqual(plan["reused"], [2])
        self.assertEqual((plan["path"], plan["section"]), ("rules.md", "Api"))
        applied = self.query("--apply", "--input", "-", body=self.approval(plan), code=0)
        self.assertEqual(applied["status"], "applied")
        first = self.document.read_text(encoding="utf8")
        self.assertEqual(first, "# Api\n100\n\n- **기대 동작** 지연 시간은 2,500밀리초입니다.\n\n# Extra\nEXCLUDED_SECOND\n")
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        draft_args = self.args
        self.args = draft_args[:3] + ["--resume", self.number]
        self.query(terminal=Terminal("정정 4 보정을 먼저 적용합니다.\n저장\n"), code=0)
        self.args = draft_args
        second = self.query(code=0)
        self.assertEqual([item["item"] for item in second["additions"]], [4])
        self.assertEqual(second["citation_basis"], "before_application")
        self.assertIn("보정", second["additions"][0]["markdown"])
        self.query("--apply", terminal=Terminal("y\n"), code=0)
        after = self.document.read_text(encoding="utf8")
        self.assertEqual(after.count("지연 시간"), 1)
        self.assertEqual(after.count("보정"), 1)
        self.assertEqual(after.split("# Extra")[1], first.split("# Extra")[1])
        self.assertEqual((self.code.read_bytes(), self.mapping.read_bytes()), (code, index))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.send.assert_called_once()

    def test_enter_and_a_stale_approval_cannot_change_a_document(self):
        original = self.document.read_bytes()
        plan = self.prepare()
        cancelled = self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertIn("Enter=취소", cancelled)
        self.assertEqual(self.query("--apply", "--input", "-", body="{}",
                                    code=2)["reason"], "invalid_document_approval")
        denied = json.loads(self.approval(plan))
        denied["evidence"]["response"] = "n"
        self.assertEqual(self.query("--apply", "--input", "-", body=json.dumps(denied),
                                    code=2)["reason"], "invalid_document_approval")
        draft_args = self.args
        self.args = self.review_args
        self.query(self.number, "--edit", terminal=Terminal("정정 3 지연 시간은 1,000밀리초입니다.\n저장\n"), code=0)
        self.args = draft_args
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        self.assertEqual(self.document.read_bytes(), original)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM file_edits").fetchone(), (0,))
        self.send.assert_called_once()

    def test_change_to_an_unselected_section_invalidates_the_file_approval(self):
        plan = self.prepare()
        changed = self.document.read_bytes() + b"team change\n"
        self.document.write_bytes(changed)
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        self.assertEqual(self.document.read_bytes(), changed)
        self.send.assert_called_once()

    def interrupt(self, where, plan):
        def stop(*args, **kwargs):
            raise KeyboardInterrupt

        with patch.object(editing, where, new=stop):
            response = self.query("--apply", "--input", "-", body=self.approval(plan), code=4)
        self.assertEqual(response["reason"], "user_cancelled")

    def edits(self):
        with self.tx() as db:
            return db.execute("SELECT attempt_id,result_json FROM file_edits").fetchall()

    def test_before_writing_reuses_the_approved_edit_after_checking_the_original_inputs(self):
        original = self.document.read_bytes()
        plan = self.prepare()
        self.interrupt("_prepare_copy", plan)
        before = self.edits()
        self.assertEqual(self.document.read_bytes(), original)
        ready = self.query(code=0)
        self.assertTrue(ready["retry_write"])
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
        self.send.assert_called_once()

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
        self.assertEqual(ready["record_only"], "applied")
        self.assertNotEqual(ready["plan_ref"], plan["plan_ref"])
        self.assertEqual(self.query("--apply", "--input", "-", body=self.approval(plan))["reason"], "draft_changed")
        self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertEqual(self.edits(), pending)
        with patch.object(editing, "_write_body", side_effect=AssertionError("unexpected second write")):
            done = self.query("--apply", "--input", "-", body=self.approval(ready), code=0)
        self.assertEqual((done["status"], done["cleanup"]), ("applied", "complete"))
        self.assertEqual(self.document.read_bytes(), current)
        self.assertEqual([r[0] for r in self.edits()], [pending[0][0]])
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.args = draft[:3] + ["--resume"]
        self.assertFalse(self.query(code=0)["records"][0]["write_pending"])
        self.send.assert_called_once()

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
        self.send.assert_called_once()

    def test_changed_mapping_and_edits_during_confirmation_do_not_finalize_an_old_result(self):
        plan = self.prepare()
        self.interrupt("_result", plan)
        pending = self.edits()
        index = self.mapping.read_bytes()
        self.mapping.write_bytes(index.replace(b'Api"', b'Other"'))
        with patch("oneploom.installation.wiki_edits.InterruptedAmendment.inspect",
                   side_effect=AssertionError("target no longer selected")):
            self.assertEqual(self.query()["reason"], "draft_changed")
        self.mapping.write_bytes(index)
        ready = self.query(code=0)
        updated = self.document.read_bytes() + b"team note after preview\n"

        def new_edit(stream, output, message, *, default):
            self.document.write_bytes(updated)
            return confirm(stream, output, message, default=default)

        with patch("oneploom.commands.drafts.confirm", side_effect=new_edit):
            text = self.query("--apply", terminal=Terminal("y\n"))
        self.assertIn("다시 확인", text)
        self.assertEqual(ready["record_only"], "applied")
        self.assertEqual(self.edits(), pending)
        self.assertEqual(self.document.read_bytes(), updated)
        self.send.assert_called_once()

    def test_interrupted_restore_remains_discoverable_with_no_open_questions(self):
        original = self.document.read_bytes()
        self.prepare()
        draft = self.args
        self.args = draft[:3] + ["--resume"]
        self.query(self.number, terminal=Terminal("확인 1\n정정 4 보정 적용 이후\n저장\n"), code=0)
        self.args = draft
        plan = self.query(code=0)
        self.assertEqual(plan["remaining"], [])
        write = editing._write_body

        def fail_document(stream, path, content):
            if path == self.document and content != original:
                raise OSError("write failed")
            return write(stream, path, content)

        with patch.object(editing, "_write_body", side_effect=fail_document):
            self.interrupt("_result", plan)
        self.assertEqual(self.document.read_bytes(), original)
        self.args = draft[:3] + ["--resume"]
        row, = self.query(code=0)["records"]
        self.assertTrue(row["write_pending"])
        self.assertEqual(row["remaining"], [])
        self.args = draft
        self.assertEqual(self.query(code=0)["record_only"], "restored")
        with patch.object(editing, "_write_body", side_effect=AssertionError("unexpected write")):
            text = self.query("--apply", terminal=Terminal("y\n"), code=0)
        self.assertIn("복원된 것", text)
        self.assertEqual(self.document.read_bytes(), original)
        self.assertEqual(json.loads(self.edits()[0][1])["status"], "restored")
        self.args = draft[:3] + ["--resume"]
        self.assertEqual(self.query(code=0)["records"], [])
        self.send.assert_called_once()
