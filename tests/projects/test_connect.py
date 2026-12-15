"""실제 작업 사본의 계획 준비부터 확인/저장/최초 인계와 재개까지 검사한다."""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import save_review
from oneploom.projects import connect
from oneploom.projects.loading import load_connection
from oneploom.state.database import inspect_database, transaction, SCHEMA_VERSION
from tests.projects.fixtures import ConnectRequestFixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 연결 요청 조합")
class ConnectRequestTests(ConnectRequestFixture, unittest.TestCase):
    def test_prepare_confirm_apply_and_repeat_preserves_old_selection_fields(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        self.assertEqual(self.apply(prepared).wiki_root, self.wiki)
        before = self.path.read_bytes()
        self.assertEqual(self.apply(prepared).wiki_root, self.wiki)
        self.assertEqual(self.path.read_bytes(), before)
        saved = load_connection(self.root)
        self.assertEqual(saved.codex_path, Path("C:/Programs/codex.exe"))

    def test_same_pending_plan_reuses_reference_without_more_writes(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        before = self.files()
        self.assertEqual(connect.prepare_request(self.root, str(self.wiki)), prepared)
        self.assertEqual(self.files(), before)

    def test_different_pending_plan_is_not_silently_replaced(self):
        connect.prepare_request(self.root, str(self.wiki))
        self.assert_rejected("connection_plan_pending", lambda: connect.prepare_request(self.root, str(self.old)))

    def test_cancel_preserves_current_connection_and_prevents_old_approval(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        self.assertIsNone(self.apply(prepared, "cancelled", {"channel": "terminal", "response": "n"}))
        before = self.files()
        with self.assertRaises(Problem):
            self.apply(prepared)
        self.assertEqual(self.files(), before)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_cancelled_plan_allows_new_plan_for_different_path(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        self.apply(prepared, "cancelled", {"channel": "terminal", "response": "n"})
        other = self.base / "another"
        other.mkdir()
        (other / "map.json").write_text('{}', encoding="utf8")
        next_plan = connect.prepare_request(self.root, str(other))
        self.assertEqual(self.apply(next_plan).wiki_root, other)

    def test_unchanged_connection_does_not_write_a_plan(self):
        before = self.files()
        self.assertIsNone(connect.prepare_request(self.root, str(self.old)))
        self.assertEqual(self.files(), before)

    def test_reference_does_not_authorize_opening_an_arbitrary_database(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        ref = prepared.reference() | {"state_root": str(self.base / "unrelated")}
        self.assert_rejected("plan_location_mismatch", lambda: connect.apply_request(self.root, ref, decision="approved", evidence=self.evidence))

    def test_tampered_hash_is_rejected_without_changes(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        ref = prepared.reference() | {"sha256": "0" * 64}
        self.assert_rejected("plan_changed", lambda: connect.apply_request(self.root, ref, decision="approved", evidence=self.evidence))

    def test_missing_state_requires_explicit_initial_confirmation(self):
        self.path.unlink()
        self.assert_rejected("local_setup_confirmation_required", lambda: connect.prepare_request(self.root, str(self.wiki)))

    def test_first_connection_copies_history_and_operates_from_project_only(self):
        prepared = self.initial()
        self.assertFalse(self.path.exists())
        self.assertTrue(prepared.state_path.exists())
        self.assertEqual(self.apply(prepared).wiki_root, self.wiki)
        self.assertTrue(prepared.state_path.exists())
        self.assertTrue(self.path.exists())
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM handoffs").fetchone(), ("active",))
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions").fetchone(), (1,))
        with patch.object(connect, "find_setup_records", side_effect=AssertionError("normal start must not scan setup")):
            self.assertEqual(connect.resume_connection(self.root).wiki_root, self.wiki)

    def test_cancel_first_connection_does_not_create_project_state(self):
        prepared = self.initial()
        self.apply(prepared, "cancelled", {"channel": "terminal", "response": "n"})
        self.assertFalse(self.path.exists())
        self.assertTrue(prepared.state_path.exists())

    def test_saved_approval_is_resumed_without_a_new_decision(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        with patch.object(connect, "_apply_saved", side_effect=RuntimeError("after decision")), self.assertRaises(RuntimeError):
            self.apply(prepared)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.wiki)
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions WHERE plan_id=?",
                                        (prepared.review.plans[0].plan_id,)).fetchone(), (1,))

    def test_first_handoff_interruption_resumes_with_same_confirmation(self):
        prepared = self.initial()
        with patch.object(connect, "handoff_state", side_effect=RuntimeError("before transfer")), self.assertRaises(RuntimeError):
            self.apply(prepared)
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(self.apply(prepared).wiki_root, self.wiki)
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions").fetchone(), (1,))

    def test_connection_change_after_initial_handoff_is_not_skipped(self):
        self.apply(self.initial())
        other = connect.prepare_request(self.root, str(self.old))
        self.assertEqual(self.apply(other).wiki_root, self.old)
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT revision FROM current_connection").fetchone(), (2,))

    def test_initial_input_error_does_not_leave_a_new_record(self):
        self.path.unlink()
        before = self.files()
        with self.assertRaises(Problem):
            connect.prepare_request(self.root, str(self.base / "missing"), initialize_local=True)
        self.assertEqual(self.files(), before)
        self.assertEqual(list(self.local_data.iterdir()), [])

    def test_no_approval_never_starts_initial_handoff(self):
        self.initial()
        self.assert_rejected("connection_not_approved", lambda: connect.resume_connection(self.root))

    def test_cancelled_first_plan_can_be_replaced_without_losing_history(self):
        first = self.initial()
        self.apply(first, "cancelled", {"channel": "terminal", "response": "n"})
        replacement = connect.prepare_request(self.root, str(self.old))
        self.assertEqual(replacement.state_path, first.state_path)
        self.assertEqual(self.apply(replacement).wiki_root, self.old)
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions").fetchone(), (2,))

    def test_reserved_empty_handoff_target_is_resumed_from_original_proof(self):
        first = self.initial()
        with patch("oneploom.state.handoff_execution.copy_to_reserved_database", side_effect=RuntimeError("before copy")), self.assertRaises(RuntimeError):
            self.apply(first)
        self.assertEqual(self.path.stat().st_size, 0)
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.wiki)

    def test_unrelated_empty_database_is_not_replaced_by_setup_record(self):
        first = self.initial()
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        self.assert_rejected("setup_recovery_required", lambda: connect.resume_connection(self.root))
        self.assertEqual(self.path.stat().st_size, 0)

    def test_reusing_plan_rechecks_the_actual_wiki_directory(self):
        connect.prepare_request(self.root, str(self.wiki))
        self.wiki.rename(self.wiki.with_name("original-wiki"))
        self.wiki.mkdir()
        self.assert_rejected("connection_changed", lambda: connect.prepare_request(self.root, str(self.wiki)))

    def test_start_preserves_valid_old_connection_while_new_plan_is_unapproved(self):
        connect.prepare_request(self.root, str(self.wiki))
        before = self.files()
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.old)
        self.assertEqual(self.files(), before)

    def test_new_path_request_first_finishes_previous_approved_request(self):
        first = connect.prepare_request(self.root, str(self.wiki))
        with patch.object(connect, "_apply_saved", side_effect=RuntimeError("after approval")), self.assertRaises(RuntimeError):
            self.apply(first)
        second = connect.prepare_request(self.root, str(self.old))
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(self.apply(second).wiki_root, self.old)

    def test_missing_old_wiki_does_not_block_reconnection(self):
        (self.old / "map.json").unlink()
        self.old.rmdir()
        plan = connect.prepare_request(self.root, str(self.wiki))
        self.assertEqual(self.apply(plan).wiki_root, self.wiki)
