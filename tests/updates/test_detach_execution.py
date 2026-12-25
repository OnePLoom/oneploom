from contextlib import contextmanager
import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.harness import bundle, installation
from oneploom.harness.activity import using_harness
from oneploom.updates import execution, removal
from oneploom.updates.comparison import DETACH, HANDLER, HOOKS
from oneploom.updates.records import Journal, read_pending
from .fixtures import DOCS, EVIDENCE, UpdateFixture


@unittest.skipUnless(os.name == "nt", "Windows 파일과 DB")
class DetachExecutionTests(UpdateFixture, unittest.TestCase):
    estimated_test_ms = 12_000

    def setUp(self):
        super().setUp()
        self.install(explainers=True)
        self.host = self.enterContext(patch.object(execution, "verify_host"))

    def run_action(self, action="apply", *, review=None):
        review = review or execution.inspect_detach(self.root)
        return execution.execute_detach(self.root, action, review.reference(action), EVIDENCE, notify=lambda _: None)

    def test_detach_preserves_user_changes_and_connection_until_explicit_reinstall(self):
        initial = self.mapping.read_bytes()
        plan = installation.prepare(self.root, git=True)
        installation.apply(self.root, plan.reference(), git=True, evidence=EVIDENCE)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_settings VALUES(1,1)")
        path = self.root / "AGENTS.md"
        example = "설정에는 password=${EXAMPLE_VAR} 형식을 사용한다.\r\n".encode()
        path.write_bytes(b"Team edit\r\n" + path.read_bytes() + example)
        self.assertEqual(self.run_action(), "applied")
        self.assertEqual(path.read_bytes(), b"Team edit\r\n# Team\r\n" + example)
        self.assertEqual(self.mapping.read_bytes(), initial)
        self.assertFalse(any((self.root / name).exists() for name in (*self.original, HOOKS, bundle.NOTICE)))
        self.assertIsNone(execution.inspect_detach(self.root))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT enabled FROM git_settings").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM harness_detachments").fetchone(), (2,))
            self.assertIsNone(db.execute("SELECT * FROM harness_images").fetchone())
        with self.assertRaisesRegex(Problem, "oneploom init"):
            installation.read_installation(self.root, starting=True)
        self.install()
        self.assertTrue(installation.read_installation(self.root).completed)
        self.assertEqual((self.root / bundle.NOTICE).read_bytes(), bundle.notice(None))
        self.assertEqual(path.read_bytes().count(bundle.BEGIN.encode()), 1)
        self.assertFalse(list(self.path.parent.glob("detach-*")))

    def test_retry_after_move_before_record_and_no_concurrent_update(self):
        real = removal.place_verified_file

        def stop(*args, **kwargs):
            real(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(removal, "place_verified_file", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.run_action()
        with self.assertRaisesRegex(Problem, "detach"):
            execution.inspect(self.root, self.release)
        with self.assertRaisesRegex(Problem, "detach"), using_harness(self.root):
            self.fail("진행 중에는 실행할 수 없습니다.")
        review = execution.inspect_detach(self.root)
        self.assertEqual(len(review.applied), 1)
        self.assertEqual(self.run_action("retry", review=review), "applied")
        self.assertFalse((self.root / HANDLER).exists())

    def test_restore_preserves_installed_files_and_rejects_new_occupant(self):
        before = {name: (self.root / name).read_bytes()
                  for name in (DOCS, HANDLER, "AGENTS.md", HOOKS, bundle.EXPLAINER, bundle.NOTICE)}
        move = removal.move

        def move_and_check_notice(root, journal, name, *, undo):
            move(root, journal, name, undo=undo)
            self.assertTrue((root / bundle.NOTICE).is_file())

        self.enterContext(patch.object(removal, "move", move_and_check_notice))
        self.host.side_effect = [None, Problem("host", "확인 실패", 3)]
        with self.assertRaisesRegex(Problem, "해제"):
            self.run_action()
        self.assertEqual((self.root / bundle.NOTICE).read_bytes(), before[bundle.NOTICE])
        self.host.side_effect = None
        path = self.root / DOCS
        path.write_bytes(b"User")
        with self.assertRaises(Problem):
            self.run_action("restore")
        self.assertEqual(path.read_bytes(), b"User")
        path.rename(self.base / "User.md")
        self.assertEqual(self.run_action("restore"), "restored")
        self.assertTrue(installation.read_installation(self.root).completed)
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in before})
        self.assertFalse(list(self.path.parent.glob("detach-*")))

    def test_stale_preview_cannot_apply(self):
        review = execution.inspect_detach(self.root)
        path = self.root / "AGENTS.md"
        path.write_bytes(path.read_bytes() + b"more\r\n")
        with self.assertRaises(Problem):
            self.run_action(review=review)
        self.assertIsNone(read_pending(self.path, operation=DETACH))
        self.assertTrue((self.root / DOCS).is_file())

    def test_team_skill_added_during_cleanup_keeps_notice_until_conflict_is_resolved(self):
        name = bundle.GIT_SKILLS["issue"]
        skill = self.root / name
        notice = self.root / bundle.NOTICE
        original = notice.read_bytes()
        record = Journal.event

        def add_team_skill(journal, event, **details):
            record(journal, event, **details)
            if event == "cleaning":
                skill.parent.mkdir(parents=True)
                skill.write_bytes(self.original[name])

        with patch.object(Journal, "event", add_team_skill), self.assertRaises(Problem) as stopped:
            self.run_action()
        self.assertEqual(stopped.exception.reason, "detach_conflict")
        self.assertIn(name, str(stopped.exception))
        self.assertEqual(skill.read_bytes(), self.original[name])
        self.assertEqual(notice.read_bytes(), original)
        with self.assertRaisesRegex(Problem, name):
            execution.inspect_detach(self.root)
        skill.rename(self.base / "team-skill.md")
        review = execution.inspect_detach(self.root)
        self.assertEqual(review.actions(), ("retry",))
        self.assertEqual(self.run_action("retry", review=review), "applied")
        self.assertFalse(notice.exists())
        self.assertEqual((self.base / "team-skill.md").read_bytes(), self.original[name])

    def test_link_created_after_cleanup_preparation_keeps_the_held_file(self):
        alias = self.base / "other.md"
        prepare = removal.prepared_file_removal
        held = []

        @contextmanager
        def link_before_removing(path, *, expected):
            with prepare(path, expected=expected) as remove:
                def remove_with_link():
                    if not held:
                        held.append(path)
                        os.link(path, alias)
                    remove()

                yield remove_with_link

        with patch.object(removal, "prepared_file_removal", link_before_removing), self.assertRaises(Problem) as caught:
            self.run_action()
        self.assertEqual(caught.exception.reason, "unsupported_file")
        self.assertTrue(held[0].samefile(alias))
        self.assertTrue(read_pending(self.path, operation=DETACH).cleaning)
        alias.unlink()
        review = execution.inspect_detach(self.root)
        self.assertEqual(review.actions(), ("retry",))
        self.assertEqual(self.run_action("retry", review=review), "applied")
        self.assertFalse(held[0].exists())

    def test_updated_project_and_stop_during_cleanup(self):
        updated = self.original[DOCS] + b"\nNew version\n"
        with self.distribution({DOCS: updated}):
            plan = execution.inspect(self.root, self.release)
            execution.execute(self.root, self.release, "apply", plan.reference("apply"), EVIDENCE, notify=lambda _: None)
        self.assertEqual((self.root / DOCS).read_bytes(), updated)
        cleanup = removal.cleanup

        def stop(*args, **kwargs):
            cleanup(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(removal, "cleanup", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.run_action()
        review = execution.inspect_detach(self.root)
        self.assertEqual(review.actions(), ("retry",))
        self.assertEqual(self.run_action("retry", review=review), "applied")
        with self.tx() as db:
            self.assertIsNone(installation.read_release(db))
        self.assertIsNone(execution.inspect_detach(self.root))
