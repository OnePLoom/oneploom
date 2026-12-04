"""제품 DB의 연결 적용, 중단과 재전달을 실제 Windows 작업 사본에서 확인한다."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
import unittest

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import save_review
from oneploom.projects.changes import apply_connection
from oneploom.projects.store import read_settings
from oneploom.state.database import SCHEMA_VERSION, transaction
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 연결 적용과 재전달")
class ConnectionChangesTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.prepared = self.prepare()

    def approve(self, *, ident="approved", decision="approved"):
        review = self.review()
        with self.tx(write=True) as db:
            save_review(db, review, [DecisionRequest(ident, "connect-task", "connect-plan", review.plans[0].decision_id)],
                        decision=decision, evidence={"channel": "terminal", "response": "y" if decision == "approved" else "n"})

    def apply(self, *, review=None, decision_id="approved", attempt_id="apply-a", root=None):
        with self.tx(write=True) as db:
            apply_connection(db, self.root if root is None else root, self.prepared if review is None else review,
                             decision_id=decision_id, attempt_id=attempt_id)

    def current(self):
        with self.tx() as db:
            return read_settings(db, project_id="project-a", root=self.root)

    def assessment(self, db):
        # 관계 무결성 시험의 합성 자료 참조다. 실제 검사 성공으로 사용하지 않는다.
        db.execute("INSERT INTO artifacts(id,plan_id,attempt_id,role,root,path,sha256) "
                   "VALUES('assessment','connect-plan','apply-a','assessment','state','assessment.json',?)", ("a" * 64,))

    def test_current_value_and_attempt_observation_commit_together_without_file_effects(self):
        self.approve()
        before = self.files()
        self.apply()
        with self.tx() as db:
            current = read_settings(db, project_id="project-a", root=self.root)
            self.assertEqual(current.revision, 4)
            self.assertEqual(current.values["wiki_path"], str(self.wiki))
            self.assertEqual(current.values["launch"], {"args": self.args, "context": "a" * 64})
            self.assertEqual(current.values["codex_path"], "C:/Programs/codex.exe")
            record = db.execute("SELECT before_revision,after_revision,before_json,after_json FROM attempt_connections").fetchone()
            self.assertEqual(record[:2], (3, 4))
            self.assertEqual(json.loads(record[2])["wiki_path"], str(self.old))
            self.assertEqual(json.loads(record[3]), current.values)
            self.assertEqual(db.execute("SELECT kind,state,exit_code,command_json,revision FROM attempts").fetchone(),
                             ("apply", "ended", None, None, 1))
            for table in ("attempt_files", "results", "unit_outcomes"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        after = self.files()
        self.assertEqual(before.keys(), after.keys())
        self.assertEqual([p for p in before if before[p] != after[p]], [str(self.path.relative_to(self.base))])

    def test_no_approval_and_cancelled_or_replaced_approval_cannot_apply(self):
        self.assert_rejected("connection_not_approved", self.apply)
        self.approve()
        self.approve(ident="cancelled", decision="cancelled")
        self.assert_rejected("connection_not_approved", self.apply)
        self.approve(ident="approved-again")
        self.assert_rejected("connection_not_approved", self.apply)
        self.apply(decision_id="approved-again")

    def test_another_process_cancels_before_apply(self):
        self.approve()
        source = Path(__file__).resolve().parents[2]
        script = """
