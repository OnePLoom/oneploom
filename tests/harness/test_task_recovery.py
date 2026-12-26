"""작업 전환에서 파일, DB, 정리 중 한 부분만 끝났을 때의 실제 재개."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from oneploom.errors import Problem
from oneploom.followup import journal
from oneploom.followup.workspace import Workspace
from .task_fixture import TaskFixture


@unittest.skipUnless(os.name == "nt", "Windows 작업 전환과 복구")
class TaskRecoveryTests(TaskFixture, unittest.TestCase):
    def crash(self, mode, data, at):
        child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", __name__, str(self.root), mode, at],
                               env=dict(os.environ, CODEX_THREAD_ID=self.a, CODEX_SESSION_ID=self.a),
                               input=json.dumps(data).encode(), capture_output=True,
                               cwd=Path(__file__).resolve().parents[2], timeout=60)
        self.assertEqual(child.returncode, 83, child.stdout + child.stderr)

    def recover(self, action="continue", session=None):
        base = self.call("list", session=session)["base"]
        return self.call("recover", base=base, action=action, session=session)

    def test_empty_preparation_is_not_mistaken_for_a_complete_new_memo(self):
        with patch("oneploom.followup.workspace.write_verified", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.create("첫 작업", "진행 중")
        self.assertFalse(self.call("list")["tasks"])
        self.assertIn("hookSpecificOutput", self.call("session-start"))
        with self.assertRaises(Problem) as missing:
            self.recover()
        self.assertEqual(missing.exception.reason, "followup_unwritten")
        self.assertEqual(self.recover("cancel")["status"], "cancelled")
        self.assertFalse(list(self.folder.iterdir()))
        self.create("첫 작업", "다시 확인")
        self.assertEqual(self.call("read")["note"], "다시 확인")

    def test_another_window_recovers_split_and_uses_only_the_confirmed_selection(self):
        first = self.create("첫 작업", "실패 유지", status="waiting", scope={"code": ["input"]})
        self.select(first["id"], session=self.b)
        self.crash("create", {"base": self.call("list")["base"], "title": "새 작업", "note": "조회만"}, "index")
        new_window = str(uuid4())
        state = self.call("list", session=new_window)
        self.assertEqual(state["pending"]["phase"], "prepared")
        self.assertFalse(state["pending"]["same_session"])
        self.assertIsNone(state["current"])
        with self.assertRaises(Problem):
            self.call("read", session=self.b)
        self.assertEqual(self.recover(session=new_window)["status"], "applied")
        self.assertIsNone(self.call("list", session=new_window)["current"])
        self.assertEqual(self.call("list", session=new_window)["latest"], state["pending"]["task"])
        with self.assertRaises(Problem):
            self.call("recover", session=new_window, base=state["base"], action="continue")
        self.assertEqual(self.call("read")["note"], "조회만")
        self.assertEqual(self.call("read", session=self.b)["note"], "실패 유지")
        self.assertEqual(self.call("read", session=self.b)["scope"], {"code": ["input"]})
        self.assertFalse(list(self.folder.rglob("*.old")))
        self.assertFalse(list(self.folder.rglob("*.new")))

    def test_rollback_and_cancel_resume_without_removing_a_new_user_file(self):
        first = self.create("원본", "현재 제한")
        self.crash("save", {"ref": first["ref"], "note": "제약 변경", "scope": {"code": ["input"]}}, "unplaced")
        self.assertFalse((self.folder / "active.md").exists())
        self.crash("recover", {"base": self.call("list")["base"], "action": "cancel"}, "restore")
        self.assertEqual(self.call("list")["pending"]["phase"], "cancelling")
        (self.folder / "custom.md").write_bytes(b"team")
        self.assertEqual(self.recover()["status"], "cancelled")
        self.assertEqual(self.call("read")["note"], "현재 제한")
        self.assertEqual((self.folder / "custom.md").read_bytes(), b"team")
        self.assertFalse(list(self.folder.rglob("*.old")))
        self.assertFalse(list(self.folder.rglob("*.new")))

    def test_commit_then_lost_response_never_reverts_an_applied_choice(self):
        first = self.create("첫 작업", "A")
        second = self.create("둘째", "B")
        self.crash("select", {"base": self.call("list")["base"], "id": first["id"]}, "cleanup")
        state = self.call("list")
        self.assertEqual(state["pending"]["phase"], "applied")
        self.assertEqual(state["current"], first["id"])
        self.assertEqual(self.recover("cancel")["status"], "applied")
        self.assertEqual(self.call("list")["current"], first["id"])
        self.assertEqual(self.call("read", id=second["id"])["note"], "B")
        self.assertEqual(self.call("read")["note"], "A")

    def test_only_the_call_confirming_the_first_wait_asks_even_after_a_crash(self):
        self.crash("create", {"base": self.call("list")["base"], "title": "검토",
                              "note": "변경 범위 미정", "status": "waiting"}, "index")
        pending = self.call("list")
        self.assertEqual(pending["pending"]["phase"], "prepared")
        result = self.recover()
        self.assertEqual(result["question"], "ask_once")
        self.assertEqual(result["id"], pending["pending"]["task"])
        self.assertEqual(self.call("read")["question"], "do_not_ask")
        with self.assertRaises(Problem):
            self.call("recover", base=pending["base"], action="continue")

        # 대기 중인 메모를 고치거나 취소할 때는 새 결정을 묻지 않는다.
        self.crash("save", {"ref": self.call("read")["ref"], "note": "범위 확인 전"}, "unplaced")
        self.assertNotIn("question", self.recover())
        self.assertEqual(self.call("read")["question"], "do_not_ask")
        answered = self.call("save", ref=self.call("read")["ref"], status="open", note="범위 확정")
        self.crash("save", {"ref": answered["ref"], "status": "waiting", "note": "담당자 미정"}, "index")
        self.assertNotIn("question", self.recover("cancel"))
        self.assertEqual(self.call("read")["status"], "open")

    def test_recovering_a_new_wait_from_another_window_does_not_switch_its_task(self):
        first = self.create("검토", "검사 미완료")
        other = self.create("다른 일", "조사만", session=self.b)
        self.crash("save", {"ref": self.call("read")["ref"], "status": "waiting", "note": "담당자 미정"}, "unplaced")
        result = self.recover(session=self.b)
        self.assertEqual(result["question"], "ask_once")
        self.assertEqual(result["id"], first["id"])
        self.assertNotIn("note", result)
        self.assertEqual(self.call("read", session=self.b)["id"], other["id"])
        recovered = self.call("read", session=self.b, id=result["id"])
        self.assertEqual(recovered["note"], "담당자 미정")
        self.assertIsNone(recovered["ref"])
        self.assertEqual(self.call("read")["question"], "do_not_ask")

    def test_lost_waiting_response_preserves_the_decision_without_reissuing_it(self):
        first = self.create("검토", "미해결")
        self.crash("save", {"ref": first["ref"], "status": "waiting", "note": "담당자 결정 전"}, "cleanup")
        self.assertEqual(self.call("list")["pending"]["phase"], "applied")
        cleaned = self.recover(session=self.b)
        self.assertEqual(cleaned["status"], "applied")
        self.assertNotIn("question", cleaned)
        second = self.select(first["id"], session=self.b)
        self.assertEqual(second["note"], "담당자 결정 전")
        self.assertEqual(second["question"], "do_not_ask")
        self.assertNotIn("next", second)
        with self.assertRaises(Problem):
            self.call("save", ref=first["ref"], status="waiting")

    def test_edited_original_stops_uncommitted_split_and_cancel_keeps_the_edit(self):
        self.create("첫 작업", "A")
        with patch.object(journal, "_apply", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.create("다른 작업", "B", session=self.b)
        (self.folder / "active.md").write_bytes(b"manual")
        with self.assertRaises(Problem):
            self.recover()
        self.assertEqual(self.recover("cancel")["status"], "cancelled")
        self.assertEqual(self.call("read")["note"], "manual")
        self.assertFalse(list((self.folder / "tasks").glob("*")))
        self.assertIsNone(self.call("list", session=self.b)["current"])

    def test_failure_preparing_new_files_does_not_claim_an_incomplete_task(self):
        self.create("첫 작업", "기존 메모")
        with patch.object(Workspace, "reserve", side_effect=PermissionError), self.assertRaises(Problem):
            self.create("다른 작업", "작성 중")
        self.assertNotIn("pending", self.call("list"))
        self.assertEqual(self.call("read")["note"], "기존 메모")
        self.assertFalse(list((self.folder / "tasks").glob("*")))

        def added_during_reservation(store, name, *_):
            (store.folder / name).with_name("user.txt").write_bytes(b"user")
            raise PermissionError

        with patch.object(Workspace, "reserve", added_during_reservation), self.assertRaises(Problem):
            self.create("다른 작업", "새 메모")
        self.assertEqual([f.read_bytes() for f in (self.folder / "tasks").glob("*/user.txt")], [b"user"])

    def test_recovery_does_not_clear_a_pending_write_in_a_replaced_task_directory(self):
        self.create("이전 작업", "단계 보존", status="waiting")
        current = self.create("진행 중", "업데이트 전")
        folder = self.folder / "tasks" / current["id"]
        self.crash("save", {"ref": current["ref"], "note": "업데이트 후"}, "unplaced")
        moved = folder.rename(self.root / "original")
        folder.mkdir()
        foreign = folder / "active.md"
        foreign.write_bytes(b"unrelated")
        with self.assertRaises(Problem):
            self.recover("cancel")
        self.assertIn("pending", self.call("list"))
        self.assertEqual(foreign.read_bytes(), b"unrelated")
        folder.rename(self.root / "replacement")
        moved.rename(folder)
        self.assertEqual(self.recover("cancel")["status"], "cancelled")
        self.assertEqual(self.call("read")["note"], "업데이트 전")

    def test_cancel_does_not_discard_the_second_copy_when_a_held_original_is_missing(self):
        first = self.create("기존 작업", "보류 이유")
        self.crash("create", {"base": self.call("list")["base"], "title": "새 작업", "note": "조사"}, "index")
        original = next(self.folder.glob("active.md.*.old"))
        backup = original.rename(self.root / "saved")
        copied = self.folder / "tasks" / first["id"] / "active.md"
        with self.assertRaises(Problem):
            self.recover("cancel")
        self.assertIn("pending", self.call("list"))
        self.assertEqual(copied.read_text(encoding="utf-8"), "보류 이유")
        backup.rename(original)
        self.assertEqual(self.recover("cancel")["status"], "cancelled")
        self.assertEqual(self.call("read")["note"], "보류 이유")

    def test_edited_index_during_cancel_never_becomes_the_original_task_note(self):
        self.create("기존 작업", "원본")
        self.crash("create", {"base": self.call("list")["base"], "title": "새 작업", "note": "조사"}, "index")
        index = self.folder / "active.md"
        index.write_bytes(b"other edit")
        with self.assertRaises(Problem) as conflict:
            self.recover("cancel")
        self.assertEqual(conflict.exception.reason, "followup_restore_conflict")
        with self.assertRaises(Problem):
            self.call("read")
        self.assertEqual(index.read_bytes(), b"other edit")
        index.rename(index.with_name("team.md"))
        self.assertEqual(self.recover()["status"], "cancelled")
        self.assertEqual(self.call("read")["note"], "원본")
        self.assertEqual(index.with_name("team.md").read_bytes(), b"other edit")


def _interrupt(root, mode, at):
    from oneploom.harness import followup
    move = Workspace.move

    def stop_after_move(store, source, target, expected):
        move(store, source, target, expected)
        if ((at == "index" and target == "active.md" and source.endswith(".new"))
                or (at == "unplaced" and source.endswith("active.md") and target.endswith(".old"))
                or (at == "restore" and target == "active.md" and source.endswith(".old"))):
            os._exit(83)

    with patch.object(Workspace, "move", stop_after_move):
        if at == "cleanup":
            with patch.object(Workspace, "remove", side_effect=lambda *_: os._exit(83)):
                return followup.run(root, mode)
        return followup.run(root, mode)


if __name__ == "__main__":
    raise SystemExit(_interrupt(Path(sys.argv[1]), *sys.argv[2:]))
