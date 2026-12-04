"""새 DB의 첫 연결 계획과 기존 자료 보존을 실제 Windows 파일에서 확인한다."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest, PlanDecision
from oneploom.plans.review import read_review, save_review
from oneploom.platforms.windows import constants as win32, ownership
from oneploom.platforms.windows.files import close_handle, open_existing
from oneploom.projects.changes import apply_connection
from oneploom.projects.planning import prepare_connection, prepare_initial_connection
from oneploom.projects.store import read_settings
from oneploom.state.initialization import initialize_database
from tests.projects.fixtures import ConnectionFixture
from tests.platforms.windows.ownership_support import held_directory, probe_directory


@unittest.skipUnless(os.name == "nt", "실제 Windows 최초 연결 준비")
class InitialConnectionTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf8")
        # 공통 fixture의 기존 DB는 그대로 두어 새 준비가 손대지 않는지도 대조한다.
        self.path = self.path.with_name("첫 연결 # 10%.db")

    def initial(self, **options):
        values = dict(path=self.path, root=self.root, wiki_path=str(self.wiki), db_id="connection-db",
                      task_id="connect-task", plan_id="connect-plan", verification_id="connect-checks")
        return prepare_initial_connection(**(values | options))

    def assert_empty_database(self):
        self.assertTrue(self.path.is_file())
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_initial_plan_and_default_connection_are_visible_together_without_approval(self):
        before = self.files()
        review = self.initial()
        with self.tx() as db:
            self.assertEqual(read_settings(db, project_id="project-a", root=self.root).values, {})
            self.assertEqual(db.execute("SELECT revision,wiki_path,codex_path,launch_args,launch_context "
                                        "FROM current_connection").fetchone(), (0, None, None, None, None))
            self.assertEqual(read_review(db, ["connect-task"], operation="wiki.connect"), review)
            for table in ("plan_decisions", "attempts", "attempt_connections", "unit_outcomes"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        plan = json.loads(review.scope_json)["plans"][0]
        self.assertEqual(plan["change"]["context"]["before"], {})
        self.assertEqual(plan["change"]["details"]["after"], {"wiki_path": str(self.wiki)})
        after = self.files()
        self.assertEqual({p: after[p] for p in before}, before)
        self.assertEqual(set(after) - set(before), {str(self.path.relative_to(self.base))})

    def test_initial_plan_uses_existing_approval_and_application_without_seeding_selected_wiki(self):
        review = self.initial()
        with self.tx(write=True) as db:
            save_review(db, review, [DecisionRequest("decision", "connect-task", "connect-plan", None)],
                        decision=PlanDecision.APPROVED, evidence={"channel": "terminal", "response": "y"})
        with self.tx(write=True) as db:
            apply_connection(db, self.root, review, decision_id="decision", attempt_id="apply")
        with self.tx() as db:
            saved = read_settings(db, project_id="project-a", root=self.root)
            self.assertEqual((saved.revision, saved.values), (1, {"wiki_path": str(self.wiki)}))
            self.assertEqual(db.execute("SELECT before_revision,after_revision,before_json "
                                        "FROM attempt_connections").fetchone(), (0, 1, "{}"))

    def test_existing_empty_file_is_not_a_new_database(self):
        self.path.touch()
        before = self.files()
        with self.assertRaises(Problem):
            self.initial()
        self.assertEqual(self.files(), before)

    def test_missing_exclusion_blocks_project_database_without_creating_it(self):
        (self.root / ".gitignore").write_text("# keep\n", encoding="utf8")
        self.assert_rejected("state_exclusion_required", self.initial)
        self.assertFalse(self.path.exists())

    def test_tracked_state_blocks_project_database_without_changing_index(self):
        subprocess.run(["git", "-C", str(self.root), "add", "-f", ".oneploom/state/state.db"],
                       capture_output=True, check=True)
        index = (self.root / ".git/index").read_bytes()
        self.assert_rejected("state_files_tracked", self.initial)
        self.assertFalse(self.path.exists())
        self.assertEqual((self.root / ".git/index").read_bytes(), index)

    def test_internal_path_outside_local_state_is_not_created(self):
        self.assert_rejected("unsupported_state_location", lambda: self.initial(path=self.root / "new.db"))

    def test_external_first_record_is_independent_of_project_exclusion(self):
        (self.root / ".gitignore").write_text("# not ready\n", encoding="utf8")
        self.path = self.base / "first-record.db"
        review = self.initial()
        with self.tx() as db:
            self.assertEqual(read_review(db, ["connect-task"], operation="wiki.connect"), review)

    def test_exclusion_file_remains_protected_through_database_readback(self):
        original = read_settings
        def inspect(*args, **kwargs):
            with self.assertRaises(OSError):
                (self.root / ".gitignore").write_text("changed", encoding="utf8")
            return original(*args, **kwargs)
        with patch("oneploom.projects.planning.read_settings", side_effect=inspect):
            self.initial()
        (self.root / ".gitignore").write_text("# released\n", encoding="utf8")

    def test_missing_local_area_prepares_rule_before_database_and_preserves_root(self):
        preserved = self.base / "preserved-state"
        (self.root / ".oneploom").rename(preserved)
        rules = self.root / ".gitignore"
        rules.write_bytes(b"# project rules\r\n*.log\r\n")
        before = rules.read_bytes()
        original = initialize_database
        def inspect(*args, **kwargs):
            self.assertEqual((self.root / ".oneploom/.gitignore").read_bytes(), b"*\n")
            result = subprocess.run(["git", "-C", str(self.root), "check-ignore", "--no-index",
                                     ".oneploom/state/state.db"], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return original(*args, **kwargs)
        with patch("oneploom.projects.planning.initialize_database", side_effect=inspect):
            review = self.initial()
        self.assertEqual(rules.read_bytes(), before)
        self.assertTrue((preserved / "state/state.db").is_file())
        with self.tx() as db:
            self.assertEqual(read_review(db, ["connect-task"], operation="wiki.connect"), review)

    def test_missing_root_rules_are_not_created_during_initial_connection(self):
        (self.root / ".oneploom").rename(self.base / "preserved-state")
        (self.root / ".gitignore").unlink()
        self.initial()
        self.assertFalse((self.root / ".gitignore").exists())
        self.assertEqual((self.root / ".oneploom/.gitignore").read_bytes(), b"*\n")

    def test_invalid_database_identifier_does_not_prepare_local_rules(self):
        (self.root / ".oneploom").rename(self.base / "preserved-state")
        (self.root / ".gitignore").unlink()
        for value in (None, "", "  ", "\ud800"):
            with self.subTest(value=repr(value)):
                self.assert_rejected("invalid_connection_request", lambda: self.initial(db_id=value))
                self.assertFalse((self.root / ".oneploom").exists())

    def test_missing_wiki_does_not_prepare_local_rules(self):
        (self.root / ".oneploom").rename(self.base / "preserved-state")
        (self.root / ".gitignore").unlink()
        self.assert_rejected("wiki_not_found", lambda: self.initial(wiki_path=str(self.base / "missing")))
        self.assertFalse((self.root / ".oneploom").exists())

    def test_sufficient_shared_rule_does_not_add_internal_file(self):
        self.initial()
        self.assertFalse((self.root / ".oneploom/.gitignore").exists())

    def test_internal_rule_remains_protected_through_database_readback(self):
        (self.root / ".oneploom/state/state.db").rename(self.base / "preserved.db")
        (self.root / ".gitignore").unlink()
        original = read_settings
        def inspect(*args, **kwargs):
            with self.assertRaises(OSError):
                (self.root / ".oneploom/.gitignore").write_bytes(b"changed")
            return original(*args, **kwargs)
        with patch("oneploom.projects.planning.read_settings", side_effect=inspect):
            self.initial()

    def test_rule_creation_failure_does_not_create_database(self):
        (self.root / ".oneploom/state/state.db").rename(self.base / "preserved.db")
        (self.root / ".gitignore").unlink()
        with patch("oneploom.projects.exclusion.os.fsync", side_effect=OSError("injected")):
            with self.assertRaises(Problem) as caught:
                self.initial()
        self.assertEqual(caught.exception.reason, "state_access_failed")
        self.assertFalse(self.path.exists())
        self.assertTrue((self.root / ".oneploom/.gitignore").exists())

    def test_rule_verification_failure_does_not_create_database(self):
        (self.root / ".oneploom/state/state.db").rename(self.base / "preserved.db")
        (self.root / ".gitignore").unlink()
        original = subprocess.run
        def fail(args, **kwargs):
            if "check-ignore" in args and (self.root / ".oneploom/.gitignore").exists():
                return subprocess.CompletedProcess(args, 128, b"", b"PRIVATE_VALUE")
            return original(args, **kwargs)
        with patch("oneploom.projects.exclusion.subprocess.run", side_effect=fail):
            with self.assertRaises(Problem) as caught:
                self.initial()
        self.assertEqual(caught.exception.reason, "state_git_lookup_failed")
        self.assertFalse(self.path.exists())

    def test_existing_prepared_database_is_preserved_on_repeated_initialization(self):
        self.initial()
        before = self.files()
        with self.assertRaises(Problem):
            self.initial()
        self.assertEqual(self.files(), before)

    def test_existing_invalid_database_is_not_repaired(self):
        self.path.write_text("PRIVATE_VALUE", encoding="utf8")
        before = self.files()
        with self.assertRaises(Problem) as error:
            self.initial()
        self.assertNotIn("PRIVATE_VALUE", str(error.exception))
        self.assertEqual(self.files(), before)

    def test_invalid_identifiers_do_not_create_database(self):
        for values in ({"task_id": ""}, {"plan_id": "connect-checks"}, {"verification_id": None}):
            with self.subTest(values=values):
                self.assert_rejected("invalid_connection_request", lambda: self.initial(**values))
                self.assertFalse(self.path.exists())

    def test_invalid_input_and_missing_wiki_or_map_stop_before_file_creation(self):
        for value, reason in [("C:relative", "invalid_connection_request"),
                              (str(self.base / "missing"), "wiki_not_found"),
                              (str(self.mapping), "invalid_wiki")]:
            with self.subTest(value=value):
                self.assert_rejected(reason, lambda: self.initial(wiki_path=value))
                self.assertFalse(self.path.exists())
        self.mapping.rename(self.wiki / "original.json")
        self.assert_rejected("wiki_map_not_found", self.initial)
        self.assertFalse(self.path.exists())

    def test_operational_fields_in_discovery_json_stop_initial_preparation(self):
        self.write_json(self.root / ".oneploom/local.json", {"project_id": "project-a",
                        "project_root": str(self.root), "wiki_path": str(self.old)})
        self.assert_rejected("invalid_config", self.initial)
        self.assertFalse(self.path.exists())

    def test_internal_wiki_cannot_be_replaced_by_initial_external_connection(self):
        self.shared["wiki"]["path"] = "docs"
        self.write_json(self.config, self.shared)
        self.assert_rejected("connection_conflict", self.initial)
        self.assertFalse(self.path.exists())

    def test_subdirectory_cannot_be_promoted_to_root(self):
        nested = self.root / "nested"
        nested.mkdir()
        self.assert_rejected("project_mismatch", lambda: self.initial(root=nested))
        self.assertFalse(self.path.exists())

    def test_custom_module_discovery_and_relative_wiki_input(self):
        destination = self.root / "tools/custom"
        destination.parent.mkdir()
        self.module.rename(destination)
        self.write_json(self.root / ".oneploom/local.json", {"project_id": "project-a",
                        "project_root": str(self.root), "module_path": "tools/custom"})
        review = self.initial(wiki_path="../" + self.wiki.name)
        plan = json.loads(review.scope_json)["plans"][0]
        self.assertEqual(plan["target"]["module_path"], "tools/custom")
        self.assertEqual(plan["request"]["wiki_path"], str(self.wiki))

    def test_changed_map_between_preflight_and_transaction_rolls_back_structure_too(self):
        def change_then_prepare(*args, **kwargs):
            self.mapping.write_text('{"changed":true}', encoding="utf8")
            return prepare_connection(*args, **kwargs)
        with patch("oneploom.projects.planning.prepare_connection", side_effect=change_then_prepare):
            with self.assertRaises(Problem) as error:
                self.initial()
        self.assertEqual(error.exception.reason, "task_conflict")
        self.assert_empty_database()
        self.assertEqual(self.mapping.read_text(), '{"changed":true}')

    def test_preparation_failure_or_interrupt_preserves_no_partial_schema(self):
        for index, failure in enumerate((RuntimeError("injected"), KeyboardInterrupt())):
            with self.subTest(failure=type(failure).__name__):
                self.path = self.path.with_name(f"failure-{index}.db")
                def fail_after_plan(*args, **kwargs):
                    prepare_connection(*args, **kwargs)
                    raise failure
                with patch("oneploom.projects.planning.prepare_connection", side_effect=fail_after_plan):
                    with self.assertRaises(type(failure)):
                        self.initial()
                self.assert_empty_database()

    def test_post_commit_response_failure_retains_readable_plan_for_recovery(self):
        def lose_result(*args, **kwargs):
            initialize_database(*args, **kwargs)
            raise OSError("response lost")
        with patch("oneploom.projects.planning.initialize_database", side_effect=lose_result):
            with self.assertRaises(OSError):
                self.initial()
        with self.tx() as db:
            review = read_review(db, ["connect-task"], operation="wiki.connect")
            self.assertEqual(len(review.plans), 1)
            self.assertEqual(read_settings(db, project_id="project-a", root=self.root).values, {})
        self.assertEqual(probe_directory(self.root), "acquired:False")
        self.assert_rejected("file_destination_exists", self.initial)

    def test_same_root_owner_blocks_internal_and_external_first_database(self):
        for target in (self.path, self.base / "external-first.db"):
            with self.subTest(target=target), held_directory(self.root):
                self.assert_rejected("state_busy", lambda: self.initial(path=target))
                self.assertFalse(target.exists())

    def test_ownership_covers_input_recheck_initialization_and_readback(self):
        from oneploom.projects import planning
        events = []

        def observe(name, original):
            def call(*args, **kwargs):
                self.assertEqual(probe_directory(self.root), "state_busy")
                events.append(name)
                return original(*args, **kwargs)
            return call

        with patch.object(planning, "_connection_module", side_effect=observe("input", planning._connection_module)), \
                patch.object(planning, "initialize_database", side_effect=observe("create", initialize_database)), \
                patch.object(planning, "read_settings", side_effect=observe("readback", read_settings)):
            self.initial()
        self.assertEqual(events[0:2], ["input", "create"])
        self.assertEqual(events[-1], "readback")
        self.assertEqual(probe_directory(self.root), "acquired:False")

    def test_abandoned_owner_requires_record_review_without_creating_database(self):
        api = ownership._ownership_api()
        directory = open_existing(api, self.root, directory=True)
        try:
            name = ownership._mutex_name(api, directory)
        finally:
            close_handle(api, directory)
        spare = api.CreateMutexExW(None, name, 0, win32.SYNCHRONIZE | win32.MUTEX_MODIFY_STATE)
        self.assertTrue(spare)
        try:
            with held_directory(self.root) as child:
                child.kill()
                child.wait(timeout=20)
            self.assert_rejected("state_recovery_required", self.initial)
            self.assertFalse(self.path.exists())
        finally:
            api.CloseHandle(spare)

    def test_post_commit_changed_connection_is_reported_without_overwriting_it(self):
        def change_after_commit(*args, **kwargs):
            result = initialize_database(*args, **kwargs)
            with self.tx(write=True) as db:
                db.execute("UPDATE current_connection SET revision=1,wiki_path=?", (str(self.old),))
            return result
        with patch("oneploom.projects.planning.initialize_database", side_effect=change_after_commit):
            with self.assertRaises(Problem) as error:
                self.initial()
        self.assertEqual(error.exception.reason, "connection_changed")
        with self.tx() as db:
            self.assertEqual(read_settings(db, project_id="project-a", root=self.root).values,
                             {"wiki_path": str(self.old)})

    def test_abrupt_child_exit_before_and_after_commit(self):
        script = '''
import os, sys
from pathlib import Path
from unittest.mock import patch
import oneploom.projects.planning as planning
mode, target, root, wiki = sys.argv[1:]
original = planning.prepare_connection if mode == 'before' else planning.initialize_database
def stop(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(61 if mode == 'before' else 62)
name = 'prepare_connection' if mode == 'before' else 'initialize_database'
with patch.object(planning, name, side_effect=stop):
    planning.prepare_initial_connection(Path(target), Path(root), wiki, db_id='connection-db',
        task_id='connect-task', plan_id='connect-plan', verification_id='connect-checks')
'''
        for mode, status in [("before", 61), ("after", 62)]:
            with self.subTest(mode=mode):
                self.path = self.path.with_name(f"exit-{mode}.db")
                result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, mode,
                                         str(self.path), str(self.root), str(self.wiki)],
                                        cwd=Path(__file__).resolve().parents[2], capture_output=True)
                self.assertEqual(result.returncode, status, result.stderr.decode("utf8", errors="replace"))
                if mode == "before":
                    # 합성 시험 DB의 쓰기 연결로 SQLite의 hot journal 복구를 허용한다.
                    self.assert_empty_database()
                else:
                    with self.tx() as db:
                        self.assertEqual(len(read_review(db, ["connect-task"], operation="wiki.connect").plans), 1)
                        self.assertEqual(db.execute("SELECT revision,wiki_path FROM current_connection").fetchone(), (0, None))
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
