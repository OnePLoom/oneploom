from contextlib import contextmanager, redirect_stdout
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.platforms.windows.files import protected_file
from .task_fixture import TaskFixture

from oneploom.followup.workspace import Workspace


@unittest.skipUnless(os.name == "nt", "Windows 프로젝트 복구")
class FollowupTests(TaskFixture, unittest.TestCase):
    def payload(self, mode):
        return self.event() if mode in ("pre-compact", "post-compact", "session-start") else {}

    def invoke(self, mode):
        return self.call(mode, **self.payload(mode))

    def command(self, mode, expected=0):
        payload = self.payload(mode)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.a, CODEX_SESSION_ID=self.a), \
                patch("sys.stdin", io.StringIO(json.dumps(payload) if payload else "")), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["followup", mode, "--project", str(self.root)]), expected)
        return json.loads(output.getvalue())

    def test_no_active_emits_no_context_and_does_not_create_work_records(self):
        before = self.files()
        with patch("oneploom.projects.exclusion.protected_state_exclusion") as protect:
            self.assertEqual(self.invoke("session-start"), {"continue": True})
            self.assertEqual(self.invoke("post-compact"), {"continue": True})
            self.assertEqual(self.invoke("pre-compact"), {"continue": True})
            protect.assert_not_called()
        self.assertEqual(self.files(), before)

    def test_unprotected_records_cannot_direct_file_reads(self):
        active = self.folder / "active.md"
        scope = self.folder / "scope.json"
        source = self.root / "source.txt"
        wiki = self.old / "rules.md"
        for path in (active, source, wiki):
            path.write_bytes(b"original")
        scope.write_text('{"code":["source.txt"],"wiki":["rules.md"]}')
        ignore = self.root / ".gitignore"
        ignore.write_bytes(b"")
        for cause in ("state_exclusion_required", "state_files_tracked"):
            if cause == "state_files_tracked":
                ignore.write_bytes(b"/.oneploom/\n")
                subprocess.run(["git", "-C", str(self.root), "add", "-f", "--", ".oneploom/followup/scope.json"],
                               check=True, capture_output=True)
            with self.subTest(cause=cause), patch.object(files, "checked_stream", wraps=files.checked_stream) as opened:
                self.assertIn(cause, self.command("pre-compact")["systemMessage"])
                self.assertEqual(self.command("mark", expected=3)["reason"], cause)
                self.assertEqual(self.command("status", expected=3)["reason"], cause)
                self.assertNotIn("active.md", json.dumps(self.command("session-start")))
                self.assertFalse({active, scope, source, wiki} & {call.args[2] for call in opened.call_args_list})
                self.assertCountEqual(self.folder.iterdir(), [active, scope])

    def test_invalid_scope_is_rejected_before_opening_even_the_first_target(self):
        self.create("목록 검증", "local")
        (self.folder / "scope.json").write_text('{"code":["first.txt"],"wiki":["../outside.md"]}')
        first = self.root / "first.txt"
        first.write_bytes(b"original")
        with patch.object(files, "_observe_file", wraps=files._observe_file) as read:
            self.assertIn("followup_scope_changed", self.command("pre-compact")["systemMessage"])
            self.assertNotIn(first, [call.args[0] for call in read.call_args_list])

    def test_failed_publication_preserves_the_previous_records_and_can_retry(self):
        active = self.folder / "active.md"
        self.create("상태 확인", "first")
        self.command("pre-compact")
        self.command("mark")
        active.write_bytes(b"second")
        unrelated = self.folder / "other.tmp"
        unrelated.write_bytes(b"untouched")
        before = {p: p.read_bytes() for p in self.folder.iterdir()}
        for target, operation in ((os, "fsync"), (Workspace, "move")):
            with self.subTest(operation=operation), patch.object(target, operation, side_effect=OSError):
                event = self.command("pre-compact")
                self.assertTrue(event["continue"])
                self.assertIn("followup_write_failed", event["systemMessage"])
                self.assertEqual(self.command("mark", expected=1)["reason"], "followup_write_failed")
                self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir()}, before)
                self.assertEqual(self.command("status")["status"], "stale")
        self.assertTrue(self.command("pre-compact")["continue"])
        self.assertEqual(self.command("mark"), {"status": "marked"})
        self.assertEqual(self.command("status")["status"], "current")
        self.assertCountEqual(self.folder.iterdir(), before)
        self.assertEqual(unrelated.read_bytes(), b"untouched")

    def test_another_edit_during_save_is_not_replaced(self):
        active = self.folder / "active.md"
        self.create("상태 확인", "first")
        self.command("mark")
        marker = self.folder / "marker.json"
        active.write_bytes(b"second")
        sync = os.fsync

        def edit_during_sync(fd):
            sync(fd)
            marker.write_bytes(b"other edit")

        with patch.object(os, "fsync", edit_during_sync):
            self.assertEqual(self.command("mark", expected=3)["reason"], "followup_changed")
        self.assertEqual(marker.read_bytes(), b"other edit")
        self.assertEqual(self.command("status")["status"], "stale")
        self.assertCountEqual(self.folder.iterdir(), [active, marker, self.folder / "scope.json"])

    def test_cleanup_preserves_a_staging_file_edited_after_it_was_closed(self):
        active = self.folder / "active.md"
        self.create("상태 확인", "first")
        self.command("mark")
        marker = self.folder / "marker.json"
        previous = marker.read_bytes()
        active.write_bytes(b"second")

        def changed(store, source, target, stamp):
            path = next(self.folder.glob("marker.json.*.new"))
            path.write_bytes(b"other edit")
            raise PermissionError

        with patch.object(Workspace, "move", changed):
            self.assertEqual(self.command("mark", expected=1)["reason"], "followup_write_failed")
        self.assertEqual(marker.read_bytes(), previous)
        self.assertEqual(next(self.folder.glob("marker.json.*.new")).read_bytes(), b"other edit")

    def test_no_success_is_printed_before_protection_finishes(self):
        self.create("목록 검증", "local")

        @contextmanager
        def interrupted(root):
            yield
            raise Problem("file_close_failed", "파일 보호를 종료하지 못했습니다.")

        for guard in ("oneploom.projects.exclusion.protected_state_exclusion", "oneploom.cli.using_harness"):
            with self.subTest(guard=guard), patch(guard, interrupted):
                self.assertEqual(self.command("status", expected=1)["reason"], "file_close_failed")
                self.assertIn("file_close_failed", self.command("pre-compact")["systemMessage"])

    def test_short_active_and_scope_recover_code_and_external_wiki_without_sending_bodies(self):
        active = self.folder / "active.md"
        self.create("진행", "# 목표\nPRIVATE_BODY_KEEP_LOCAL\n", scope={"code": ["source.py"], "wiki": ["rules.md"]})
        (self.root / "source.py").write_bytes(b"original")
        (self.old / "rules.md").write_bytes(b"wiki rule")
        self.assertEqual(self.invoke("mark"), {"status": "marked"})
        self.assertEqual(self.invoke("status"), {"status": "current"})
        start = self.invoke("session-start")
        self.assertNotIn("systemMessage", start)
        self.assertIn("oneploom-followup", start["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("PRIVATE_BODY_KEEP_LOCAL", json.dumps(start))
        self.assertEqual(self.invoke("pre-compact"), {"continue": True})
        self.assertFalse((self.folder / "precompact.json").exists())
        (self.old / "rules.md").write_bytes(b"new rule")
        self.assertEqual(self.invoke("status"), {"status": "stale", "changed": ["wiki:rules.md"]})
        result = self.invoke("pre-compact")
        self.assertTrue(result["continue"])
        snapshot = json.loads((self.folder / "precompact.json").read_bytes())
        observation, = snapshot["visits"].values()
        self.assertIn("wiki:rules.md", observation["observation"]["files"])
        self.assertEqual(self.invoke("post-compact"), {"continue": True})
        self.assertEqual(self.invoke("session-start"), start)
        self.assertEqual(active.read_text(encoding="utf-8"), "# 목표\nPRIVATE_BODY_KEEP_LOCAL\n")

    def test_locked_wiki_allows_reminders_but_cannot_confirm_recovery(self):
        self.create("WIKI 확인", "work", scope={"wiki": ["rules.md"]})
        rules = self.old / "rules.md"
        rules.write_bytes(b"original")
        self.invoke("mark")
        rules.write_bytes(b"edited")
        with protected_file(rules):
            for mode in ("post-compact", "session-start"):
                reminder = self.invoke(mode)
                self.assertTrue(reminder["continue"])
                self.assertEqual("hookSpecificOutput" in reminder, mode == "session-start")
            for mode in ("status", "mark"):
                with self.subTest(mode=mode):
                    self.assertEqual(self.command(mode, expected=1)["reason"], "file_busy")
            response = self.command("pre-compact")
            self.assertTrue(response["continue"])
            self.assertIn("file_busy", response["systemMessage"])
            self.assertNotIn("stopReason", response)
        self.assertFalse((self.folder / "precompact.json").exists())
        self.assertEqual(self.invoke("status"), {"status": "stale", "changed": ["wiki:rules.md"]})
        self.assertTrue(self.command("pre-compact")["continue"])
        snapshot = self.folder / "precompact.json"
        saved = snapshot.read_bytes()
        rules.write_bytes(b"later edit")
        with protected_file(rules):
            self.assertIn("file_busy", self.command("pre-compact")["systemMessage"])
        self.assertEqual(snapshot.read_bytes(), saved)
        self.assertEqual(self.command("status")["unchanged"], False)

    def test_unavailable_active_does_not_suggest_a_read_or_stop_a_turn(self):
        active = self.folder / "active.md"
        self.create("보호 확인", "local note")
        with protected_file(active):
            self.assertEqual(self.command("post-compact"), {"continue": True})
            for mode in ("session-start",):
                with self.subTest(mode=mode):
                    response = self.command(mode)
                    self.assertTrue(response["continue"])
                    self.assertIn("file_busy", response["systemMessage"])
                    self.assertNotIn("active.md", json.dumps(response))
                    self.assertEqual("hookSpecificOutput" in response, mode == "session-start")
        self.assertIn("oneploom-followup", self.command("session-start")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(active.read_bytes(), b"local note")

    def test_removed_and_changed_scope_is_not_validated_by_old_marker(self):
        self.create("범위 대조", "work", scope={"code": ["source.py"]})
        (self.root / "source.py").write_bytes(b"data")
        scope = self.folder / "scope.json"
        self.invoke("mark")
        (self.root / "source.py").unlink()
        self.assertEqual(self.invoke("status"), {"status": "stale", "changed": ["code:source.py"]})
        self.invoke("mark")
        scope.write_text('{"code":["../outside.txt"]}')
        with self.assertRaises(Problem) as caught:
            self.invoke("mark")
        self.assertEqual(caught.exception.reason, "followup_scope_changed")

    def test_user_edited_handler_is_executed_and_not_replaced(self):
        script = self.root / "oneploom/followup.py"
        changed = b'''def main(mode, root):
    if mode == "status":
        print('{"custom": true}')
    else:
        print('{"continue": false, "stopReason": "team"}')
    return 0
'''
        script.write_bytes(changed)
        self.assertEqual(self.invoke("status"), {"custom": True})
        self.assertEqual(self.command("pre-compact"), {"continue": False, "stopReason": "team"})
        self.assertEqual(script.read_bytes(), changed)

    def test_invalid_json_does_not_replace_snapshot_or_claim_marked(self):
        self.create("범위 대조", "work")
        (self.folder / "scope.json").write_bytes(b'{"code":[],"code":["source.py"]}')
        with self.assertRaises(Problem):
            self.invoke("mark")
        self.assertFalse((self.folder / "marker.json").exists())
