"""실제 파일과 저장 기록으로 수정 전 사본의 수명과 승인 범위를 대조한다."""

from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.installation.edit_records import FileEditJournal
from oneploom.installation.editing import read_before_image
from oneploom.platforms.windows.files import protected_file
from oneploom.state import cleanup
from oneploom.updates import execution
from tests.test_cli import Terminal
from tests.updates.fixtures import EVIDENCE, UpdateFixture


@unittest.skipUnless(os.name == "nt", "Windows 해제 전후 사본과 실제 파일 관측")
class EditCleanupTests(UpdateFixture, unittest.TestCase):
    estimated_test_ms = 10_000

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(execution, "verify_host"))
        self.install()
        self.state = self.path.parent
        self.before, = self.state.glob("edit-*/before")
        self.original = self.before.read_bytes()

    def detach(self):
        plan = execution.inspect_detach(self.root)
        self.assertEqual(execution.execute_detach(self.root, "apply", plan.reference("apply"), EVIDENCE,
                                                  notify=lambda _: None), "applied")

    def invoke(self, *args, code=0, approval=None):
        request = {"plan_ref": approval["plan_ref"], "decision": "approved",
                   "evidence": {"channel": "agent", "response": "승인"}} if approval else {}
        output = io.StringIO()
        flags = ["--apply", "--input", "-"] if approval else []
        with redirect_stdout(output), patch("sys.stdin", io.StringIO(json.dumps(request))):
            result = main(["backup", "cleanup", "--edits", "--project", str(self.root), "--json", *args, *flags])
        self.assertEqual(result, code, output.getvalue())
        self.assertNotIn(str(self.root), output.getvalue())
        return json.loads(output.getvalue())

    def test_only_detached_installation_can_be_selected_even_without_a_hold(self):
        with self.tx(write=True) as db:
            released = db.execute("UPDATE resource_holds SET released_at='now',release_reason='test' "
                                  "WHERE artifact_id IS NOT NULL AND released_at IS NULL")
            self.assertEqual(released.rowcount, 1)
        self.assertEqual(self.invoke("--check")["status"], "empty")
        self.detach()
        self.install()
        plan = self.invoke("--check")
        self.assertEqual(plan["remaining_bytes"], len(self.original))
        self.assertEqual([self.state / item["path"] for item in plan["files"]], [self.before])
        unknown = self.before.with_name("notes")
        unknown.write_bytes(b"user")
        with redirect_stdout(Terminal()) as screen, patch("sys.stdin", Terminal("\n")):
            self.assertEqual(main(["backup", "cleanup", "--edits", "--project", str(self.root)]), 4)
            self.assertIn("Enter=취소", screen.getvalue())
        self.assertEqual(self.before.read_bytes(), self.original)
        self.assertEqual(self.invoke(approval=plan)["status"], "completed")
        self.assertFalse(self.before.exists())
        self.assertEqual(unknown.read_bytes(), b"user")
        self.assertEqual(self.invoke()["history"][0]["status"], "completed")
        self.detach()
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), self.original)

    def test_recheck_refuses_modified_busy_and_newly_protected_files(self):
        self.detach()
        plan = self.invoke("--check")
        self.before.write_bytes(b"changed")
        self.invoke(approval=plan, code=3)
        self.assertEqual(self.before.read_bytes(), b"changed")
        self.before.write_bytes(self.original)
        with protected_file(self.before):
            self.invoke(approval=plan, code=3)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO resource_holds(id,task_id,artifact_id,reason,created_at) "
                       "SELECT 'required',a.task_id,b.id,'other','now' FROM artifacts b "
                       "JOIN attempts a ON a.id=b.attempt_id WHERE b.role='before_image'")
        self.invoke(approval=plan, code=3)
        self.assertEqual(self.before.read_bytes(), self.original)
        with self.tx() as db:
            self.assertFalse(db.execute("SELECT 1 FROM cleanup_claims").fetchone())

    def test_terminal_approval_cannot_follow_files_into_a_replaced_state_directory(self):
        self.detach()

        def change_state(*args, **kwargs):
            previous = self.state.rename(self.state.with_name("old-state"))
            self.state.mkdir()
            for child in list(previous.iterdir()):
                child.rename(self.state / child.name)
            return "y", True

        with redirect_stdout(Terminal()), patch("sys.stdin", Terminal("y\n")), \
                patch("oneploom.commands.backup_cleanup.confirm", side_effect=change_state):
            self.assertEqual(main(["backup", "cleanup", "--edits", "--project", str(self.root)]), 3)
        self.assertEqual(self.before.read_bytes(), self.original)
        self.assertEqual(self.invoke("--check")["history"], [])

    def test_approval_reuse_after_interruption_records_absence(self):
        self.detach()
        plan = self.invoke("--check")
        with patch.object(cleanup, "observe", side_effect=KeyboardInterrupt):
            self.invoke(approval=plan, code=4)
        self.assertFalse(self.before.exists())
        self.assertEqual(self.invoke()["files"][0]["state"], "absent")
        self.assertEqual(self.invoke("--resume")["status"], "completed")
        self.assertFalse(self.before.parent.exists())
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT observation FROM cleanup_observations").fetchall(), [("absent",)])
            self.assertEqual(db.execute("SELECT count(*) FROM cleanup_decisions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts WHERE kind='cleanup'").fetchone()[0], 2)
        self.invoke("--resume", code=3)

    def test_claim_excludes_copy_even_before_removal_and_cancellation_stops_resume(self):
        self.detach()
        with self.tx() as db:
            attempt, change = db.execute("SELECT attempt_id,change_id FROM file_edits "
                                         "WHERE json_type(progress_json,'$.before')='object'").fetchone()
        journal = FileEditJournal(self.state, "connection-db", attempt, change)
        intent, progress, _ = journal.record()
        plan = self.invoke("--check")
        with patch.object(cleanup, "remove", side_effect=KeyboardInterrupt):
            self.invoke(approval=plan, code=4)
        with self.assertRaises(Problem) as caught:
            read_before_image(journal, intent, progress)
        self.assertEqual(caught.exception.reason, "edit_backup_retired")
        self.assertEqual(self.before.read_bytes(), self.original)
        self.before.write_bytes(b"new")
        self.invoke("--resume", code=3)
        self.assertEqual(self.invoke("--cancel")["status"], "cancelled")
        self.invoke("--resume", code=3)
        self.assertEqual(self.before.read_bytes(), b"new")
        self.assertEqual(self.invoke()["status"], "empty")
