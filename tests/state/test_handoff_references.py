"""실제 파일 DB에서 인계 참조와 관리 이력을 같은 조회에 묶어 보존한다."""

from contextlib import closing
from dataclasses import FrozenInstanceError
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.handoff import database_fingerprint, read_handoff_references
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows 인계 참조 조회")
class HandoffReferenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-handoff-refs-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "원본 # 10%.db"
        initialize_database(self.path, db_id="reference-db", task=task_plan())
        with self.tx(write=True) as db:
            db.execute("INSERT INTO units VALUES('plan-a','unit-a','required','not_required','not_required','{}')")
            db.execute("INSERT INTO changes(plan_id,change_id,unit_id,position,action,details_json) "
                       "VALUES('plan-a','change-a','unit-a',0,'create','{}')")
            self.add_attempt(db, "handoff-a")

    def tx(self, *, write=False):
        return transaction(self.path, db_id="reference-db", schema_version=SCHEMA_VERSION, write=write)

    def read(self):
        with self.tx() as db:
            return read_handoff_references(db, handoff_id="handoff-a")

    def add_plan(self, db, ident, kind):
        db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
                   "VALUES(?,'task-a',?,'fixture','{}','{}','now')", (ident, kind))

    def add_attempt(self, db, ident, *, kind="handoff", plan="plan-a", active_hash=None):
        sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM attempts WHERE task_id='task-a'").fetchone()[0]
        db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,sequence,input_json,command_json,active_hash,state,reason,created_at) "
                   "VALUES(?,'task-a',?,?,?,?,'{}',?,?,'prepared','fixture','now')",
                   (ident, plan, kind, "unit-a" if kind == "apply" else None, sequence,
                    '{}' if kind == 'verify' else None, active_hash))

    def add_artifact(self, db, ident, *, role="candidate", plan="plan-a", attempt=None,
                     root="state", path="plans/candidate.txt", digest="a" * 64):
        db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
                   (ident, plan, attempt, role, root, path, digest))

    def add_backup(self, db):
        self.add_plan(db, "backup-plan", "maintenance")
        self.add_attempt(db, "backup-attempt", kind="backup", plan="backup-plan")
        db.execute("UPDATE attempts SET state='ended',ended_at='later',revision=revision+1 WHERE id='backup-attempt'")
        db.execute("INSERT INTO backups VALUES('backup-a','backup-attempt','backups/a/manifest.json',?,'later')", ("b" * 64,))

    def add_cleanup(self, db, *, artifact="candidate", backup=None):
        self.add_plan(db, "cleanup-plan", "maintenance")
        db.execute("INSERT INTO cleanup_plans VALUES('cleanup-plan',?,?,1)", ("a" * 64, "b" * 64))
        path = 'backups/a/manifest.json' if backup else 'plans/candidate.txt'
        db.execute("INSERT INTO cleanup_items VALUES('cleanup-plan','item-a','state',?,'{}',?,10,?,?,'{}')",
                   (path, ("b" if backup else "a") * 64, artifact, backup))
        db.execute("INSERT INTO cleanup_decisions VALUES('decision-a','cleanup-plan',NULL,?,?,'approved','{}','now')",
                   ("a" * 64, "b" * 64))
        self.add_attempt(db, "cleanup-attempt", kind="cleanup", plan="cleanup-plan")
        self.add_artifact(db, "recheck", role="assessment", plan="cleanup-plan", attempt="cleanup-attempt", path="runs/recheck.json")
        db.execute("INSERT INTO cleanup_claims VALUES('cleanup-plan','item-a','decision-a','cleanup-attempt','recheck','now')")

    def test_empty_references_are_bound_to_same_database_without_creating_files(self):
        before = self.path.read_bytes()
        with self.tx() as db:
            result = read_handoff_references(db, handoff_id="handoff-a")
            self.assertEqual(result.database_sha256, database_fingerprint(db, handoff_id="handoff-a"))
            self.assertEqual(result.handoff_id, "handoff-a")
            self.assertTrue(all(rows == () for rows in result.records.values()))
            self.assertIsNone(db.row_factory)
            self.assertIs(db.text_factory, str)
            self.assertTrue(db.in_transaction)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_all_artifact_roles_and_root_labels_survive_without_path_access(self):
        with self.tx(write=True) as db:
            self.add_plan(db, "verify-plan", "verification")
            self.add_attempt(db, "verify-a", kind="verify", plan="verify-plan")
            self.add_attempt(db, "apply-a", kind="apply")
            self.add_artifact(db, "candidate", path="../unvalidated path")
            self.add_artifact(db, "before", role="before_image", attempt="apply-a")
            self.add_artifact(db, "log", role="log", plan="verify-plan", attempt="verify-a", path="runs/기록\x00.txt")
            self.add_artifact(db, "report", role="report", plan="verify-plan", attempt="verify-a")
            self.add_artifact(db, "assessment", role="assessment", root="wiki")
            self.add_artifact(db, "code-ref", root="code")
        result = self.read()
        rows = {row["id"]: row for row in result.records["artifacts"]}
        self.assertEqual(set(rows), {"candidate", "before", "log", "report", "assessment", "code-ref"})
        self.assertEqual(rows["assessment"]["root"], "wiki")
        self.assertEqual(rows["code-ref"]["root"], "code")
        self.assertEqual(rows["candidate"]["path"], "../unvalidated path")
        self.assertEqual(rows["log"]["path"], "runs/기록\x00.txt")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_cleanup_claim_does_not_hide_artifact_or_invent_removal(self):
        with self.tx(write=True) as db:
            self.add_artifact(db, "candidate")
            self.add_artifact(db, "alias")
            self.add_cleanup(db)
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM retired_artifacts")}, {"candidate", "alias"})
        rows = self.read().records
        self.assertEqual({r["id"] for r in rows["artifacts"]}, {"candidate", "alias", "recheck"})
        self.assertEqual(len(rows["cleanup_claims"]), 1)
        self.assertEqual(rows["cleanup_observations"], ())
        self.assertEqual(rows["cleanup_items"][0]["artifact_id"], "candidate")
        self.assertEqual(rows["cleanup_decisions"][0]["decision"], "approved")
        self.assertEqual(rows["cleanup_plans"][0]["item_count"], 1)

    def test_cleanup_observation_chain_is_not_sorted_by_time_or_reduced_to_latest(self):
        with self.tx(write=True) as db:
            self.add_artifact(db, "candidate")
            self.add_cleanup(db)
            db.execute("INSERT INTO cleanup_observations VALUES('z-first','cleanup-plan','item-a','cleanup-attempt',NULL,'blocked','{}','later')")
            db.execute("INSERT INTO cleanup_observations VALUES('a-next','cleanup-plan','item-a','cleanup-attempt','z-first','removed','{}','earlier')")
        rows = self.read().records
        self.assertEqual([r["id"] for r in rows["cleanup_observations"]], ["a-next", "z-first"])
        self.assertEqual(rows["cleanup_observations"][0]["previous_id"], "z-first")
        self.assertIn("candidate", {r["id"] for r in rows["artifacts"]})

    def test_backup_manifest_transition_and_released_hold_are_preserved(self):
        with self.tx(write=True) as db:
            self.add_backup(db)
            db.execute("INSERT INTO resource_holds VALUES('hold-a','task-a',NULL,'backup-a','conversion','now',NULL,NULL)")
            self.add_attempt(db, "migration-a", kind="migrate", plan="backup-plan")
            db.execute("INSERT INTO transitions(attempt_id,source_version,target_version,candidate_path,backup_id) "
                       "VALUES('migration-a',1,2,'runs/candidate.db','backup-a')")
            db.execute("UPDATE resource_holds SET released_at='later',release_reason='fixture' WHERE id='hold-a'")
        rows = self.read().records
        self.assertEqual(rows["backups"][0]["manifest_path"], "backups/a/manifest.json")
        self.assertEqual(rows["backups"][0]["manifest_sha256"], "b" * 64)
        self.assertEqual(rows["transitions"][0]["candidate_path"], "runs/candidate.db")
        self.assertIsNone(rows["transitions"][0]["activated_at"])
        self.assertEqual(rows["resource_holds"][0]["released_at"], "later")
        self.assertFalse((self.root / "backups").exists())

    def test_retired_backup_remains_a_reference_not_an_authorized_absence(self):
        with self.tx(write=True) as db:
            self.add_backup(db)
            self.add_cleanup(db, artifact=None, backup="backup-a")
            self.assertEqual(db.execute("SELECT id FROM retired_backups").fetchall(), [("backup-a",)])
        rows = self.read().records
        self.assertEqual(rows["backups"][0]["id"], "backup-a")
        self.assertEqual(rows["cleanup_items"][0]["backup_id"], "backup-a")
        self.assertEqual(rows["cleanup_observations"], ())

    def test_multiple_file_and_active_observations_keep_original_hashes(self):
        with self.tx(write=True) as db:
            for n, digest in enumerate(("a" * 64, "b" * 64), 1):
                attempt = f"apply-{n}"
                self.add_attempt(db, attempt, kind="apply", active_hash=digest)
                db.execute("INSERT INTO attempt_changes VALUES(?,'plan-a','unit-a','change-a')", (attempt,))
                db.execute("INSERT INTO attempt_files(attempt_id,change_id,slot,task_id,write_order,root,path,before_presence,after_presence,after_sha256,observation) "
                           "VALUES(?,'change-a','target','task-a',?,'state','active.md','missing','file',?,'pending')", (attempt, n, digest))
        rows = self.read().records
        self.assertEqual([r["after_sha256"] for r in rows["attempt_files"]], ["a" * 64, "b" * 64])
        self.assertEqual([r["active_hash"] for r in rows["active_observations"]], ["a" * 64, "b" * 64])
        self.assertFalse((self.root / "active.md").exists())

    def test_returned_rows_remain_readable_and_readonly_after_connection_closes(self):
        with self.tx(write=True) as db:
            self.add_artifact(db, "candidate")
        result = self.read()
        self.assertEqual(result.records["artifacts"][0]["path"], "plans/candidate.txt")
        with self.assertRaises(FrozenInstanceError):
            result.database_sha256 = "other"
        with self.assertRaises(TypeError):
            result.records["artifacts"] = ()
        with self.assertRaises(TypeError):
            result.records["artifacts"][0]["path"] = "other"

    def test_changed_registration_has_new_digest_and_does_not_mutate_previous_result(self):
        before = self.read()
        with self.tx(write=True) as db:
            self.add_artifact(db, "new")
        after = self.read()
        self.assertNotEqual(before.database_sha256, after.database_sha256)
        self.assertEqual(before.records["artifacts"], ())
        self.assertEqual(after.records["artifacts"][0]["id"], "new")

    def test_referenced_file_edit_does_not_claim_database_digest_validates_file_bytes(self):
        file = self.root / "candidate.txt"
        file.write_bytes(b"before")
        with self.tx(write=True) as db:
            self.add_artifact(db, "candidate", path="candidate.txt", digest=hashlib.sha256(b"before").hexdigest())
        before = self.read()
        file.write_bytes(b"after")
        after = self.read()
        self.assertEqual(before.database_sha256, after.database_sha256)
        self.assertNotEqual(after.records["artifacts"][0]["sha256"], hashlib.sha256(file.read_bytes()).hexdigest())

    def test_temp_table_cannot_hide_registered_rows(self):
        with self.tx(write=True) as db:
            self.add_artifact(db, "real")
        with self.tx() as db:
            db.execute("CREATE TEMP TABLE artifacts(id)")
            db.execute("INSERT INTO temp.artifacts VALUES('fake')")
            result = read_handoff_references(db, handoff_id="handoff-a")
            self.assertEqual([r["id"] for r in result.records["artifacts"]], ["real"])

    def test_unprepared_attempt_and_invalid_id_are_rejected(self):
        for ident in (None, "", "missing"):
            with self.subTest(ident=ident), self.tx() as db, self.assertRaises(Problem):
                read_handoff_references(db, handoff_id=ident)
        with self.tx(write=True) as db:
            db.execute("UPDATE attempts SET state='ended',ended_at='later',revision=revision+1 WHERE id='handoff-a'")
        with self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "handoff_not_prepared")

    def test_default_reader_and_open_transaction_are_required(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            with self.assertRaises(Problem) as caught:
                read_handoff_references(db, handoff_id="handoff-a")
            self.assertEqual(caught.exception.reason, "state_transaction_required")
            db.execute("BEGIN")
            for name, value in (("row_factory", sqlite3.Row), ("text_factory", bytes)):
                with self.subTest(name=name):
                    previous = getattr(db, name)
                    setattr(db, name, value)
                    with self.assertRaises(Problem):
                        read_handoff_references(db, handoff_id="handoff-a")
                    setattr(db, name, previous)
            db.execute("ROLLBACK")

    def test_snapshot_does_not_mix_another_connection_uncommitted_registration(self):
        with self.tx() as reader:
            first = read_handoff_references(reader, handoff_id="handoff-a")
            with closing(sqlite3.connect(self.path, autocommit=True, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                self.add_artifact(writer, "uncommitted")
                second = read_handoff_references(reader, handoff_id="handoff-a")
                self.assertEqual(first.database_sha256, second.database_sha256)
                self.assertEqual(second.records["artifacts"], ())
                with self.assertRaises(sqlite3.OperationalError):
                    writer.execute("COMMIT")
                writer.execute("ROLLBACK")

    def test_query_failure_or_interrupt_returns_no_partial_result_and_closes_cursor(self):
        connect = sqlite3.connect
        for failure in (sqlite3.OperationalError("PRIVATE_VALUE"), KeyboardInterrupt()):
            closed = []
            class FailingCursor(sqlite3.Cursor):
                def execute(self, sql, parameters=()):
                    if sql.startswith("SELECT * FROM main.cleanup_items"):
                        raise failure
                    return super().execute(sql, parameters)
                def close(self):
                    closed.append(True)
                    return super().close()
            class Connection(sqlite3.Connection):
                def cursor(self, *args, **kwargs):
                    return super().cursor(*args, factory=FailingCursor, **kwargs)
            with self.subTest(failure=type(failure).__name__):
                before = self.path.read_bytes()
                with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=Connection, **kw)):
                    with self.assertRaises(Problem if isinstance(failure, sqlite3.Error) else KeyboardInterrupt) as caught:
                        self.read()
                self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
                self.assertTrue(closed)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(self.read().records["artifacts"], ())

    def test_duplicate_path_references_and_last_row_are_not_deduplicated(self):
        with self.tx(write=True) as db:
            for number in range(257):
                self.add_artifact(db, f"artifact-{number:03d}")
        rows = self.read().records["artifacts"]
        self.assertEqual(len(rows), 257)
        self.assertEqual(rows[-1]["id"], "artifact-256")
        self.assertEqual(len({r["path"] for r in rows}), 1)
