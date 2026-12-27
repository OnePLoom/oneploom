"""대화를 전환해도 현재 지시와 다른 작업의 상태를 섞지 않는다."""

import json
import os
import shutil
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from oneploom.errors import Problem
from oneploom.followup import workspace
from .task_fixture import TaskFixture


@unittest.skipUnless(os.name == "nt", "Windows 실제 대화 연결")
class TaskResumeTests(TaskFixture, unittest.TestCase):
    def test_new_access_needs_a_current_review_and_keeps_both_windows_baselines(self):
        source = self.root / "source"
        source.write_bytes(b"base")
        first = self.create("공동 작업", "남은 검사", scope={"code": ["source"], "wiki": ["rule"]})
        self.select(first["id"], session=self.b)
        self.call("mark")
        source.write_bytes(b"before")
        self.call("mark", session=self.b)
        self.compact(self.a)
        (self.old / "rule").write_bytes(b"later")
        before = self.call("status")
        other = self.call("status", session=self.b)
        self.assertEqual(before["changed"], ["code:source", "wiki:rule"])
        self.assertEqual(before["changed_since_precompact"], ["wiki:rule"])

        # Windows가 반환하는 접근 규칙만 다르게 한다. 실제 파일이나 권한을 바꾸지 않는다.
        access = workspace.file_access
        with patch.object(workspace, "file_access", lambda f: access(f) + "(A;;GR;;;SY)"):
            with patch.object(workspace, "observe_file", wraps=workspace.observe_file) as opened:
                with self.assertRaises(Problem):
                    self.call("mark", ref=first["ref"])
                with self.assertRaises(Problem):
                    self.compact(self.a)
                opened.assert_not_called()
            current = self.call("read")
            self.assertTrue(current["access_changed"])
            self.assertNotIn("edited", current)
            self.assertNotEqual(first["ref"], current["ref"])
            state = self.call("status", ref=current["ref"])
            self.assertEqual(state["changed"], before["changed"])
            self.assertEqual(state["changed_since_precompact"], before["changed_since_precompact"])
            with patch.object(workspace, "observe_file", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    self.call("mark", ref=current["ref"])
            self.assertTrue(self.call("read")["access_changed"])
            self.call("mark", ref=current["ref"])
            self.assertNotIn("access_changed", self.call("read"))
            self.assertEqual(self.call("status"), {"status": "current"})
            self.assertEqual(self.call("status", session=self.b), other)
            source.write_bytes(b"new")
            self.compact(self.a)
            self.assertTrue(self.call("status")["unchanged"])

    def test_switch_refreshes_only_the_generated_list_and_preserves_a_user_edit(self):
        first = self.create("첫 작업", "한 가지")
        second = self.create("다음 작업", "다른 일")
        index = self.folder / "active.md"
        access = workspace.file_access
        with patch.object(workspace, "file_access", lambda f: access(f) + "(A;;GR;;;SY)"):
            self.select(first["id"])
            self.assertIn("첫 작업](tasks/" + first["id"] + "/active.md) — 진행 (마지막 선택)", index.read_text("utf-8"))
        index.write_bytes(b"my notes")
        self.select(second["id"])
        self.assertEqual(index.read_bytes(), b"my notes")

    def test_a_different_owner_or_replaced_scope_is_not_an_access_refresh(self):
        self.create("확인", "원래 작업", scope={"code": ["source"]})
        with patch.object(workspace, "observe_file", wraps=workspace.observe_file) as opened:
            with patch.object(workspace, "file_access", return_value="O:SYD:(A;;GR;;;SY)"):
                read = self.call("read")
                self.assertTrue(read["edited"])
                self.assertNotIn("access_changed", read)
                with self.assertRaises(Problem):
                    self.call("mark", ref=read["ref"])
            scope = self.folder / "scope.json"
            old = scope.rename(self.folder / "original")
            scope.write_bytes(old.read_bytes())
            read = self.call("read")
            self.assertTrue(read["edited"])
            with self.assertRaises(Problem):
                self.call("status", ref=read["ref"])
            opened.assert_not_called()
        self.assertTrue(self.call("finish", ref=read["ref"])["kept"])
        self.assertEqual(scope.read_bytes(), old.read_bytes())

    def test_splitting_a_memo_does_not_retarget_its_relative_evidence(self):
        first = self.create("첫 검토", "이 작업 기준의 결과만 확인")
        origin = self.folder.relative_to(self.root).as_posix()
        report = self.folder / "result.txt"
        report.write_bytes(b"first")
        second = self.create("다른 검토", "이 작업 기준의 결과만 확인", session=self.b)
        for item in first, second:
            (self.folder / "tasks" / item["id"] / report.name).write_bytes(b"other")
        copied = self.call("read")
        self.assertEqual(copied["reference_base"], origin)
        self.assertEqual((self.root / copied["reference_base"] / report.name).read_bytes(), b"first")
        self.call("save", ref=copied["ref"], status="waiting")
        self.assertEqual(self.call("read", id=first["id"], session=self.b)["reference_base"], origin)
        listing = self.call("list")
        self.assertNotIn("reference_base", str(listing))
        selected = self.call("select", id=second["id"], base=listing["base"])
        self.assertEqual(selected["reference_base"], f"{origin}/tasks/{second['id']}")
        self.assertEqual(report.read_bytes(), b"first")

        # 작업 폴더는 그대로지만 이전 보고서를 두었던 상위 폴더만 바뀌었다.
        former = self.folder.with_name("former")
        self.folder.rename(former)
        self.folder.mkdir()
        (former / "tasks").rename(self.folder / "tasks")
        report.write_bytes(b"unrelated")
        self.assertNotIn("reference_base", self.call("read", id=first["id"]))
        self.assertEqual(self.call("read")["reference_base"], selected["reference_base"])

    def test_saved_notes_must_still_be_readable_with_the_same_decoding_rules(self):
        saved = self.create("기존 작업", "사용자가 남긴 조건")
        with self.assertRaises(Problem):
            self.call("save", ref=saved["ref"], note="\ufeff\r\n")
        self.assertEqual(self.call("read")["note"], "사용자가 남긴 조건")

    def test_an_unreadable_destination_cannot_displace_the_confirmed_task(self):
        left = self.create("기존 작업", "남은 조건")
        right = self.create("다른 작업", "요청 대기")
        note = self.folder / "tasks" / left["id"] / "active.md"
        previous = self.call("list")
        for data in (b"", b"\xff"):
            note.write_bytes(data)
            with self.assertRaises(Problem):
                self.select(left["id"])
            self.assertEqual(self.call("list"), previous)
            self.assertEqual(self.call("read")["id"], right["id"])
            self.assertEqual(note.read_bytes(), data)

    def test_replacing_the_first_folder_is_not_an_edit_of_the_registered_task(self):
        self.create("기존 작업", "원본")
        original = self.folder.with_name("original")
        self.folder.rename(original)
        shutil.copytree(original, self.folder)
        other = self.folder / "active.md"
        other.write_bytes(b"unrelated")
        with self.assertRaises(Problem) as renamed:
            self.call("read")
        self.assertEqual(renamed.exception.reason, "followup_changed")
        self.folder.rename(self.folder.with_name("other"))
        original.rename(self.folder)
        self.assertEqual(self.call("read")["note"], "원본")

    def test_changing_wiki_preserves_the_note_without_reusing_the_old_scope(self):
        path = "map.json"
        first = self.create("이전 연결", "기존 범위", scope={"wiki": [path]})
        self.call("mark")
        self.connect_wiki(self.wiki)
        with self.assertRaises(Problem):
            self.call("save", ref=first["ref"], note="낡은 요청")
        note = self.call("read")
        self.assertTrue(note["wiki_changed"])
        with patch.object(workspace, "observe_file", side_effect=AssertionError("다른 위키")):
            with self.assertRaises(Problem) as wrong:
                self.compact(self.a)
        self.assertEqual(wrong.exception.reason, "followup_wiki_changed")
        self.call("save", ref=note["ref"], scope={"wiki": [path]})
        self.assertEqual(self.call("read")["note"], "기존 범위")
        self.assertEqual(self.call("status")["status"], "stale")
        self.call("mark")
        self.assertEqual(self.call("status")["status"], "current")

    def test_two_windows_keep_separate_observations_and_close_only_one_task(self):
        first = self.create("검사 [재시도]", "수정 금지\n답변을 기다림", status="waiting", scope={"code": ["a.txt"]})
        self.assertEqual((self.folder / "active.md").read_text(encoding="utf8"), "수정 금지\n답변을 기다림")
        second = self.create("두 번째", "조사만 진행", session=self.b, scope={"wiki": ["b.md"]})
        left, right = (self.folder / "tasks" / task["id"] for task in (first, second))
        self.assertEqual(self.call("list")["current"], first["id"])
        self.assertEqual(self.call("list")["latest"], second["id"])
        self.assertEqual(self.call("read", session=self.b)["note"], "조사만 진행")
        self.assertEqual(self.call("session-start", **self.event(agent_type="subagent")), {"continue": True})
        self.compact(self.a)
        snapshot, = json.loads((left / "precompact.json").read_bytes())["visits"].values()
        self.assertIn("code:a.txt", snapshot["observation"]["files"])
        self.assertNotIn("wiki:b.md", snapshot["observation"]["files"])
        self.assertFalse((right / "precompact.json").exists())
        self.assertEqual(self.call("read")["status"], "waiting")
        self.call("finish", ref=self.call("read")["ref"])
        self.assertFalse(left.exists())
        self.assertEqual(self.call("list", session=self.b)["current"], second["id"])
        self.assertEqual((right / "active.md").read_text(encoding="utf8"), "조사만 진행")
        self.assertNotIn(first["id"], (self.folder / "active.md").read_text(encoding="utf8"))

    def test_same_selection_in_another_window_cannot_overwrite_a_later_restriction(self):
        first = self.create("원인 확인", "검사 중")
        other = self.select(first["id"], session=self.b)
        self.call("save", session=self.b, ref=other["ref"], note="사용자가 코드를 고쳐서 수정 금지")
        with self.assertRaises(Problem) as stale:
            self.call("save", ref=first["ref"], note="이전 코드에서 통과")
        self.assertEqual(stale.exception.reason, "followup_changed")
        self.assertEqual(self.call("read")["note"], "사용자가 코드를 고쳐서 수정 금지")

    def test_late_events_and_identical_note_after_a_round_trip(self):
        first = self.create("같은 제목", "검증 중", scope={"code": ["first"]})
        second = self.create("같은 제목", "게시 금지", session=self.b)
        original = self.call("read")
        old_event = self.event()
        self.compact(self.a)
        self.assertTrue(self.call("status")["unchanged"])
        self.select(second["id"])
        resumed = self.select(first["id"])
        self.assertEqual(resumed["note"], original["note"])
        self.assertNotEqual(resumed["ref"], original["ref"])
        self.assertEqual(self.select(first["id"])["ref"], resumed["ref"])
        self.assertNotIn("precompact", self.call("status"))
        with patch.object(workspace, "observe_file", side_effect=AssertionError("이전 선택은 읽지 않는다")):
            for change in ({}, {"turn_id": str(uuid4())}, {"session_id": str(uuid4())},
                           {"agent_id": "child"}, {"agent_type": "subagent"}, {"cwd": str(self.root.parent)}):
                self.assertEqual(self.call("pre-compact", **(old_event | change)), {"continue": True})
        for mode in ("save", "finish"):
            with self.assertRaises(Problem):
                self.call(mode, ref=original["ref"])
        self.compact(self.a)
        self.assertTrue(self.call("status")["unchanged"])
        self.assertEqual(self.call("list", session=self.b)["current"], second["id"])

    def test_unbound_session_reads_only_the_requested_task_and_cannot_write(self):
        task = self.create("보류", "사용자 답변 전에는 쓰지 않는다", status="waiting")
        state = self.call("list")
        for session in ("", "invalid", str(uuid4())):
            other = self.call("list", session=session)
            self.assertIsNone(other["current"])
            self.assertNotIn("note", other["tasks"][0])
            self.assertIsNone(self.call("read", id=task["id"], session=session)["ref"])
            with self.assertRaises(Problem):
                self.call("finish", ref=task["ref"], session=session)
        with self.assertRaises(Problem) as missing:
            self.select(task["id"], session="")
        self.assertEqual(missing.exception.reason, "followup_session_required")
        self.assertEqual(self.call("list"), state)

    def test_manual_note_and_remaining_files_do_not_reopen_a_finished_task(self):
        task = self.create("첫 작업", "보류")
        note = self.folder / "active.md"
        note.write_bytes(b"team note")
        with self.assertRaises(Problem):
            self.call("finish", ref=task["ref"])
        ref = self.call("read")["ref"]
        self.assertTrue(self.call("finish", ref=ref)["kept"])
        self.assertEqual(self.call("session-start"), {"continue": True})
        self.assertEqual(self.call("list")["tasks"], [])
        other = self.create("다음 작업", "new")
        child = self.folder / "tasks" / other["id"]
        self.assertEqual(note.read_bytes(), b"team note")
        self.assertEqual((child / "active.md").read_bytes(), b"new")
        note.unlink()
        self.assertIn("hookSpecificOutput", self.call("session-start"))
        self.assertEqual(self.call("read")["note"], "new")
        self.call("finish", ref=other["ref"])
        self.assertFalse(child.exists())
        self.assertEqual(self.call("session-start"), {"continue": True})

    def test_selection_and_record_changes_in_other_windows_have_different_effects(self):
        first = self.create("한 작업", "미해결")
        self.assertEqual(self.call("check", ref=first["ref"]), {"status": "current"})
        observer = self.select(first["id"], session=self.b)
        self.assertNotEqual(observer["ref"], first["ref"])
        self.assertTrue(self.call("check", ref=first["ref"])["shared"])
        self.assertNotEqual(self.call("read")["role_key"], observer["role_key"])
        new = self.call("save", session=self.b, ref=observer["ref"], status="waiting", note="수정과 게시 보류")
        self.assertEqual(new["question"], "ask_once")
        with self.assertRaises(Problem):
            self.call("check", ref=first["ref"])
        with self.assertRaises(Problem):
            self.call("save", ref=first["ref"], status="waiting")
        self.assertEqual(self.call("read")["question"], "do_not_ask")
        with self.assertRaises(Problem):
            self.call("save", ref=new["ref"], note="다른 창")
        self.call("finish", ref=new["ref"], session=self.b)
        self.assertIsNone(self.call("list")["current"])
        with self.assertRaises(Problem):
            self.call("save", ref=first["ref"], note="이전 상태")

    def test_a_question_belongs_to_the_transition_not_the_window_or_wording(self):
        first = self.create("공동 검토", "변경 범위 결정 전", status="waiting")
        self.assertEqual(first["question"], "ask_once")
        self.assertEqual(self.call("list")["tasks"][0]["question"], "do_not_ask")
        second = self.select(first["id"], session=self.b)
        self.assertEqual(second["question"], "do_not_ask")
        repeat = self.call("save", session=self.b, ref=second["ref"], status="waiting", note="범위를 정할 때까지 대기")
        self.assertEqual(repeat["question"], "do_not_ask")
        self.assertEqual(self.call("save", session=self.b, ref=repeat["ref"], status="waiting"), repeat)
        resumed = self.call("read")
        self.assertEqual(resumed["question"], "do_not_ask")
        answered = self.call("save", ref=resumed["ref"], status="open", note="범위 확인함")
        self.assertNotIn("question", answered)
        other = self.call("save", ref=answered["ref"], status="waiting", note="새 결정 필요")
        self.assertEqual(other["question"], "ask_once")

    def test_status_keeps_both_baselines_when_files_change_across_compaction(self):
        self.create("검토", "다음 확인", scope={"code": ["source"], "wiki": ["rule.md"]})
        source, rule = self.root / "source", self.old / "rule.md"
        source.write_bytes(b"original")
        self.call("mark")
        source.write_bytes(b"edit")
        self.compact(self.a)
        same = self.call("status")
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["changed"], ["code:source"])
        self.assertNotIn("changed_since_precompact", same)
        rule.write_bytes(b"new")
        with patch.object(workspace, "observe_file", wraps=workspace.observe_file) as watched:
            both = self.call("status")
            self.assertEqual(watched.call_count, 2)
        self.assertEqual(both["changed"], ["code:source", "wiki:rule.md"])
        self.assertEqual(both["changed_since_precompact"], ["wiki:rule.md"])
        source.write_bytes(b"original")
        rule.unlink()
        reverted = self.call("status")
        self.assertFalse(reverted["unchanged"])
        self.assertNotIn("changed", reverted)
        self.assertEqual(reverted["changed_since_precompact"], ["code:source"])
        self.call("mark")
        self.assertEqual(self.call("status"), {"status": "current"})

    def test_replacing_a_scope_does_not_repeat_the_withdrawn_names(self):
        task = self.create("검토", "처음", scope={"code": ["previous"]})
        self.call("mark")
        (self.root / "previous").write_bytes(b"data")
        self.compact(self.a)
        self.call("save", ref=task["ref"], scope={"code": ["next"]})
        result = self.call("status")
        self.assertEqual(result["changed"], ["code:next", "scope.json"])
        self.assertEqual(result["changed_since_precompact"], result["changed"])
        self.assertNotIn("previous", str(result))

    def test_shared_task_keeps_independent_checks_and_compactions(self):
        task = self.create("검토", "공통 제한", scope={"code": ["source"], "wiki": ["rule.md"]})
        self.select(task["id"], session=self.b)
        source, rule = self.root / "source", self.old / "rule.md"
        source.write_bytes(b"original")
        self.call("mark")
        source.write_bytes(b"edit")
        self.compact(self.a)
        self.call("mark", session=self.b)
        rule.write_bytes(b"new")
        self.compact(self.b)

        left = self.call("status")
        self.assertEqual(left["changed"], ["code:source", "wiki:rule.md"])
        self.assertEqual(left["changed_since_precompact"], ["wiki:rule.md"])
        right = self.call("status", session=self.b)
        self.assertEqual(right["changed"], ["wiki:rule.md"])
        self.assertTrue(right["unchanged"])
        self.call("mark", session=self.b)
        self.assertEqual(self.call("status", session=self.b), {"status": "current"})
        self.assertEqual(self.call("status"), left)

        source.write_bytes(b"original")
        rule.unlink()
        reverted = self.call("status")
        self.assertNotIn("changed", reverted)
        self.assertEqual(reverted["changed_since_precompact"], ["code:source"])
        self.assertEqual(self.call("status", session=self.b)["changed"], ["code:source", "wiki:rule.md"])

    def test_clock_changes_do_not_order_or_discard_another_windows_observations(self):
        task = self.create("공통", "검토", scope={"code": ["source"]})
        self.select(task["id"], session=self.b)
        source = self.root / "source"
        now = time.time()
        with patch("oneploom.followup.observation.time.time", return_value=now):
            self.call("mark")
            source.write_bytes(b"edit")
            self.compact(self.a)
            self.assertTrue(self.call("status")["unchanged"])
        with patch("oneploom.followup.observation.time.time", return_value=now - 60):
            self.call("mark", session=self.b)
            source.write_bytes(b"later")
            self.compact(self.b)
            state = self.call("status")
            self.assertEqual(state["changed"], ["code:source"])
            self.assertEqual(state["changed_since_precompact"], ["code:source"])
            self.call("mark")
            self.assertEqual(self.call("status"), {"status": "current"})
            self.assertTrue(self.call("status", session=self.b)["unchanged"])

    def test_returning_to_a_shared_task_drops_only_the_abandoned_visit(self):
        task = self.create("공통", "미결", scope={"code": ["source"]})
        other = self.create("별개", "독립")
        self.select(task["id"])
        self.select(task["id"], session=self.b)
        for session in (self.a, self.b):
            self.call("mark", session=session)
        source = self.root / "source"
        source.write_bytes(b"edit")
        for session in (self.a, self.b):
            self.compact(session)
        before = self.call("status", session=self.b)
        self.select(other["id"])
        self.select(task["id"])
        self.assertEqual(self.call("status"), {"status": "stale", "unmarked": True})
        self.assertEqual(self.call("status", session=self.b), before)
        self.call("mark")
        source.write_bytes(b"next")
        self.compact(self.a)
        self.assertTrue(self.call("status")["unchanged"])
        self.assertEqual(self.call("status", session=self.b)["changed_since_precompact"], ["code:source"])
        for name in ("marker.json", "precompact.json"):
            data = (self.folder / "tasks" / task["id"] / name).read_text(encoding="utf-8")
            self.assertEqual(len(json.loads(data)["visits"]), 2)
            self.assertNotIn(self.a, data)
            self.assertNotIn(self.b, data)

    def test_observing_a_previous_revision_cannot_open_a_replaced_scope(self):
        first = self.create("검토", "첫 입력", scope={"code": ["first"]})
        other = self.select(first["id"], session=self.b)
        self.call("save", session=self.b, ref=other["ref"], scope={"code": ["later"]})
        with patch.object(workspace, "observe_file", wraps=workspace.observe_file) as watched:
            for mode in ("status", "mark"):
                with self.subTest(mode=mode):
                    with self.assertRaises(Problem) as stale:
                        self.call(mode, ref=first["ref"])
                    self.assertEqual(stale.exception.reason, "followup_changed")
                    with self.assertRaises(Problem):
                        self.call(mode, ref=None)
                    with self.assertRaises(Problem):
                        self.call(mode, revision=first["ref"])
            watched.assert_not_called()
        self.assertFalse((self.folder / "marker.json").exists())
        latest = self.call("read")
        self.assertEqual(latest["scope"], {"code": ["later"]})
        self.call("mark", ref=latest["ref"])
        self.assertEqual(self.call("status", ref=latest["ref"]), {"status": "current"})

    def test_repeated_observation_does_not_rewrite_an_unchanged_snapshot(self):
        self.create("작업", "확인", scope={"code": ["input", "input"]})
        with patch.object(workspace, "observe_file", wraps=workspace.observe_file) as watched:
            self.compact(self.a)
            self.assertEqual(watched.call_count, 1)
        original = self.call("list")
        self.compact(self.a)
        self.assertEqual(self.call("list"), original)
        (self.root / "input").write_bytes(b"data")
        state = self.call("status")
        self.assertTrue(state["unmarked"])
        self.assertNotIn("changed", state)
        self.assertEqual(state["changed_since_precompact"], ["code:input"])
        self.call("mark")
        self.assertEqual(self.call("status"), {"status": "current"})
        self.assertEqual(self.compact(self.a), {"continue": True})

    def test_an_edited_index_does_not_become_a_task_or_replace_the_database(self):
        first = self.create("이름", "one")
        second = self.create("이름", "two")
        main = self.folder / "active.md"
        main.write_bytes(b"[bad](../unregistered)")
        self.select(first["id"])
        self.assertEqual(main.read_bytes(), b"[bad](../unregistered)")
        self.assertEqual(self.call("read")["note"], "one")
        self.assertEqual(self.call("read", id=second["id"])["note"], "two")
        self.assertEqual(self.call("list")["latest"], first["id"])
