"""기존 파일 저장의 권한/백업/실제 중단과 재개를 Windows 파일 및 제품 DB로 검증한다."""

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from oneploom.errors import Problem
from oneploom.installation import editing
from oneploom.installation.edit_records import EditPhase, FileEditJournal, pending_copies
from oneploom.plans.models import DecisionRequest, PlanChange, PlanUnit, TaskPlan, VerificationPlan
from oneploom.plans.review import read_review, save_review
from oneploom.plans.store import prepare_plan
from oneploom.platforms.windows.files import observe_file, protected_file
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "Windows 기존 파일 저장")
class FileEditingTests(ConnectionFixture, unittest.TestCase):
    operation = "project.install"

    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf8")
        self.target = self.root / "AGENTS.md"
        self.original = "# 팀 규칙\r\n기존 내용을 보존합니다.\r\n".encode("utf8")
        self.content = self.original + "\nOnepLoom 문서 연결\n".encode("utf8")
        self.target.write_bytes(self.original)

    def prepare_edit(self, *, content=None, approved=True, path=None, role="requirements"):
        content = self.content if content is None else content
        identifier = str(uuid4())
        before = observe_file(self.target)
        target = {"project_id": "project-a", "project_root": str(self.root)}
        if self.operation == "wiki.reconstruct":
            target = self.wiki_target(self.wiki)
        task = TaskPlan(identifier, identifier + "-plan", target,
                        {"operation": self.operation}, "팀 문서 변경", {}, {})
        verification = VerificationPlan(identifier + "-checks", "파일 범위 시험", {}, {}, ())
        details = {"path": self.target.name if path is None else path, "before": asdict(before),
                   "after_sha256": hashlib.sha256(content).hexdigest(), "after_size": len(content)}
        if self.operation == "wiki.reconstruct" and role is not None:
            details["role"] = role
        change = PlanChange("instructions", 1, "modify", details)
        unit = PlanUnit("instructions", "required", "not_required", "not_required",
                        {"reason": "저장 서비스의 파일 결과만 검사하며 설치 완료를 확정하지 않음"}, (change,))
        with self.tx(write=True) as db:
            prepare_plan(db, task, revision=0, verification=verification, units=(unit,))
            review = read_review(db, [identifier], operation=self.operation)
            if approved:
                save_review(db, review, [DecisionRequest(identifier + "-decision", identifier, task.plan_id)],
                            decision="approved", evidence={"channel": "terminal", "response": "y"})
        self.review = review
        self.decision = identifier + "-decision"
        return FileEditJournal.start(self.path.parent, self.root, review,
                                     decision_id=self.decision, change_id="instructions")

    def run_child(self, journal, operation="apply", stop="partial", expected=None):
        payload = {"state_root": str(journal.state_root), "db_id": journal.db_id,
                   "attempt_id": journal.attempt_id, "change_id": journal.change_id,
                   "content": self.content.hex(), "target": str(self.target),
                   "operation": operation, "stop": stop, "expected": asdict(expected) if expected else None}
        script = r'''
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from oneploom.installation import editing
from oneploom.installation.edit_records import FileEditJournal, observation
v=json.loads(sys.argv[1])
j=FileEditJournal(Path(v['state_root']),v['db_id'],v['attempt_id'],v['change_id'])
write=editing._write_body
def interrupted(stream,path,body):
    if path == Path(v['target']):
        if v['stop'] == 'complete':
            write(stream,path,body)
        else:
            stream.seek(0); stream.write(body[:9]); stream.truncate(9); os.fsync(stream.fileno())
        os._exit(71)
    return write(stream,path,body)
with patch.object(editing,'_write_body',side_effect=interrupted):
    if v['operation']=='apply':
        editing.apply_file_edit(j,bytes.fromhex(v['content']))
    else:
        editing.restore_interrupted_edit(j,expected_current=observation(v['expected']))
'''
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, json.dumps(payload)],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
        self.assertEqual(result.returncode, 71, result.stderr)

    def test_store_preserves_object_uncommitted_body_ads_and_cleans_working_copy(self):
        from tests.platforms.windows.test_security import access_text
        ads = Path(str(self.target) + ":team-note")
        ads.write_bytes(b"preserve stream")
        before = observe_file(self.target)
        access = access_text(self.target)
        journal = self.prepare_edit()
        result = editing.apply_file_edit(journal, self.content)
        self.assertEqual((result["status"], result["cleanup"]), ("applied", "complete"))
        after = observe_file(self.target)
        self.assertEqual((before.identity, before.file_id), (after.identity, after.file_id))
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertEqual(ads.read_bytes(), b"preserve stream")
        self.assertEqual(access_text(self.target), access)
        _, progress, _ = journal.record()
        work = journal.state_root / progress["directory"]
        self.assertEqual((work / "before").read_bytes(), self.original)
        self.assertFalse((work / "after").exists())
        state = self.files()
        self.assertEqual(editing.apply_file_edit(journal, self.content), result)
        self.assertEqual(self.files(), state)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT observation FROM attempt_files WHERE attempt_id=?", (journal.attempt_id,)).fetchall(), [("matched",)])
            self.assertEqual(db.execute("SELECT count(*) FROM unit_outcomes").fetchone()[0], 0)

    def test_shorter_and_empty_content_truncates_without_replacing_file(self):
        for content in (b"short", b""):
            with self.subTest(content=content):
                journal = self.prepare_edit(content=content)
                identity = observe_file(self.target).identity
                self.assertEqual(editing.apply_file_edit(journal, content)["status"], "applied")
                self.assertEqual(self.target.read_bytes(), content)
                self.assertEqual(observe_file(self.target).identity, identity)

    def test_requires_current_approval_and_rejects_changed_candidate(self):
        with self.assertRaises(Problem) as caught:
            self.prepare_edit(approved=False)
        self.assertEqual(caught.exception.reason, "edit_not_approved")
        journal = self.prepare_edit()
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, b"different")
        self.assertEqual(caught.exception.reason, "edit_candidate_changed")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_changes_after_plan_and_after_completion_are_preserved(self):
        journal = self.prepare_edit()
        self.target.write_bytes(b"user change")
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_recovery_required")
        self.assertEqual(self.target.read_bytes(), b"user change")
        journal = self.prepare_edit()
        editing.apply_file_edit(journal, self.content)
        self.target.write_bytes(b"new user change")
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_result_changed")
        self.assertEqual(self.target.read_bytes(), b"new user change")

    def test_known_hard_link_is_rejected_and_alias_is_unchanged(self):
        journal = self.prepare_edit()
        alias = self.root / "other.md"
        os.link(self.target, alias)
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "unsupported_file")
        self.assertEqual(alias.read_bytes(), self.original)

    def test_write_failure_restores_original_on_same_open_file(self):
        journal = self.prepare_edit()
        write = editing._write_body
        failed = False
        def disk_full(stream, path, content):
            nonlocal failed
            if path == self.target and not failed:
                failed = True
                stream.seek(0)
                stream.write(b"partial")
                raise OSError("injected disk full")
            return write(stream, path, content)
        with (patch.object(editing, "_write_body", side_effect=disk_full),
              patch.object(editing, "prepared_file_removal", side_effect=Problem("file_busy", "busy")),
              self.assertRaises(Problem) as caught):
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "file_edit_restored")
        self.assertEqual(self.target.read_bytes(), self.original)
        intent, progress, result = journal.record()
        self.assertEqual(result["status"], "restored")
        self.assertEqual(progress["cleanup_reason"], "file_busy")
        with journal.transaction() as db:
            pending = pending_copies(db, intent["target"])
        self.assertEqual(editing.retry_copies(self.root, journal.db_id, pending), ())
        self.assertTrue(journal.record()[1]["after_removed"])
        self.assertEqual(journal.record()[2], result)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_process_interruption_preserves_backup_and_requires_review_of_partial_body(self):
        journal = self.prepare_edit()
        self.run_child(journal)
        self.assertNotEqual(self.target.read_bytes(), self.original)
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_recovery_required")
        result = editing.restore_interrupted_edit(journal, expected_current=observe_file(self.target))
        self.assertEqual((result["status"], result["cleanup"]), ("restored", "complete"))
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_completed_write_before_record_is_recognized_without_duplicate_files(self):
        journal = self.prepare_edit()
        self.run_child(journal, stop="complete")
        self.assertIsNone(journal.record()[2])
        self.assertEqual(editing.apply_file_edit(journal, self.content)["status"], "applied")
        self.assertEqual(len(list(journal.state_root.glob("edit-*"))), 1)
        self.assertEqual(FileEditJournal.start(self.path.parent, self.root, self.review,
                         decision_id=self.decision, change_id="instructions"), journal)

    def test_recovery_does_not_overwrite_change_since_confirmation(self):
        journal = self.prepare_edit()
        self.run_child(journal)
        checked = observe_file(self.target)
        self.target.write_bytes(b"user recovery")
        with self.assertRaises(Problem) as caught:
            editing.restore_interrupted_edit(journal, expected_current=checked)
        self.assertEqual(caught.exception.reason, "edit_recovery_changed")
        self.assertEqual(self.target.read_bytes(), b"user recovery")

    def test_interrupted_recovery_can_be_confirmed_and_completed(self):
        journal = self.prepare_edit()
        self.run_child(journal)
        self.run_child(journal, operation="restore", expected=observe_file(self.target))
        self.assertEqual(journal.record()[1]["phase"], EditPhase.RESTORING)
        result = editing.restore_interrupted_edit(journal, expected_current=observe_file(self.target))
        self.assertEqual(result["status"], "restored")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_changed_backup_prevents_recovery(self):
        journal = self.prepare_edit()
        self.run_child(journal)
        _, progress, _ = journal.record()
        (journal.state_root / progress["directory"] / "before").write_bytes(b"changed backup")
        before = self.target.read_bytes()
        with self.assertRaises(Problem) as caught:
            editing.restore_interrupted_edit(journal, expected_current=observe_file(self.target))
        self.assertEqual(caught.exception.reason, "edit_backup_changed")
        self.assertEqual(self.target.read_bytes(), before)

    def test_cleanup_failure_keeps_saved_result_and_retries_only_cleanup(self):
        journal = self.prepare_edit()
        with patch.object(editing, "prepared_file_removal", side_effect=Problem("file_busy", "busy")):
            result = editing.apply_file_edit(journal, self.content)
        self.assertEqual((result["status"], result["cleanup"]), ("applied", "pending"))
        identity = observe_file(self.target)
        result = editing.apply_file_edit(journal, self.content)
        self.assertEqual(result["cleanup"], "complete")
        self.assertEqual(observe_file(self.target), identity)

    def test_unknown_existing_work_directory_is_preserved(self):
        journal = self.prepare_edit()
        _, progress, _ = journal.record()
        work = journal.state_root / progress["directory"]
        work.mkdir()
        (work / "keep").write_bytes(b"user")
        with self.assertRaises(Problem):
            editing.apply_file_edit(journal, self.content)
        self.assertEqual((work / "keep").read_bytes(), b"user")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_intent_and_completed_result_cannot_be_rewritten(self):
        journal = self.prepare_edit()
        editing.apply_file_edit(journal, self.content)
        for column in ("intent_json", "result_json"):
            with self.subTest(column=column), self.assertRaises(Problem) as caught:
                with self.tx(write=True) as db:
                    db.execute(f"UPDATE file_edits SET {column}='{{}}' WHERE attempt_id=?", (journal.attempt_id,))
            self.assertEqual(caught.exception.reason, "state_constraint_failed")

    def test_cancelled_approval_blocks_previously_prepared_journal(self):
        journal = self.prepare_edit()
        with self.tx(write=True) as db:
            current = read_review(db, [self.review.plans[0].task_id], operation=self.operation)
            ref, = current.plans
            save_review(db, current, [DecisionRequest("cancelled", ref.task_id, ref.plan_id, ref.decision_id)],
                        decision="cancelled", evidence={"channel": "terminal", "response": "n"})
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_not_approved")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_invalid_target_paths_and_private_state_are_rejected(self):
        for path in ("../other.md", "C:/other.md", ".git/config", ".oneploom/state/state.db", "AGENTS.md:stream"):
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                self.prepare_edit(path=path)
            self.assertEqual(caught.exception.reason, "invalid_edit_target")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_replaced_target_with_same_content_is_not_reused(self):
        journal = self.prepare_edit()
        # 원래 파일을 보존하고 별개의 실제 파일에 같은 본문을 둔다.
        self.target.rename(self.root / "saved-original")
        self.target.write_bytes(self.original)
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_target_changed")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_busy_target_and_read_only_attribute_are_not_relaxed(self):
        journal = self.prepare_edit()
        with protected_file(self.target), self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "file_busy")
        import stat
        self.target.chmod(stat.S_IREAD)
        try:
            with self.assertRaises(Problem) as caught:
                editing.apply_file_edit(journal, self.content)
            self.assertEqual(caught.exception.reason, "file_access_denied")
            self.assertTrue(self.target.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
        finally:
            self.target.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_changed_working_copy_is_not_deleted_on_cleanup_retry(self):
        journal = self.prepare_edit()
        with patch.object(editing, "prepared_file_removal", side_effect=Problem("file_busy", "busy")):
            editing.apply_file_edit(journal, self.content)
        _, progress, _ = journal.record()
        path = journal.state_root / progress["directory"] / "after"
        path.write_bytes(b"user file")
        result = editing.apply_file_edit(journal, self.content)
        self.assertEqual(result["cleanup"], "pending")
        self.assertEqual(path.read_bytes(), b"user file")
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_database_failure_before_writing_keeps_original_and_reuses_copies(self):
        journal = self.prepare_edit()
        save = FileEditJournal.save
        def fail_before_write(instance, progress, **kwargs):
            if progress["phase"] == EditPhase.WRITING:
                raise Problem("state_write_failed", "injected DB commit failure")
            return save(instance, progress, **kwargs)
        with patch.object(FileEditJournal, "save", fail_before_write), self.assertRaises(Problem):
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(editing.apply_file_edit(journal, self.content)["status"], "applied")
        self.assertEqual(len(list(journal.state_root.glob("edit-*"))), 1)

    def test_cleanup_interruption_after_delete_does_not_recreate_working_copy(self):
        journal = self.prepare_edit()
        save = FileEditJournal.save
        def fail_cleanup_record(instance, progress, **kwargs):
            if progress.get("after_removed"):
                raise Problem("state_write_failed", "injected cleanup record failure")
            return save(instance, progress, **kwargs)
        with patch.object(FileEditJournal, "save", fail_cleanup_record):
            result = editing.apply_file_edit(journal, self.content)
        self.assertEqual((result["cleanup"], result["cleanup_reason"]), ("pending", "state_write_failed"))
        self.assertEqual(journal.record()[2]["status"], "applied")
        self.assertEqual(editing.apply_file_edit(journal, self.content)["cleanup"], "complete")
        _, progress, _ = journal.record()
        self.assertFalse((journal.state_root / progress["directory"] / "after").exists())

    def test_completed_observation_only_needs_read_access(self):
        journal = self.prepare_edit()
        editing.apply_file_edit(journal, self.content)
        import stat
        self.target.chmod(stat.S_IREAD)
        try:
            self.assertEqual(editing.apply_file_edit(journal, self.content)["status"], "applied")
        finally:
            self.target.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_link_during_write_restores_original_and_requires_safe_retry(self):
        journal = self.prepare_edit()
        alias = self.root / "late-link.md"
        writer = editing._write_body
        target = self.target
        # 쓰기 직전 검사 이후에 링크가 생기는 OS 경합을 주입한다.
        class LinkedWriter:
            def __init__(self, stream):
                self.stream = stream
            def __getattr__(self, name):
                return getattr(self.stream, name)
            def write(self, value):
                if not alias.exists():
                    os.link(target, alias)
                return self.stream.write(value)
        def with_alias(stream, path, body):
            wrapped = LinkedWriter(stream) if path == self.target else stream
            return writer(wrapped, path, body)
        with patch.object(editing, "_write_body", side_effect=with_alias), self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "file_link_restored")
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(alias.read_bytes(), self.original)
        self.assertIsNone(journal.record()[2])
        _, progress, _ = journal.record()
        self.assertEqual((journal.state_root / progress["directory"] / "before").read_bytes(), self.original)
        with self.assertRaises(Problem):
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(alias.read_bytes(), self.original)
        alias.unlink()
        self.assertEqual(editing.apply_file_edit(journal, self.content)["status"], "applied")
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_other_process_ownership_does_not_write_or_terminate_it(self):
        journal = self.prepare_edit()
        script = "from pathlib import Path; from oneploom.platforms.windows.ownership import directory_ownership; import sys\n" \
                 "with directory_ownership(Path(sys.argv[1])): print('ready',flush=True); sys.stdin.readline()"
        child = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            with self.assertRaises(Problem) as caught:
                editing.apply_file_edit(journal, self.content)
            self.assertEqual(caught.exception.reason, "state_busy")
            self.assertIsNone(child.poll())
        finally:
            child.communicate("\n", timeout=15)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(self.target.read_bytes(), self.original)
