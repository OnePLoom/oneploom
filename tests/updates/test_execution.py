from dataclasses import replace
import os
import shutil
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.harness import bundle, installation
from oneploom.harness.activity import using_harness
from oneploom.updates import execution
from oneploom.updates.records import read_pending
from .fixtures import DOCS, VERIFY, EVIDENCE, UpdateFixture


class ExecutionFixture(UpdateFixture):
    def setUp(self):
        super().setUp()
        self.host = self.enterContext(patch.object(execution, "verify_host"))
        self.reports = []

    def apply(self, action="apply", *, review=None):
        review = review or execution.inspect(self.root, self.release)
        return execution.execute(self.root, self.release, action, review.reference(action), EVIDENCE, notify=self.reports.append)


@unittest.skipUnless(os.name == "nt", "Windows 파일과 DB")
class UpdateNoticeTests(ExecutionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.notice = self.root / bundle.NOTICE
        self.notice.parent.mkdir()
        self.notice.write_bytes(bundle.notice(None))
        self.install()
        # 설치기가 고지를 만든 기록이 없고 현재 파일도 없는 사본이다.
        self.notice.unlink()

    def test_new_release_only_and_no_ownership_of_a_late_team_copy(self):
        current = replace(self.release, version=installation.__version__)
        self.assertFalse(execution.inspect(self.root, current).plan.after)
        review = execution.inspect(self.root, self.release)
        self.assertEqual(review.plan.after, {bundle.NOTICE: bundle.notice(None)})
        self.notice.write_bytes(bundle.notice(None))
        with self.assertRaises(Problem):
            self.apply(review=review)
        self.host.assert_not_called()
        self.assertEqual(self.apply(), "applied")
        self.assertNotIn(bundle.NOTICE, execution.inspect_detach(self.root).plan.after)

    def test_only_the_owned_file_can_be_restored_after_validation_failure(self):
        self.host.side_effect = [None, Problem("update_hook_review", "review", 3), None]
        with self.assertRaises(Problem):
            self.apply()
        self.assertIn(bundle.NOTICE, execution.inspect(self.root, self.release).applied)
        self.notice.write_bytes(b"later edit")
        with self.assertRaises(Problem):
            self.apply("restore")
        self.assertEqual(self.notice.read_bytes(), b"later edit")
        self.notice.write_bytes(bundle.notice(None))
        self.assertEqual(self.apply("restore"), "restored")
        self.assertFalse(self.notice.exists())
        self.assertIsNone(read_pending(self.path))

    def test_empty_file_requires_review_and_completed_write_does_not_repeat(self):
        with patch.object(execution, "write_verified", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply()
        with self.assertRaises(Problem) as caught:
            self.apply("retry")
        self.assertEqual(caught.exception.reason, "update_changed")
        self.assertEqual(self.notice.read_bytes(), b"")
        self.notice.rename(self.base / "held")
        write = execution.write_verified

        def interrupt(*args):
            write(*args)
            raise KeyboardInterrupt

        with patch.object(execution, "write_verified", interrupt), self.assertRaises(KeyboardInterrupt):
            self.apply("retry")
        self.assertEqual(self.notice.read_bytes(), bundle.notice(None))
        with patch.object(execution, "write_verified", side_effect=AssertionError("duplicate write")):
            self.assertEqual(self.apply("retry"), "applied")
            self.release = replace(self.release, version="1.1.0", wheel_sha256="b" * 64)
            self.assertEqual(self.apply(), "applied")
        review = execution.inspect_detach(self.root)
        self.assertIn(bundle.NOTICE, review.plan.after)
        execution.execute_detach(self.root, "apply", review.reference("apply"), EVIDENCE, notify=lambda _: None)
        self.assertFalse(self.notice.exists())
        self.assertEqual((self.base / "held").read_bytes(), b"")

    def test_restore_does_not_remove_a_later_truncation_even_without_a_completion_record(self):
        write = execution.write_verified

        def interrupt(*args):
            write(*args)
            raise KeyboardInterrupt

        with patch.object(execution, "write_verified", interrupt), self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assertEqual(self.notice.read_bytes(), bundle.notice(None))
        self.notice.write_bytes(b"")
        with self.assertRaises(Problem) as caught:
            self.apply("restore")
        self.assertEqual(caught.exception.reason, "update_changed")
        self.assertEqual(self.notice.read_bytes(), b"")
        self.notice.rename(self.base / "held")
        self.assertEqual(self.apply("restore"), "restored")
        self.assertFalse(self.notice.exists())
        self.assertEqual((self.base / "held").read_bytes(), b"")


@unittest.skipUnless(os.name == "nt", "Windows 파일과 DB")
class UpdateTests(ExecutionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.install(explainers=True)
        self.local = self.root / DOCS
        self.local.write_bytes(self.local.read_bytes().replace(b"\n---\n", b"\nteam: true\n---\n", 1))
        self.original_body = self.local.read_bytes()
        self.changed = {name: self.original[name] + b"\nUpdate\n" for name in (DOCS, VERIFY, bundle.EXPLAINER)}
        self.enterContext(self.distribution(self.changed))

    def test_two_updates_keep_user_edits_and_do_not_add_backups_or_reapply(self):
        instructions = self.root / "AGENTS.md"
        original = bundle.instructions()
        writing, _ = bundle.split_writing(original)
        edited = instructions.read_bytes().replace(writing + b"\r\n", b"")
        self.assertNotIn(writing, edited)
        instructions.write_bytes(edited)
        revised = original.replace(writing, writing + b" Updated.")
        self.enterContext(patch.object(bundle, "instructions", return_value=revised))
        self.assertEqual(self.apply(), "applied")
        self.assertEqual(self.local.read_bytes(), self.original_body + b"\nUpdate\n")
        self.assertFalse(execution.inspect(self.root, self.release).actions())
        self.release = replace(self.release, version="1.1.0", wheel_sha256="b" * 64)
        self.changed[DOCS] += b"\nSecond\n"
        self.apply()
        self.assertEqual(self.local.read_bytes(), self.original_body + b"\nUpdate\n\nSecond\n")
        self.assertEqual(instructions.read_bytes(), edited)
        with self.tx() as db:
            self.assertFalse(db.execute("SELECT * FROM harness_images").fetchall())
            self.assertNotIn("team: true", db.execute("SELECT source_json FROM harness_release").fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM harness_updates WHERE outcome='applied'").fetchone()[0], 2)

    def test_link_after_flush_preserves_local_edits_and_allows_retry(self):
        alias = self.base / "other.md"
        save, sync = execution.write_verified, os.fsync

        def link_once(fd):
            sync(fd)
            if not alias.exists():
                os.link(self.local, alias)

        def save_with_link(stream, path, content):
            if path != self.local:
                return save(stream, path, content)
            with patch.object(os, "fsync", link_once):
                return save(stream, path, content)

        with patch.object(execution, "write_verified", save_with_link), self.assertRaises(Problem) as caught:
            self.apply()
        self.assertEqual(caught.exception.reason, "file_link_restored")
        self.assertEqual(self.local.read_bytes(), self.original_body)
        self.assertEqual(alias.read_bytes(), self.original_body)
        self.assertIsNotNone(read_pending(self.path))
        alias.unlink()
        self.assertEqual(self.apply("retry"), "applied")
        self.assertEqual(self.local.read_bytes(), self.original_body + b"\nUpdate\n")

    def test_stale_confirmation_and_open_session_do_not_start_update(self):
        review = execution.inspect(self.root, self.release)
        with using_harness(self.root), using_harness(self.root):
            with self.assertRaises(Problem) as busy:
                self.apply(review=review)
        self.assertEqual(busy.exception.reason, "harness_in_use")
        self.local.write_bytes(self.original_body.replace(b"team: true", b"team: false"))
        with self.assertRaises(Problem) as stale:
            self.apply(review=review)
        self.assertEqual(stale.exception.reason, "update_review_changed")
        self.assertIsNone(read_pending(self.path))

    def test_copied_state_and_shared_file_do_not_extend_approval(self):
        review = execution.inspect(self.root, self.release)
        other = self.base / "copy"
        shutil.copytree(self.root, other)
        before = self.files()
        with self.assertRaises(Problem):
            execution.execute(other, self.release, "apply", review.reference("apply"), EVIDENCE,
                              notify=self.reports.append)
        self.assertEqual(self.files(), before)
        (other / "shared").hardlink_to(self.local)
        with self.assertRaises(Problem):
            self.apply(review=review)
        self.assertEqual((other / "shared").read_bytes(), self.original_body)
        self.assertIsNone(read_pending(self.path))
        self.host.assert_not_called()

    def test_release_with_unchanged_assets_only_advances_after_host_verification(self):
        self.changed.clear()
        review = execution.inspect(self.root, self.release)
        self.assertFalse(review.plan.after)
        with patch.object(execution, "write_verified", side_effect=AssertionError):
            self.assertEqual(self.apply(review=review), "applied")
        self.assertEqual(self.host.call_count, 2)
        self.assertFalse(execution.inspect(self.root, self.release).actions())
        self.assertEqual(self.local.read_bytes(), self.original_body)

    def test_updated_git_role_uses_project_release_and_respects_later_edits(self):
        git = installation.prepare(self.root, git=True)
        installation.apply(self.root, git.reference(), git=True, evidence=EVIDENCE)
        name = bundle.GIT_SKILLS["pr"]
        self.changed[name] = self.original[name] + b"\nProject release\n"
        self.apply()
        git = installation.read_installation(self.root, git=True)
        self.assertIn("pr", installation.available_git_skills(self.root, git))
        (self.root / name).write_bytes(self.changed[name] + b"\nTeam edit\n")
        self.assertNotIn("pr", installation.available_git_skills(self.root, git))

    def test_adding_newer_git_skills_does_not_skip_the_base_update_or_allow_downgrade(self):
        with patch.object(installation, "__version__", self.release.version):
            git = installation.prepare(self.root, git=True)
            installation.apply(self.root, git.reference(), git=True, evidence=EVIDENCE)
        before = self.files()
        with self.assertRaises(Problem) as older:
            execution.inspect(self.root, replace(self.release, version="1.0.0.dev0"))
        self.assertEqual(older.exception.reason, "update_older_release")
        role = bundle.GIT_SKILLS["pr"]
        self.changed[role] = self.original[role] + b"\nOther source\n"
        with self.assertRaises(Problem) as other:
            execution.inspect(self.root, self.release)
        self.assertEqual(other.exception.reason, "update_source_mismatch")
        del self.changed[role]
        review = execution.inspect(self.root, self.release)
        self.assertEqual(review.actions(), ("apply",))
        self.assertEqual(set(review.plan.after), set(self.changed))
        self.assertEqual(self.files(), before)
        self.assertEqual(self.apply(review=review), "applied")
        self.assertFalse(execution.inspect(self.root, self.release).actions())
        self.assertEqual((self.root / role).read_bytes(), self.original[role])

    def test_older_extension_added_after_update_can_catch_up_independently(self):
        self.assertEqual(self.apply(), "applied")
        git = installation.prepare(self.root, git=True)
        installation.apply(self.root, git.reference(), git=True, evidence=EVIDENCE)
        role = bundle.GIT_SKILLS["issue"]
        self.changed[role] = self.original[role] + b"\nNew version\n"
        review = execution.inspect(self.root, self.release)
        self.assertEqual(review.actions(), ("apply",))
        self.assertEqual(set(review.plan.after), {role})
        self.assertEqual(self.apply(review=review), "applied")
        self.assertEqual((self.root / role).read_bytes(), self.changed[role])
        self.assertFalse(execution.inspect(self.root, self.release).actions())

    def test_failed_unit_undo_and_retry(self):
        write = execution.write_verified

        def fail(stream, path, data):
            if path == self.root / VERIFY and data == self.changed[VERIFY]:
                stream.seek(0)
                stream.write(b"partial")
                raise OSError
            return write(stream, path, data)

        with patch.object(execution, "write_verified", fail), self.assertRaises(Problem):
            self.apply()
        self.assertEqual(self.local.read_bytes(), self.original_body)
        self.assertEqual((self.root / VERIFY).read_bytes(), self.original[VERIFY])
        self.assertEqual((self.root / bundle.EXPLAINER).read_bytes(), self.original[bundle.EXPLAINER])
        self.assertEqual(len(self.reports), 2)
        with self.assertRaises(Problem) as pending, using_harness(self.root):
            self.fail("pending")
        self.assertEqual(pending.exception.reason, "harness_update_pending")
        self.assertEqual(self.apply("retry"), "applied")

    def test_independent_unit_is_kept_until_previous_configuration_is_requested(self):
        previous = execution.inspect(self.root, self.release)
        write = execution.write_verified

        def fail(stream, path, data):
            if path == self.root / bundle.EXPLAINER and data == self.changed[bundle.EXPLAINER]:
                raise OSError
            return write(stream, path, data)

        with patch.object(execution, "write_verified", fail), self.assertRaises(Problem):
            self.apply()
        self.assertEqual(self.local.read_bytes(), self.original_body + b"\nUpdate\n")
        self.assertEqual(execution.inspect(self.root, self.release).applied, {DOCS, VERIFY})
        with patch.object(execution, "write_verified", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply("restore")
        self.assertEqual(execution.inspect(self.root, self.release).actions(), ("restore",))
        self.assertEqual(self.apply("restore"), "restored")
        self.assertEqual(self.local.read_bytes(), self.original_body)
        with self.assertRaises(Problem):
            self.apply(review=previous)
        with self.tx() as db:
            self.assertFalse(db.execute("SELECT * FROM harness_release").fetchall())
            self.assertFalse(db.execute("SELECT * FROM harness_images").fetchall())

    def test_stop_after_write_and_unrelated_edit_never_overwrites_the_edit(self):
        write = execution.write_verified

        def stop(*args):
            write(*args)
            raise KeyboardInterrupt

        with patch.object(execution, "write_verified", stop), self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assertEqual(execution.inspect(self.root, self.release).applied, {DOCS})
        self.local.write_bytes(b"later edit")
        with self.assertRaises(Problem) as blocked:
            self.apply("restore")
        self.assertEqual(blocked.exception.reason, "update_changed")
        self.assertEqual(self.local.read_bytes(), b"later edit")
        self.assertIsNotNone(read_pending(self.path))

    def test_incomplete_activation_does_not_advance_release_or_repeat_writes(self):
        self.host.side_effect = [None, Problem("update_hook_review", "review", 3), None]
        with self.assertRaises(Problem):
            self.apply()
        with self.tx() as db:
            self.assertFalse(db.execute("SELECT * FROM harness_release").fetchall())
        with patch.object(execution, "write_verified", side_effect=AssertionError):
            self.assertEqual(self.apply("retry"), "applied")
