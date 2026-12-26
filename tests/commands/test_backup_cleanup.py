"""실제 작업 사본의 복원 결과와 승인 이후의 변경을 대조한다."""

from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.platforms.windows.files import protected_file
from oneploom.state import cleanup
from oneploom.state.database import SCHEMA_VERSION, inspect_database, transaction
from tests.commands.backup_tasks import register_task
from tests.projects.fixtures import ConnectRequestFixture


@unittest.skipUnless(os.name == "nt", "Windows 실제 백업 정리와 재개")
class BackupCleanupTests(ConnectRequestFixture, unittest.TestCase):
    estimated_test_ms = 5_000

    def setUp(self):
        super().setUp()
        self.apply(self.initial())
        self.archives = self.path.parent / "backups"
        self.active = self.path.parent.parent / "followup/active.md"
        self.active.parent.mkdir(exist_ok=True)
        register_task(self.root, "previous")
        self.old = self.invoke("create")["id"]
        self.active.write_bytes(b"current")
        self.latest = self.invoke("create")["id"]
        self.target = self.archives / self.old

    def invoke(self, *args, code=0, data=None):
        output = io.StringIO()
        with redirect_stdout(output), patch("sys.stdin", io.StringIO(json.dumps(data))):
            actual = main(["backup", *args, "--project", str(self.root), "--json"])
        result = json.loads(output.getvalue())
        self.assertEqual(actual, code, result)
        self.assertNotIn(str(self.root), result["message"])
        return result

    def approve(self, plan, *, code=0, response="yes"):
        data = {"decision": "approved", "plan_ref": plan["plan_ref"],
                "evidence": {"channel": "agent", "response": response}}
        return self.invoke("cleanup", self.old, "--apply", "--input", "-", data=data, code=code)

    def test_review_and_explicit_cleanup_keep_the_verified_copy_and_working_files(self):
        before = self.path.read_bytes()
        plan = self.invoke("cleanup", self.old, "--check")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(plan["retained"]["id"], self.latest)
        self.assertTrue(plan["retained"]["verified"])
        self.assertEqual(plan["remaining_bytes"], sum(p.stat().st_size for p in self.target.rglob("*") if p.is_file()))
        self.assertEqual(self.approve(plan)["status"], "completed")
        self.assertFalse(self.target.exists())
        self.assertEqual(self.active.read_bytes(), b"current")
        self.assertEqual(self.invoke("verify")["id"], self.latest)
        self.assertEqual(self.invoke("verify", self.old, code=3)["reason"], "backup_not_found")
        self.assertEqual(self.invoke("list")["cleanup"], [{"id": self.old, "status": "completed"}])
        self.assertEqual(self.invoke("cleanup", self.old, "--resume", code=3)["reason"], "backup_retired")
        self.assertEqual(self.invoke("verify", self.invoke("create")["id"])["status"], "verified")

    def test_interruption_after_remove_before_observation_rechecks_actual_absence(self):
        files = {p.relative_to(self.target).as_posix() for p in self.target.rglob("*") if p.is_file()}
        plan = self.invoke("cleanup", self.old)
        with patch.object(cleanup, "observe", side_effect=KeyboardInterrupt):
            self.approve(plan, code=4)
        self.assertEqual(self.invoke("list")["cleanup"], [{"id": self.old, "status": "pending"}])
        self.invoke("verify", self.old, code=3)
        # B를 남기고 A를 정리하던 중 C를 만들더라도, 재개에 필요한 B를 지울 수 없다.
        newest = self.invoke("create")["id"]
        self.assertEqual(self.invoke("cleanup", self.latest, code=3)["reason"], "backup_in_use")
        self.invoke("cleanup", self.old, "--resume")
        self.assertFalse(self.target.exists())
        with inspect_database(self.path) as db:
            outcomes = dict(db.execute("SELECT observation,count(*) FROM cleanup_observations GROUP BY observation"))
            self.assertEqual(outcomes, {"removed": len(files) - 1, "absent": 1})
            self.assertEqual({row[0] for row in db.execute("SELECT item_id FROM cleanup_claims")}, files)
        self.assertEqual(self.invoke("cleanup", self.latest)["retained"]["id"], newest)

    def test_no_default_deletion_or_approval_for_another_selection(self):
        plan = self.invoke("cleanup", self.old)
        self.approve(plan, code=2, response="")
        self.approve(plan | {"plan_ref": "stale"}, code=3)
        self.assertEqual(self.invoke("cleanup", self.old, "--resume", code=3)["reason"], "cleanup_not_pending")
        self.assertEqual(self.invoke("cleanup", self.latest, code=3)["reason"], "backup_protected")
        before = self.path.read_bytes()
        for answer in ("\n", "N\n", ""):
            stream, output = io.StringIO(answer), io.StringIO()
            with patch("sys.stdin", stream), redirect_stdout(output), patch.object(stream, "isatty", return_value=True), \
                    patch.object(output, "isatty", return_value=True):
                code = main(["backup", "cleanup", self.old, "--project", str(self.root)])
            self.assertEqual(code, 4 if answer else 3, output.getvalue())
            self.assertIn("Enter=취소", output.getvalue())
            self.assertIn(self.latest, output.getvalue())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.invoke("verify", self.old)["id"], self.old)

    def test_changed_files_and_broken_survivor_do_not_consume_approval(self):
        plan = self.invoke("cleanup", self.old)
        note = self.target / "files/followup/active.md"
        other = self.target / "unknown.txt"
        other.write_bytes(b"not mine")
        self.assertEqual(self.approve(plan, code=3)["reason"], "cleanup_changed")
        self.assertEqual(other.read_bytes(), b"not mine")
        other.rename(self.base / "preserved.txt")
        note.rename(self.base / "saved.txt")
        note.write_bytes(b"previous")
        self.assertEqual(self.approve(plan, code=3)["reason"], "cleanup_changed")
        self.assertEqual(note.read_bytes(), b"previous")
        (self.archives / self.latest / "state.db").write_bytes(b"corrupt")
        self.assertEqual(self.invoke("cleanup", self.old, code=3)["reason"], "backup_survivor_failed")
        self.assertEqual(self.invoke("verify", self.old)["id"], self.old)

    def test_new_dependency_and_in_use_file_protect_the_whole_selection(self):
        plan = self.invoke("cleanup", self.old)
        with protected_file(self.target / "state.db"):
            self.approve(plan, code=3)
        with inspect_database(self.path) as db:
            db_id, = db.execute("SELECT db_id FROM metadata").fetchone()
        with transaction(self.path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("INSERT INTO resource_holds(id,task_id,backup_id,reason,created_at) "
                       "SELECT 'hold',task_id,id,'restore','now' FROM attempts WHERE id=?", (self.old,))
        self.assertEqual(self.approve(plan, code=3)["reason"], "backup_in_use")
        self.assertEqual(self.invoke("list")["cleanup"], [])
        self.assertEqual(self.invoke("verify", self.old)["id"], self.old)

    def test_reused_name_stops_resume_and_cancellation_prevents_later_removal(self):
        plan = self.invoke("cleanup", self.old)
        observed = cleanup.observe

        def interrupt_after_first(db, progress, name, result):
            if name == "state.db":
                raise KeyboardInterrupt
            observed(db, progress, name, result)

        with patch.object(cleanup, "observe", side_effect=interrupt_after_first):
            self.approve(plan, code=4)
        note = self.target / "files/followup/active.md"
        self.assertFalse(note.exists())
        note.write_bytes(b"new file")
        self.invoke("cleanup", self.old, "--resume", code=3)
        self.assertEqual(self.invoke("cleanup", self.old, "--cancel")["status"], "cancelled")
        self.invoke("cleanup", self.old, "--resume", code=3)
        self.assertEqual(self.invoke("list")["cleanup"][0]["status"], "cancelled")
        with inspect_database(self.path) as db:
            self.assertIsNone(db.execute("SELECT id FROM resource_holds WHERE backup_id=? AND released_at IS NULL",
                                         (self.latest,)).fetchone())
        self.assertEqual(note.read_bytes(), b"new file")
        self.assertTrue((self.target / "manifest.json").is_file())
