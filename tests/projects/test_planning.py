"""실제 Windows 작업 사본/위치표/제품 DB에서 연결 계획 준비를 검사한다."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import read_review, save_review
from oneploom.platforms.windows.files import protected_file
from oneploom.projects.planning import prepare_connection
from oneploom.projects.store import read_settings
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == "nt", "실제 Windows Git 작업 사본과 제품 DB")
class ConnectionPlanningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-connect-plan-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "프로젝트"
        self.root.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        self.module = self.root / "oneploom"
        self.module.mkdir()
        self.config = self.module / "project.json"
        self.shared = {"project_id": "project-a", "wiki": {"path": None, "map": "map.json"}}
        self.write_json(self.config, self.shared)
        (self.module / "cli.py").write_text("# 실행하지 않는 합성 설치 진입점\n", encoding="utf8")
        state = self.root / ".harness/state"
        state.mkdir(parents=True)
        self.path = state / "state.db"
        initialize_database(self.path, db_id="connection-db", task=task_plan())
        self.old = self.base / "이전 WIKI"
        self.wiki = self.base / "새 WIKI # 10%"
        self.wiki.mkdir()
        self.mapping = self.wiki / "map.json"
        self.mapping.write_text('{"note":"원문 위치표"}\n', encoding="utf8")
        self.args = ["--sandbox", "workspace-write"]
        with self.tx(write=True) as db:
            db.execute("INSERT INTO current_connection VALUES(1,?,?,?,?,?,?,?)",
                       ("project-a", str(self.root), 3, str(self.old), "C:/Programs/codex.exe",
                        json.dumps(self.args), "a" * 64))

    def write_json(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    def tx(self, *, write=False):
        return transaction(self.path, db_id="connection-db", schema_version=SCHEMA_VERSION, write=write)

    def prepare(self, *, wiki=None, **options):
        with self.tx(write=True) as db:
            return prepare_connection(db, self.root, str(self.wiki) if wiki is None else wiki,
                                      **({"task_id": "connect-task", "plan_id": "connect-plan",
                                          "verification_id": "connect-checks"} | options))

    def review(self):
        with self.tx() as db:
            return read_review(db, ["connect-task"], operation="wiki.connect")

    def files(self):
        return {str(p.relative_to(self.base)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.base.rglob("*") if p.is_file() and ".git" not in p.parts}

    def assert_rejected(self, reason, function):
        before = self.files()
        with self.assertRaises(Problem) as caught:
            function()
        self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
        self.assertEqual(self.files(), before)

    def test_actual_values_become_plan_without_changing_current_connection_or_user_files(self):
        before = self.files()
        review = self.prepare()
        self.assertEqual(review, self.review())
        plan = json.loads(review.scope_json)["plans"][0]
        self.assertEqual(plan["target"], {"project_id": "project-a", "project_root": str(self.root),
                                           "module_path": "oneploom"})
        self.assertEqual(plan["request"], {"operation": "wiki.connect", "wiki_path": str(self.wiki)})
        context = plan["change"]["context"]
        self.assertEqual(context["connection_revision"], 3)
        self.assertEqual(context["before"]["wiki_path"], str(self.old))
        self.assertEqual(context["map"]["sha256"], hashlib.sha256(self.mapping.read_bytes()).hexdigest())
        self.assertEqual(context["map"]["inode"], self.mapping.stat().st_ino)
        after = plan["change"]["details"]["after"]
        self.assertEqual(after, context["before"] | {"wiki_path": str(self.wiki)})
        self.assertEqual(after["launch"], {"args": self.args, "context": "a" * 64})
        self.assertEqual(plan["changes"][0]["details"],
                         {"table": "current_connection", "before": context["before"], "after": after})
        self.assertEqual({c["id"] for c in plan["checks"]},
                         {"connection-ready", "connection-applied", "connection-restored"})
        self.assertTrue(all(c["requirement"] == "required" for c in plan["checks"]))
        self.assertEqual(plan["units"][0]["restore_checks"], ["connection-restored"])
        with self.tx() as db:
            current = read_settings(db, project_id="project-a", root=self.root)
            self.assertEqual((current.revision, current.values), (3, context["before"]))
            for table in ("plan_decisions", "attempts", "results"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        after_files = self.files()
        self.assertEqual(before.keys(), after_files.keys())
        self.assertEqual([p for p in before if before[p] != after_files[p]],
                         [str(self.path.relative_to(self.base))])

    def test_relative_input_uses_project_root_in_another_process_working_directory(self):
        code = """
