"""실제 Windows 최초 DB의 재조회와 실행/인계 전 경계를 확인한다."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import read_review, save_review
from oneploom.projects.changes import apply_connection
from oneploom.projects.planning import prepare_initial_connection
from oneploom.projects.recovery import load_setup_review
from oneploom.state.database import SCHEMA_VERSION
from oneploom.state.setup import reserve_setup_record
from tests.platforms.windows.ownership_support import held_directory
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 최초 연결 기록 조회")
class SetupReviewTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # 기존 fixture DB는 보존하고 현재 프로젝트에는 운영 DB가 없는 상태를 만든다.
        self.path.rename(self.base / "preserved.db")
        self.data = self.base / "사용자 데이터"
        self.data.mkdir()
        override = patch("oneploom.state.setup.local_app_data", return_value=self.data)
        override.start()
        self.addCleanup(override.stop)
        with reserve_setup_record(self.root, "connect-task") as record:
            self.record = record
            self.path = record / "state.db"
            self.prepared = prepare_initial_connection(
                self.path, self.root, str(self.wiki), db_id="connection-db", task_id="connect-task",
                plan_id="connect-plan", verification_id="connect-checks")

    def load(self):
        return load_setup_review(self.root)

    def decide(self, ident, decision):
        with self.tx(write=True) as db:
            review = read_review(db, ["connect-task"], operation="wiki.connect")
            save_review(db, review, [DecisionRequest(ident, "connect-task", "connect-plan", review.plans[0].decision_id)],
                        decision=decision, evidence={"channel": "terminal", "response": "y" if decision == "approved" else "n"})

    def damage(self, sql, values=()):
        # 손상된 합성 DB만 준비한다. 제품이 제약/트리거를 해제하는 경로는 없다.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute(sql, values)

    def test_same_plan_is_read_without_creation_or_new_decision(self):
        before = self.files()
        index = (self.root / ".git/index").read_bytes() if (self.root / ".git/index").exists() else None
        for _ in range(2):
            self.assertEqual(self.load(), (self.path, self.prepared))
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".oneploom/state/state.db").exists())
        self.assertEqual((self.root / ".git/index").read_bytes() if (self.root / ".git/index").exists() else None, index)

    def test_decision_history_is_read_without_approving_or_reviving_it(self):
        for ident, decision in (("yes", "approved"), ("no", "cancelled")):
            with self.subTest(decision=decision):
                self.decide(ident, decision)
                before = self.files()
                _, review = self.load()
                self.assertEqual(review.scope_json, self.prepared.scope_json)
                self.assertEqual(review.plans[0].decision_id, ident)
                self.assertEqual(self.files(), before)

    def test_multiple_candidates_do_not_select_one_even_when_the_other_is_empty(self):
        (self.record.parent / "older-empty").mkdir()
        self.assert_rejected("setup_records_ambiguous", self.load)

    def test_moved_project_does_not_search_other_locations_or_create_a_record(self):
        moved = self.root.with_name("moved")
        self.root.rename(moved)
        self.root = moved
        self.assert_rejected("setup_record_not_found", self.load)

    def test_same_path_replacement_rejects_original_external_database(self):
        original = self.root.with_name("original")
        self.root.rename(original)
        shutil.copytree(original, self.root)
        self.assert_rejected("state_mismatch", self.load)

    def test_changed_database_project_id_cannot_reuse_the_original_plan(self):
        self.damage("UPDATE current_connection SET project_id='other-project'")
        self.assert_rejected("project_mismatch", self.load)

    def test_renamed_task_folder_cannot_select_the_task_inside_it(self):
        renamed = self.record.with_name("other-task")
        self.record.rename(renamed)
        self.record = renamed
        self.path = renamed / "state.db"
        self.assert_rejected("setup_task_mismatch", self.load)

    def test_project_database_takes_precedence_over_external_candidate(self):
        target = self.root / ".oneploom/state/state.db"
        target.write_bytes(b"PRIVATE_VALUE incomplete handoff")
        self.assert_rejected("setup_recovery_required", self.load)

    def test_orphaned_project_journal_is_not_an_absent_database(self):
        (self.root / ".oneploom/state/state.db-journal").write_bytes(b"keep")
        self.assert_rejected("state_recovery_required", self.load)

    def test_unrelated_project_json_does_not_redirect_setup_lookup(self):
        other = self.root / "project.json"
        self.write_json(other, {"project_id": "other-project", "wiki_path": str(self.old)})
        before = self.files()
        self.assertEqual(self.load(), (self.path, self.prepared))
        self.assertEqual(self.files(), before)

    def test_missing_database_is_preserved_as_an_incomplete_record(self):
        self.path.rename(self.record / "preserved.db")
        self.assert_rejected("state_not_found", self.load)

    def test_empty_and_broken_database_are_not_initialized(self):
        for content in (b"", b"PRIVATE_VALUE not a database"):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                before = self.files()
                with self.assertRaises(Problem) as error:
                    self.load()
                self.assertNotIn("PRIVATE_VALUE", str(error.exception))
                self.assertEqual(self.files(), before)

    def test_unsupported_format_is_not_converted(self):
        self.damage("DROP TRIGGER metadata_immutable")
        self.damage("UPDATE metadata SET schema_version=?", (SCHEMA_VERSION + 1,))
        self.assert_rejected("unsupported_state_version", self.load)

    def test_current_version_without_plan_details_does_not_return_a_review(self):
        self.damage("ALTER TABLE plans RENAME COLUMN details_json TO unavailable_details")
        self.assert_rejected("state_database_failed", self.load)

    def test_constraint_violation_is_rejected_even_if_integrity_reports_ok(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE current_connection SET revision=-1")
        before = self.files()
        with self.assertRaises(Problem) as caught:
            self.load()
        # SQLite 3.50.4의 mode=ro에서는 CHECK 위반이 integrity_check에 나오지
        # 않는다. 버전과 무관하게 구조 검사 또는 공통 값 검사에서 거부해야 한다.
        self.assertIn(caught.exception.reason, {"invalid_setup_state", "invalid_connection_state"})
        self.assertEqual(self.files(), before)

    def test_multiple_tasks_are_not_hidden_by_the_matching_folder_name(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO tasks(id,target_json,request_json,created_at) "
                       "VALUES('other-task','{}','{}','test')")
        self.assert_rejected("setup_task_mismatch", self.load)

    def test_existing_attempt_without_connection_effect_requires_recovery(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,command_json,state,reason,created_at) "
                       "VALUES('verify','connect-task','connect-checks','verify',1,'{}',?,'prepared','verify','test')",
                       (json.dumps({"argv": ["python", "-V"]}),))
        self.assert_rejected("setup_recovery_required", self.load)

    def test_foreign_key_damage_is_detected_in_addition_to_integrity_check(self):
        self.damage("DROP TRIGGER plans_preserve")
        self.damage("DELETE FROM plans WHERE id='connect-checks'")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertTrue(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assert_rejected("invalid_setup_state", self.load)

    def test_incomplete_plan_does_not_return_a_review(self):
        self.damage("UPDATE tasks SET current_verification_plan_id=NULL,revision=revision+1")
        self.assert_rejected("plan_not_ready", self.load)

    def test_task_target_is_checked_independently_of_current_connection(self):
        self.damage("DROP TRIGGER tasks_update")
        target = {"project_id": "other-project", "project_root": str(self.root)}
        self.damage("UPDATE tasks SET target_json=?", (json.dumps(target),))
        self.assert_rejected("project_mismatch", self.load)

    def test_non_connection_request_is_not_treated_as_wiki_connect(self):
        self.damage("DROP TRIGGER tasks_update")
        self.damage("UPDATE tasks SET request_json=?", (json.dumps({"operation": "other", "wiki_path": str(self.wiki)}),))
        self.assert_rejected("invalid_connection_plan", self.load)

    def test_changed_wiki_directory_requires_a_new_review(self):
        self.wiki.rename(self.wiki.with_name("original-wiki"))
        self.wiki.mkdir()
        self.assert_rejected("connection_changed", self.load)

    def test_document_edit_does_not_rewrite_or_invalidate_connection_review(self):
        self.mapping.write_text('{"note":"changed"}', encoding="utf8")
        before = self.files()
        self.assertEqual(self.load(), (self.path, self.prepared))
        self.assertEqual(self.files(), before)

    def test_missing_selected_wiki_is_not_recreated(self):
        self.wiki.rename(self.wiki.with_name("moved-wiki"))
        self.assert_rejected("wiki_not_found", self.load)

    def test_applied_connection_is_not_returned_as_an_unexecuted_first_plan(self):
        self.decide("yes", "approved")
        with self.tx(write=True) as db:
            apply_connection(db, self.root, self.prepared, decision_id="yes", attempt_id="apply")
        self.assert_rejected("setup_recovery_required", self.load)

    def test_prepared_handoff_is_not_treated_as_a_fresh_connection(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES('handoff','connect-task','connect-plan','handoff',1,'{}','prepared','handoff','test')")
            db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) "
                       "VALUES('handoff','prepared','{}','{}','{}',?)", ("a" * 64,))
        self.assert_rejected("handoff_pending", self.load)

    def test_other_process_owner_blocks_inspection_without_changing_files(self):
        with held_directory(self.root):
            self.assert_rejected("state_busy", self.load)

    def test_abandoned_owner_allows_reading_but_does_not_create_or_approve(self):
        @contextmanager
        def abandoned(root):
            yield True
        before = self.files()
        with patch("oneploom.projects.recovery.directory_ownership", side_effect=abandoned):
            self.assertEqual(self.load(), (self.path, self.prepared))
        self.assertEqual(self.files(), before)

    def test_read_error_or_interruption_releases_protection_and_preserves_files(self):
        for error in (OSError("injected"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                before = self.files()
                with patch("oneploom.projects.recovery.directory_identity", side_effect=error):
                    with self.assertRaises(type(error)):
                        self.load()
                self.assertEqual(self.files(), before)
                self.assertEqual(self.load(), (self.path, self.prepared))

    def test_database_is_read_only_and_cannot_be_replaced_during_inspection(self):
        original = read_review
        def inspect(db, *args, **kwargs):
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE current_connection SET revision=revision+1")
            with self.assertRaises(OSError):
                self.path.write_bytes(b"changed")
            with self.assertRaises(OSError):
                self.record.rename(self.record.with_name("replaced"))
            return original(db, *args, **kwargs)
        before = self.files()
        with patch("oneploom.projects.recovery.read_review", side_effect=inspect):
            self.assertEqual(self.load(), (self.path, self.prepared))
        self.assertEqual(self.files(), before)

    def test_fresh_process_reads_the_same_saved_plan(self):
        script = """
import sys
from pathlib import Path
from unittest.mock import patch
from oneploom.projects.recovery import load_setup_review
with patch('oneploom.state.setup.local_app_data',return_value=Path(sys.argv[2])):
    path,review=load_setup_review(Path(sys.argv[1]))
    print(review.sha256)
"""
        before = self.files()
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-W", "error", "-c", script,
                                 str(self.root), str(self.data)], cwd=Path(__file__).resolve().parents[2],
                                capture_output=True, text=True, encoding="utf8", check=True)
        self.assertEqual(result.stdout.strip(), self.prepared.sha256)
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
