import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from tests.harness.fixtures import prepare

from oneploom.harness import bundle, installation
from oneploom.installation import editing
from tests.projects.fixtures import ConnectRequestFixture


@unittest.skipUnless(os.name == "nt", "Windows 최초 설치의 실제 프로세스 중단")
class InstallationRecoveryTests(ConnectRequestFixture, unittest.TestCase):
    def crash(self, target="SKILL.md", phase="partial"):
        plan = prepare(self.root)
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "tests.harness.crash_worker",
                                 str(self.root), target, phase], capture_output=True,
                                cwd=Path(__file__).resolve().parents[2], timeout=60)
        self.assertEqual(result.returncode, 83, result.stdout + result.stderr)
        self.assertFalse(installation.read_installation(self.root).completed)
        return plan

    def test_partial_new_file_requires_current_confirmation_and_preserves_it_before_recovery(self):
        plan = self.crash()
        before = self.files()
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "edit_recovery_required")
        self.assertEqual(self.files(), before)
        recovery = installation.recovery_reference(self.root)
        partial = (self.root / recovery["path"]).read_bytes()
        installation.apply(self.root, plan.reference(), evidence=self.evidence, recovery=recovery)
        self.assertTrue(installation.read_installation(self.root).completed)
        with self.tx() as db:
            rows = [json.loads(row[0]) for row in db.execute("SELECT progress_json FROM file_edits")]
        saved = [r for p in rows for r in p.get("recoveries", [])]
        self.assertEqual(len(saved), 1)
        self.assertEqual(base64.b64decode(saved[0]["body"]), partial)
        self.assertEqual(saved[0]["evidence"], self.evidence)
        self.assertEqual((self.root / recovery["path"]).read_bytes(), bundle.assets()[recovery["path"].replace("\\", "/")])

    def test_new_user_edit_after_recovery_selection_is_never_overwritten(self):
        plan = self.crash()
        recovery = installation.recovery_reference(self.root)
        target = self.root / recovery["path"]
        target.write_bytes(b"new user edit")
        before = self.files()
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference(), evidence=self.evidence, recovery=recovery)
        self.assertEqual(caught.exception.reason, "edit_recovery_changed")
        self.assertEqual(self.files(), before)

    def test_empty_file_after_completed_write_needs_fresh_recovery_confirmation(self):
        plan = self.crash("LICENSE", phase="complete")
        target = self.root / bundle.NOTICE
        self.assertEqual(target.read_bytes(), bundle.notice(None))
        target.write_bytes(b"")
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "edit_recovery_required")
        self.assertEqual(target.read_bytes(), b"")
        recovery = installation.recovery_reference(self.root)
        installation.apply(self.root, plan.reference(), evidence=self.evidence, recovery=recovery)
        self.assertEqual(target.read_bytes(), bundle.notice(None))

    def test_existing_instructions_keep_original_and_interrupted_content(self):
        original = b"# Original team instructions\nKeep this policy\n"
        (self.root / "AGENTS.md").write_bytes(original)
        plan = self.crash("AGENTS.md")
        recovery = installation.recovery_reference(self.root)
        installation.apply(self.root, plan.reference(), evidence=self.evidence, recovery=recovery)
        self.assertTrue((self.root / "AGENTS.md").read_bytes().startswith(original))
        with self.tx() as db:
            rows = db.execute("SELECT path FROM artifacts WHERE role='before_image'").fetchall()
        self.assertIn(original, [(self.path.parent / r[0]).read_bytes() for r in rows])

    def resume_partial_copy(self, target):
        original = b"# Existing team instructions\nKeep the current rules.\n"
        agents = self.root / "AGENTS.md"
        agents.write_bytes(original)
        plan = self.crash(target)
        self.assertEqual(agents.read_bytes(), original)
        with self.tx() as db:
            progress = json.loads(db.execute("SELECT progress_json FROM file_edits WHERE change_id='AGENTS.md'").fetchone()[0])
        work = self.path.parent / progress["directory"]
        self.assertEqual((work / target).stat().st_size, 8)
        installation.apply(self.root, plan.reference())
        self.assertTrue(installation.read_installation(self.root).completed)
        self.assertTrue(agents.read_bytes().startswith(original))
        self.assertEqual((work / "before").read_bytes(), original)
        self.assertFalse((work / "after").exists())
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions WHERE plan_id=?",
                                        (plan.review.plans[0].plan_id,)).fetchone()[0], 1)

    def test_partial_before_copy_resumes_without_new_confirmation(self):
        self.resume_partial_copy("before")

    def test_partial_after_copy_resumes_without_new_confirmation(self):
        self.resume_partial_copy("after")

    def test_changed_partial_internal_copy_is_not_rewritten(self):
        original = b"# Existing team instructions\nKeep current rules.\n"
        agents = self.root / "AGENTS.md"
        agents.write_bytes(original)
        plan = self.crash("after")
        with self.tx() as db:
            progress = json.loads(db.execute("SELECT progress_json FROM file_edits WHERE change_id='AGENTS.md'").fetchone()[0])
        path = self.path.parent / progress["directory"] / "after"
        path.write_bytes(b"unrelated later edit")
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "edit_copy_changed")
        self.assertEqual(path.read_bytes(), b"unrelated later edit")
        self.assertEqual(agents.read_bytes(), original)
        self.assertFalse(installation.read_installation(self.root).completed)

    def test_replaced_partial_internal_copy_is_not_reused_even_with_same_content(self):
        original = b"# Existing team instructions\nKeep current rules.\n"
        agents = self.root / "AGENTS.md"
        agents.write_bytes(original)
        plan = self.crash("before")
        with self.tx() as db:
            progress = json.loads(db.execute("SELECT progress_json FROM file_edits WHERE change_id='AGENTS.md'").fetchone()[0])
        path = self.path.parent / progress["directory"] / "before"
        moved = path.with_name("retained-copy")
        path.rename(moved)
        path.write_bytes(moved.read_bytes())
        before = self.files()
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "edit_copy_changed")
        self.assertEqual(self.files(), before)
        self.assertEqual(agents.read_bytes(), original)

    def test_restored_write_failure_retries_with_a_new_attempt_and_same_approval(self):
        original = b"# Existing rules\n"
        (self.root / "AGENTS.md").write_bytes(original)
        plan = prepare(self.root)
        write = editing._write_body
        stopped = False

        def fail_once(stream, path, content):
            nonlocal stopped
            if path.name == "AGENTS.md" and not stopped:
                stopped = True
                stream.write(b"partial")
                stream.flush()
                raise OSError("temporary disk failure")
            return write(stream, path, content)

        with patch.object(editing, "_write_body", fail_once), self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(caught.exception.reason, "file_edit_restored")
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), original)
        installation.apply(self.root, plan.reference())
        self.assertTrue(installation.read_installation(self.root).completed)
        with self.tx() as db:
            outcomes = [json.loads(r[0])["status"] for r in db.execute("SELECT result_json FROM file_edits WHERE change_id='AGENTS.md'")]
            decisions = db.execute("SELECT count(*) FROM plan_decisions WHERE plan_id=?", (plan.review.plans[0].plan_id,)).fetchone()[0]
        self.assertCountEqual(outcomes, ["restored", "applied"])
        self.assertEqual(decisions, 1)

    def test_repeated_explicit_approval_after_completed_write_keeps_same_decision(self):
        plan = self.crash(phase="complete")
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertTrue(installation.read_installation(self.root).completed)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions WHERE plan_id=?", (plan.review.plans[0].plan_id,)).fetchone()[0], 1)

    def test_hard_link_to_interrupted_file_is_not_written_through(self):
        plan = self.crash()
        recovery = installation.recovery_reference(self.root)
        target = self.root / recovery["path"]
        alias = self.base / "other-name"
        os.link(target, alias)
        before = alias.read_bytes()
        with self.assertRaises(Problem):
            installation.apply(self.root, plan.reference(), evidence=self.evidence, recovery=recovery)
        self.assertEqual(alias.read_bytes(), before)
