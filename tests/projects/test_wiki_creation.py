"""첫 WIKI 계획이 없던 위치와 실제로 만든 한 폴더에만 적용되는지 확인한다."""

import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects import connect
from oneploom.projects.loading import load_connection
from oneploom.projects.recovery import load_setup_review
from oneploom.state.database import inspect_database
from tests.projects.fixtures import ConnectRequestFixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 폴더와 상태 DB")
class WikiCreationTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        self.target = self.root / "새 문서"

    def prepare(self):
        return connect.prepare_request(self.root, self.target.name, initialize_local=True)

    def test_plan_and_cancellation_leave_destination_absent(self):
        plan = self.prepare()
        self.assertEqual(self.prepare(), plan)
        self.assertEqual(load_setup_review(self.root), (plan.state_path, plan.review))
        self.assertFalse(self.target.exists())
        self.apply(plan, "cancelled", {"channel": "terminal", "response": "n"})
        self.assertFalse(self.target.exists())
        self.assertFalse(self.path.exists())
        external = self.base / "공유 문서"
        selected = connect.prepare_request(self.root, str(external))
        self.assertEqual(self.apply(selected).wiki_root, external)
        self.assertEqual(list(external.iterdir()), [])
        note = external / "README.md"
        note.write_text("기존 문서", encoding="utf8")
        self.assertEqual(connect.resume_connection(self.root).wiki_root, external)
        self.assertEqual(note.read_text(encoding="utf8"), "기존 문서")
        self.assertFalse(self.target.exists())

    def test_new_occupant_is_not_accepted_even_when_empty(self):
        plan = self.prepare()
        self.target.mkdir()
        with self.assertRaises(Problem) as error:
            self.apply(plan)
        self.assertEqual(error.exception.reason, "connection_changed")
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertFalse(self.path.exists())
        self.apply(connect.read_pending_request(self.root), "cancelled", {"channel": "terminal", "response": "n"})
        self.assertEqual(self.apply(self.prepare()).wiki_root, self.target)

    def test_changed_parent_cannot_receive_new_directory(self):
        parent = self.root / "상위"
        parent.mkdir()
        plan = connect.prepare_request(self.root, "상위/문서", initialize_local=True)
        parent.rename(self.base / "원래 상위")
        parent.mkdir()
        with self.assertRaises(Problem) as error:
            self.apply(plan)
        self.assertEqual(error.exception.reason, "connection_changed")
        self.assertFalse((parent / "문서").exists())
        self.assertFalse(self.path.exists())

    def interrupt_after_creation(self):
        plan = self.prepare()
        with patch.object(connect, "apply_connection", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.apply(plan)
        self.assertTrue(self.target.is_dir())
        self.assertFalse(self.path.exists())
        return plan

    def test_creation_receipt_survives_interruption_and_handoff(self):
        plan = self.interrupt_after_creation()
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.target)
        self.assertEqual(self.apply(plan), load_connection(self.root))
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM wiki_creations").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM attempt_connections").fetchone(), (1,))
        self.target.rename(self.base / "이동")
        self.target.mkdir()
        self.assert_rejected("wiki_changed", lambda: connect.resume_connection(self.root))

    def test_new_documents_after_interruption_require_fresh_selection(self):
        self.interrupt_after_creation()
        note = self.target / "README.md"
        note.write_text("보존", encoding="utf8")
        self.assert_rejected("connection_changed", lambda: connect.resume_connection(self.root))
        self.apply(connect.read_pending_request(self.root), "cancelled", {"channel": "terminal", "response": "n"})
        self.assertEqual(self.apply(self.prepare()).wiki_root, self.target)
        self.assertEqual(note.read_text(encoding="utf8"), "보존")

    def test_missing_or_replaced_creation_is_not_recreated(self):
        self.interrupt_after_creation()
        self.target.rename(self.base / "다른 위치")
        self.assert_rejected("connection_changed", lambda: connect.resume_connection(self.root))
        self.assertFalse(self.target.exists())
        self.target.mkdir()
        self.assert_rejected("connection_changed", lambda: connect.resume_connection(self.root))

    def test_missing_parent_protected_paths_and_file_do_not_prepare_a_database(self):
        (self.root / "일반 파일").touch()
        for path, reason in (("상위/문서", "wiki_parent_missing"), (".git/docs", "invalid_wiki"),
                             (".oneploom/docs", "invalid_wiki"), ("일반 파일", "invalid_wiki")):
            with self.subTest(path=path):
                self.assert_rejected(reason, lambda: connect.prepare_request(self.root, path, initialize_local=True))
        self.assertEqual(list(self.local_data.iterdir()), [])

    def test_creation_before_receipt_is_not_accepted_as_a_known_folder(self):
        plan = self.prepare()
        with patch("oneploom.projects.folders.transaction", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.apply(plan)
        self.assertTrue(self.target.is_dir())
        self.assert_rejected("connection_changed", lambda: connect.resume_connection(self.root))
        self.assertFalse(self.path.exists())

    def test_permission_failure_preserves_approval_and_allows_retry(self):
        plan = self.prepare()
        with patch("oneploom.projects.folders.protected_directory",
                   side_effect=Problem("file_access_denied", "denied")), self.assertRaises(Problem) as error:
            self.apply(plan)
        self.assertEqual(error.exception.reason, "wiki_access_failed")
        self.assertFalse(self.target.exists())
        self.assertIsNone(connect.prepare_request(self.root, self.target.name))
        self.assertEqual(load_connection(self.root).wiki_root, self.target)