import json, sys
from pathlib import Path
from oneploom.projects.planning import prepare_connection
from oneploom.state.database import transaction
root=Path(sys.argv[1])
with transaction(root/'.harness/state/state.db',db_id='connection-db',schema_version=1,write=True) as db:
    review=prepare_connection(db,root,'../新 WIKI',task_id='connect-task',plan_id='connect-plan',verification_id='connect-checks')
print(review.scope_json)
""".replace("../新 WIKI", "../" + self.wiki.name)
        source = Path(__file__).resolve().parents[2]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(source)
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, str(self.root)],
                                cwd=self.base, env=env, capture_output=True, text=True, encoding="utf8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["plans"][0]["request"]["wiki_path"], str(self.wiki))

    def test_same_delivery_is_byte_preserving_and_does_not_reapprove_cancelled_plan(self):
        review = self.prepare()
        before = self.path.read_bytes()
        self.assertEqual(self.prepare(), review)
        self.assertEqual(self.path.read_bytes(), before)
        with self.tx(write=True) as db:
            save_review(db, review, [DecisionRequest("cancelled", "connect-task", "connect-plan")],
                        decision="cancelled", evidence={"channel": "terminal", "response": "n"})
        before = self.path.read_bytes()
        again = self.prepare()
        self.assertEqual(again.plans[0].decision_id, "cancelled")
        self.assertEqual(again.sha256, review.sha256)
        self.assertEqual(self.path.read_bytes(), before)

    def test_same_normalized_connection_creates_no_plan(self):
        (self.wiki / "child").mkdir()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?", (str(self.wiki),))
        before = self.files()
        self.assertIsNone(self.prepare(wiki=str(self.wiki / "child/..")))
        self.assertEqual(self.files(), before)

    def test_changed_request_with_same_identifiers_preserves_first_plan(self):
        self.prepare()
        another = self.base / "다른 WIKI"
        another.mkdir()
        (another / "map.json").write_text('{}', encoding="utf8")
        self.assert_rejected("task_conflict", lambda: self.prepare(wiki=str(another)))

    def test_changed_current_revision_is_not_rebased_onto_old_task(self):
        self.prepare()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET revision=revision+1")
        self.assert_rejected("task_conflict", self.prepare)

    def test_changed_map_content_invalidates_same_task_preparation(self):
        self.prepare()
        self.mapping.write_text('{"note":"변경된 원문"}', encoding="utf8")
        self.assert_rejected("task_conflict", self.prepare)

    def test_same_content_replacement_is_not_the_same_map_identity(self):
        self.prepare()
        replacement = self.wiki / "replacement.json"
        replacement.write_bytes(self.mapping.read_bytes())
        replacement.replace(self.mapping)
        self.assert_rejected("task_conflict", self.prepare)

    def test_failed_preparation_rolls_back_all_plan_rows(self):
        before = self.files()
        with self.assertRaises(KeyboardInterrupt):
            with self.tx(write=True) as db:
                prepare_connection(db, self.root, str(self.wiki), task_id="connect-task",
                                   plan_id="connect-plan", verification_id="connect-checks")
                raise KeyboardInterrupt
        self.assertEqual(before, self.files())

    def test_custom_module_and_minimal_discovery_json_are_used(self):
        location = self.root / "tools/custom"
        location.parent.mkdir()
        self.module.rename(location)
        self.write_json(self.root / ".harness/local.json",
                        {"project_id": "project-a", "project_root": str(self.root), "module_path": "tools/custom"})
        plan = json.loads(self.prepare().scope_json)["plans"][0]
        self.assertEqual(plan["target"]["module_path"], "tools/custom")

    def test_legacy_json_is_not_merged_or_given_priority(self):
        for field, value in {"wiki_path": str(self.old), "codex_path": "C:/Programs/codex.exe",
                             "launch": {"args": self.args, "context": "a" * 64}}.items():
            with self.subTest(field=field):
                self.write_json(self.root / ".harness/local.json",
                                {"project_id": "project-a", "project_root": str(self.root), field: value})
                self.assert_rejected("connection_migration_required", self.prepare)

    def test_internal_wiki_is_not_silently_changed_to_external(self):
        self.shared["wiki"]["path"] = "docs"
        self.write_json(self.config, self.shared)
        self.assert_rejected("connection_conflict", self.prepare)

    def test_absent_connection_row_is_not_initialized(self):
        with self.tx(write=True) as db:
            db.execute("DELETE FROM current_connection")
        self.assert_rejected("connection_state_missing", self.prepare)

    def test_different_project_or_working_copy_is_rejected(self):
        for project, root in (("different", self.root), ("project-a", self.base)):
            with self.subTest(project=project, root=root):
                with self.tx(write=True) as db:
                    db.execute("UPDATE current_connection SET project_id=?,project_root=?", (project, str(root)))
                self.assert_rejected("state_mismatch", self.prepare)

    def test_exhausted_revision_does_not_prepare_an_unapplicable_change(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET revision=?", (2**63 - 1,))
        self.assert_rejected("invalid_connection_state", self.prepare)

    def test_no_change_does_not_require_another_revision(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET revision=?,wiki_path=?", (2**63 - 1, str(self.wiki)))
        before = self.files()
        self.assertIsNone(self.prepare())
        self.assertEqual(self.files(), before)

    def test_saved_defaults_are_preserved_when_first_wiki_value_is_planned(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL,codex_path=NULL,launch_args=NULL,launch_context=NULL")
        plan = json.loads(self.prepare().scope_json)["plans"][0]
        self.assertEqual(plan["change"]["context"]["before"], {})
        self.assertEqual(plan["change"]["details"]["after"], {"wiki_path": str(self.wiki)})

    def test_invalid_windows_input_is_not_echoed_or_saved(self):
        for value in ("", " ", "C:relative", "/root-relative", "https://PRIVATE_VALUE", "\\\\host\\share",
                      "NUL", "name.", "file:stream", "bad\npath", "bad\ud800", None, 3):
            with self.subTest(value=repr(value)):
                # None은 prepare 보조의 기본값이므로 제품 함수를 직접 호출한다.
                def invalid():
                    with self.tx(write=True) as db:
                        prepare_connection(db, self.root, value, task_id="connect-task",
                                           plan_id="connect-plan", verification_id="connect-checks")
                self.assert_rejected("invalid_connection_request", invalid)

    def test_missing_wiki_map_or_wrong_kind_preserves_existing_settings(self):
        self.assert_rejected("wiki_not_found", lambda: self.prepare(wiki=str(self.base / "missing")))
        self.assert_rejected("invalid_wiki", lambda: self.prepare(wiki=str(self.mapping)))
        self.mapping.rename(self.wiki / "saved-map.json")
        self.assert_rejected("wiki_map_not_found", self.prepare)
        self.mapping.mkdir()
        self.assert_rejected("invalid_wiki_map", self.prepare)

    def test_map_read_failure_does_not_leave_plan_rows(self):
        before = self.files()
        with protected_file(self.mapping):
            with self.assertRaises(Problem) as caught:
                self.prepare()
            self.assertEqual(caught.exception.reason, "wiki_map_access_failed")
        self.assertEqual(self.files(), before)

    def test_error_during_map_hashing_is_reported_without_partial_preparation(self):
        # 열기 이후 본문 읽기 오류는 주입한다. 실제 Windows 공유 거부는 위 검사다.
        with patch("oneploom.projects.planning.file_state", side_effect=OSError("PRIVATE_VALUE")):
            self.assert_rejected("wiki_map_access_failed", self.prepare)

    def test_subdirectory_is_not_promoted_to_parent_project(self):
        nested = self.root / "nested"
        nested.mkdir()
        def invalid():
            with self.tx(write=True) as db:
                prepare_connection(db, nested, str(self.wiki), task_id="connect-task",
                                   plan_id="connect-plan", verification_id="connect-checks")
        self.assert_rejected("project_mismatch", invalid)

    def test_no_transaction_or_invalid_identifiers_cannot_prepare(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assert_rejected("state_transaction_required", lambda: prepare_connection(
                db, self.root, str(self.wiki), task_id="connect-task", plan_id="connect-plan", verification_id="connect-checks"))
        for options in ({"task_id": ""}, {"plan_id": "bad\n"}, {"verification_id": "connect-plan"}):
            self.assert_rejected("invalid_connection_request", lambda: self.prepare(**options))


if __name__ == "__main__":
    unittest.main()