import sys
from pathlib import Path
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import read_review, save_review
from oneploom.state.database import SCHEMA_VERSION, transaction
with transaction(Path(sys.argv[1]),db_id='connection-db',schema_version=SCHEMA_VERSION,write=True) as db:
    review=read_review(db,['connect-task'],operation='wiki.connect')
    save_review(db,review,[DecisionRequest('other-cancel','connect-task','connect-plan',review.plans[0].decision_id)],
                decision='cancelled',evidence={'channel':'terminal','response':'n'})
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], cwd=source, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_rejected("connection_not_approved", self.apply)

    def test_old_revision_or_changed_values_without_revision_cannot_overwrite(self):
        self.approve()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET revision=4")
        self.assert_rejected("connection_changed", self.apply)
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET revision=3,codex_path='D:/other/codex.exe'")
        self.assert_rejected("connection_changed", self.apply)

    def test_changed_map_content_and_same_content_replacement_are_rejected(self):
        self.approve()
        original = self.mapping.read_bytes()
        self.mapping.write_text("changed", encoding="utf8")
        self.assert_rejected("connection_changed", self.apply)
        self.mapping.rename(self.wiki / "old-map.json")
        self.mapping.write_bytes(original)
        self.assert_rejected("connection_changed", self.apply)

    def test_changed_shared_config_or_invalid_discovery_settings_are_rejected(self):
        self.approve()
        self.write_json(self.config, self.shared | {"wiki": {"path": None, "map": "new.json"}})
        self.assert_rejected("connection_changed", self.apply)
        self.write_json(self.config, self.shared)
        self.write_json(self.root / ".oneploom/local.json", {"project_id": "project-a", "project_root": str(self.root), "module_path": "oneploom", "wiki_path": str(self.wiki)})
        self.assert_rejected("invalid_config", self.apply)

    def test_missing_wiki_preserves_old_values_and_history(self):
        self.approve()
        self.wiki.rename(self.base / "moved")
        self.assert_rejected("wiki_not_found", self.apply)

    def test_different_scope_and_project_or_invalid_input_are_rejected(self):
        self.approve()
        for review in (replace(self.prepared, db_id="another"), replace(self.prepared, scope_json="{}")):
            self.assert_rejected("plan_changed", lambda: self.apply(review=review))
        self.assert_rejected("project_mismatch", lambda: self.apply(root=self.base))
        for value in (None, "", "PRIVATE_VALUE\n"):
            self.assert_rejected("invalid_connection_request", lambda: self.apply(attempt_id=value))
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                apply_connection(db, self.root, self.prepared, decision_id="approved", attempt_id="apply-a")
            self.assertEqual(caught.exception.reason, "state_transaction_required")

    def test_completed_delivery_is_byte_preserving_even_after_a_later_change_and_cancellation(self):
        self.approve()
        self.apply()
        before = self.files()
        self.apply()
        self.assertEqual(self.files(), before)
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path='D:/later',revision=5")
        self.approve(ident="cancel-after", decision="cancelled")
        before = self.files()
        self.apply()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.current().values["wiki_path"], "D:/later")

    def test_different_attempt_does_not_repeat_already_applied_plan(self):
        self.approve()
        self.apply()
        self.assert_rejected("connection_changed", lambda: self.apply(attempt_id="apply-b"))
        # 현재값이 옛값과 우연히 같더라도 새 ID로 같은 계획을 다시 적용하지 않는다.
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?,revision=3", (str(self.old),))
        self.assert_rejected("connection_already_applied", lambda: self.apply(attempt_id="apply-b"))

    def test_attempt_id_cannot_be_reused_with_another_confirmation(self):
        self.approve()
        self.apply()
        self.assert_rejected("connection_attempt_conflict", lambda: self.apply(decision_id="different"))

    def test_unfinished_attempt_is_not_assumed_dead(self):
        self.approve()
        with self.tx(write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,sequence,input_json,state,reason,created_at) "
                       "VALUES('earlier','connect-task','connect-plan','apply','connection',1,'{}','prepared','earlier','now')")
        self.assert_rejected("connection_attempt_unfinished", self.apply)

    def test_interrupt_after_update_rolls_back_current_and_every_new_record(self):
        self.approve()
        before = self.files()
        with self.assertRaises(KeyboardInterrupt):
            with self.tx(write=True) as db:
                apply_connection(db, self.root, self.prepared, decision_id="approved", attempt_id="apply-a")
                raise KeyboardInterrupt
        self.assertEqual(self.files(), before)
        self.apply()
        self.assertEqual(self.current().revision, 4)

    def test_failed_observation_rolls_back_the_preceding_current_update(self):
        self.approve()
        with self.tx(write=True) as db:
            db.execute("CREATE TRIGGER injected_failure BEFORE INSERT ON attempt_connections BEGIN "
                       "SELECT RAISE(ABORT,'injected'); END")
        self.assert_rejected("state_constraint_failed", self.apply)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone(), (0,))
        self.assertEqual(self.current().revision, 3)

    def test_lost_reply_after_commit_is_resolved_by_same_attempt(self):
        self.approve()
        class LostReply(Exception):
            pass
        with self.assertRaises(LostReply):
            self.apply()
            raise LostReply
        before = self.files()
        self.apply()
        self.assertEqual(self.files(), before)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempt_connections").fetchone(), (1,))

    def test_abrupt_process_exit_before_and_after_commit_preserves_atomic_result(self):
        self.approve()
        script = """
import os, sys
from pathlib import Path
from oneploom.plans.review import read_review
from oneploom.projects.changes import apply_connection
from oneploom.state.database import SCHEMA_VERSION, transaction
root=Path(sys.argv[1])
with transaction(root/'.oneploom/state/state.db',db_id='connection-db',schema_version=SCHEMA_VERSION,write=True) as db:
    review=read_review(db,['connect-task'],operation='wiki.connect')
    apply_connection(db,root,review,decision_id='approved',attempt_id='apply-a')
    if sys.argv[2]=='before': os._exit(61)
os._exit(62)
"""
        for phase, exit_code, expected_revision, count in (("before", 61, 3, 0), ("after", 62, 4, 1)):
            with self.subTest(phase=phase):
                result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root), phase],
                                        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                # journal 복구가 필요하면 기존 쓰기 연결에서 처리하고 journal을 수동 삭제하지 않는다.
                with self.tx(write=True) as db:
                    self.assertEqual(db.execute("SELECT revision FROM current_connection").fetchone(), (expected_revision,))
                    self.assertEqual(db.execute("SELECT count(*) FROM attempt_connections").fetchone(), (count,))
                    self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone(), (count,))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        before = self.files()
        self.apply()
        self.assertEqual(self.files(), before)

    def test_database_observation_does_not_satisfy_missing_verification(self):
        self.approve()
        self.apply()
        with self.tx(write=True) as db:
            self.assessment(db)
            with self.assertRaises(sqlite3.IntegrityError) as caught:
                db.execute("INSERT INTO unit_outcomes VALUES('apply-a','completed','assessment','now')")
            self.assertIn("필수 검사", str(caught.exception))
            self.assertEqual(db.execute("SELECT count(*) FROM unit_outcomes").fetchone(), (0,))

    def test_observation_is_immutable_and_cannot_be_removed(self):
        self.approve()
        self.apply()
        for statement in ("UPDATE attempt_connections SET after_revision=5", "DELETE FROM attempt_connections"):
            with self.subTest(statement=statement), self.tx(write=True) as db:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement)

    def test_unsupported_database_or_requested_format_is_rejected(self):
        unsupported = self.base / "unsupported.db"
        with closing(sqlite3.connect(unsupported, autocommit=True)) as db:
            db.execute("CREATE TABLE metadata(singleton INTEGER PRIMARY KEY,db_id TEXT,schema_version INTEGER)")
            db.execute("INSERT INTO metadata VALUES(1,'unsupported',?)", (SCHEMA_VERSION + 1,))
        before = unsupported.read_bytes()
        with self.assertRaises(Problem) as caught:
            with transaction(unsupported, db_id="unsupported", schema_version=SCHEMA_VERSION, write=True):
                self.fail("unsupported format must not be opened")
        self.assertEqual(caught.exception.reason, "unsupported_state_version")
        self.assertEqual(unsupported.read_bytes(), before)
        with self.assertRaises(Problem) as caught:
            with transaction(self.path, db_id="connection-db", schema_version=SCHEMA_VERSION + 1):
                self.fail("mismatched requested format must not be accepted")
        self.assertEqual(caught.exception.reason, "unsupported_state_version")

    def test_current_version_missing_folder_identity_blocks_approved_change(self):
        self.approve()
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("ALTER TABLE current_connection RENAME COLUMN project_identity TO unavailable_identity")
        self.assert_rejected("state_database_failed", self.apply)

    def test_approved_plan_is_not_applied_to_replacement_at_same_path(self):
        self.approve()
        old = self.base / "old-copy"
        self.root.rename(old)
        shutil.copytree(old, self.root)
        self.assert_rejected("state_mismatch", self.apply)
