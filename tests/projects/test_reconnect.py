"""실제 인계한 Windows DB와 사용자 목록을 사용한 작업 사본 이동."""

from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.harness import installation
from oneploom.projects import catalog, connect, reconnect
from oneploom.projects.loading import load_connection
from oneploom.state.database import inspect_database
from oneploom.updates.detach import compare_detach
from tests.harness.fixtures import prepare
from tests.projects.fixtures import ConnectRequestFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows 실제 폴더 이동과 연결 확인")
class ReconnectTests(ConnectRequestFixture, unittest.TestCase):
    estimated_test_ms = 4_000

    def setUp(self):
        super().setUp()
        self.catalog = self.local_data / "OnepLoom/projects.json"
        redirect = patch("oneploom.platforms.windows.paths.local_app_data", return_value=self.local_data)
        redirect.start()
        self.addCleanup(redirect.stop)
        self.moved = self.base / "옮긴 프로젝트"
        self.database = self.moved / self.path.relative_to(self.root)

    def test_installed_internal_wiki_and_repeated_moves(self):
        self.wiki = self.wiki.rename(self.root / "docs")
        self.apply(self.initial())
        instructions = self.root / "AGENTS.md"
        team = b"# Team\r\n"
        edit = b"Keep the existing format.\r\n"
        instructions.write_bytes(team)
        installation.apply(self.root, prepare(self.root).reference(), evidence=self.evidence)
        edited = instructions.read_bytes() + edit
        instructions.write_bytes(edited)
        catalog.update(self.catalog, self.root)
        with inspect_database(self.path) as db:
            original = db.execute("SELECT * FROM handoffs").fetchall()
            project = db.execute("SELECT project_id,revision FROM current_connection").fetchone()
        self.root.rename(self.moved)
        plan = reconnect.preview(self.moved)
        wiki = self.moved / "docs"
        self.assertEqual(reconnect.apply(self.moved, plan, evidence=self.evidence).wiki_root, wiki)
        self.assertEqual(connect.resume_connection(self.moved).wiki_root, wiki)
        self.assertEqual(catalog.read_catalog(self.catalog), [self.moved.as_posix()])
        self.assertTrue(installation.read_installation(self.moved).completed)
        self.assertEqual(connect.cleanup_request(self.moved)["status"], "complete")
        self.assertIsNone(reconnect.preview(self.moved))
        # 원래 경로가 없는 동안에도 설치 전 팀 지침과 나중에 추가한 줄을 구분해야 한다.
        self.assertEqual(compare_detach(self.moved).after["AGENTS.md"], team + edit)
        self.assertEqual((self.moved / "AGENTS.md").read_bytes(), edited)
        with inspect_database(self.database) as db:
            self.assertEqual(db.execute("SELECT * FROM handoffs").fetchall(), original)
            self.assertEqual(db.execute("SELECT project_id,revision FROM current_connection").fetchone(),
                             (project[0], project[1] + 1))
            self.assertEqual(db.execute(
                "SELECT json_extract(c.before_json,'$.project_root'),json_extract(c.after_json,'$.project_root'),"
                "d.decision,a.state,m.catalog_pending FROM project_moves m "
                "JOIN attempt_connections c ON c.after_revision=m.revision JOIN attempts a ON a.id=c.attempt_id "
                "JOIN plan_decisions d ON d.plan_id=a.plan_id").fetchall(),
                [(str(self.root), str(self.moved), "approved", "ended", 0)])
        self.moved.rename(self.root)
        self.assertEqual(reconnect.apply(self.root, reconnect.preview(self.root), evidence=self.evidence).wiki_root, self.wiki)
        self.assertEqual(catalog.read_catalog(self.catalog), [self.root.as_posix()])
        self.assertEqual(self.apply(connect.prepare_request(self.root, str(self.old))).wiki_root, self.old)

    def invoke(self, *args, answer="", expected=0):
        with patch.object(Path, "cwd", return_value=self.moved), patch("sys.stdin", Terminal(answer)), \
                redirect_stdout(Terminal()) as out:
            self.assertEqual(main(list(args)), expected, out.getvalue())
        return json.loads(out.getvalue()) if "--json" in args else out.getvalue()

    def test_direct_start_requires_one_confirmation_and_keeps_opt_out(self):
        self.apply(self.initial())
        installation.apply(self.root, prepare(self.root).reference(), evidence=self.evidence)
        self.root.rename(self.moved)
        before = self.files()
        with patch("oneploom.cli.prepare_launch") as launch, patch("oneploom.cli.run_launch", return_value=9):
            for answer, code in (("\n", 4), ("N\n", 4), ("", 3)):
                with self.subTest(answer=answer):
                    message = self.invoke(answer=answer, expected=code)
                    self.assertIn(str(self.root), message)
                    self.assertIn(str(self.moved), message)
                    self.assertEqual(self.files(), before)
            launch.assert_not_called()
            self.invoke(answer="Y\n", expected=9)
            self.assertEqual(launch.call_args.args[0], self.moved)
            self.assertEqual(launch.call_args.args[1].wiki_root, self.wiki)
            with patch("oneploom.projects.catalog.read_catalog", side_effect=AssertionError):
                self.invoke("resume", "session", expected=9)
        self.assertFalse(self.catalog.exists())

    def test_copy_or_replaced_database_cannot_inherit_the_connection(self):
        self.apply(self.initial())
        self.root.rename(self.moved)
        clone = self.base / "다른 작업" / self.moved.name
        shutil.copytree(self.moved, clone)
        self.assert_rejected("state_mismatch", lambda: reconnect.preview(clone))
        plan = reconnect.preview(self.moved)
        self.database.rename(self.database.with_suffix(".original"))
        shutil.copyfile(clone / self.database.relative_to(self.moved), self.database)
        self.assert_rejected("handoff_location_changed", lambda: reconnect.apply(self.moved, plan, evidence=self.evidence))

    def test_pending_connection_and_unconfirmed_wiki_cannot_be_reused(self):
        self.apply(self.initial())
        pending = connect.prepare_request(self.root, str(self.old))
        self.root.rename(self.moved)
        self.assert_rejected("connection_plan_pending", lambda: reconnect.preview(self.moved))
        self.moved.rename(self.root)
        self.apply(pending, decision="cancelled")
        self.root.rename(self.moved)
        self.assert_rejected("wiki_scope_changed", lambda: reconnect.preview(self.moved, ".git"))
        plan = reconnect.preview(self.moved)
        self.wiki.rename(self.base / "이전 문서")
        self.wiki.mkdir()
        self.assert_rejected("wiki_changed", lambda: reconnect.apply(self.moved, plan, evidence=self.evidence))

    def test_json_review_follows_the_same_external_wiki_only(self):
        self.apply(self.initial())
        self.root.rename(self.moved)
        self.wiki = self.wiki.rename(self.base / "옮긴 문서")
        args = ("projects", "reconnect", "--project", ".", "--json")
        before = self.files()
        self.assertEqual(self.invoke(*args, expected=3)["reason"], "wiki_not_found")
        preview = self.invoke(*args, "--wiki", str(self.wiki), "--preview")
        self.assertEqual(preview["wiki_root"], str(self.wiki))
        self.assertNotIn("plan_ref", preview)
        request = {"plan_ref": self.invoke(*args, "--prepare", "--wiki", str(self.wiki))["plan_ref"],
                   "decision": "approved", "evidence": {"channel": "agent", "response": "표시한 위치로 연결"}}
        args += ("--apply", "--input", "-")
        altered = request | {"plan_ref": request["plan_ref"] | {"sha256": "0" * 64}}
        self.assertEqual(self.invoke(*args, answer=json.dumps(altered), expected=3)["reason"], "connection_changed")
        self.assertEqual(self.invoke(*args, answer="{}", expected=2)["reason"], "invalid_input")
        denied = request | {"evidence": {"channel": "agent", "response": "N"}}
        self.assertEqual(self.invoke(*args, answer=json.dumps(denied), expected=4)["reason"], "user_cancelled")
        self.assertEqual(self.files(), before)
        self.assertEqual(self.invoke(*args, answer=json.dumps(request))["status"], "ready")
        self.assertEqual(load_connection(self.moved).wiki_root, self.wiki)
        self.assertEqual(self.invoke(*args, answer=json.dumps(request), expected=3)["reason"], "connection_changed")

    def test_removal_between_preview_and_approval_does_not_restore_registration(self):
        self.apply(self.initial())
        catalog.update(self.catalog, self.root)
        self.root.rename(self.moved)
        plan = reconnect.preview(self.moved)
        catalog.update(self.catalog, self.root, remove=True)
        self.assert_rejected("connection_changed", lambda: reconnect.apply(self.moved, plan, evidence=self.evidence))
        self.invoke("projects", "reconnect", "--project", ".", answer="y\n")
        self.assertEqual(catalog.read_catalog(self.catalog), [])

    def test_database_rollback_then_catalog_interruption_and_retry(self):
        self.apply(self.initial())
        catalog.update(self.catalog, self.root)
        catalog.update(self.catalog, self.old)
        self.root.rename(self.moved)
        plan = reconnect.preview(self.moved)
        with patch("oneploom.state.database.check_operating_state", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                reconnect.apply(self.moved, plan, evidence=self.evidence)
        self.assertEqual(reconnect.preview(self.moved), plan)
        with patch("oneploom.projects.catalog._save", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                reconnect.apply(self.moved, plan, evidence=self.evidence)
        self.assertEqual(load_connection(self.moved).wiki_root, self.wiki)
        self.assertEqual(catalog.read_catalog(self.catalog), [self.root.as_posix(), self.old.as_posix()])
        result = self.invoke("projects", "reconnect", "--project", ".", "--json", expected=3)
        self.assertEqual(result["reason"], "catalog_move_pending")
        self.assertEqual(catalog.read_catalog(self.catalog), [self.root.as_posix(), self.old.as_posix()])
        self.invoke("projects", "reconnect", "--project", ".")
        self.assertEqual(catalog.read_catalog(self.catalog), [self.moved.as_posix(), self.old.as_posix()])
        before = self.files()
        self.invoke("projects", "reconnect", "--project", ".")
        self.assertEqual(self.files(), before)

    def test_catalog_failure_does_not_replace_a_reused_old_path_or_lose_another_entry(self):
        self.apply(self.initial())
        catalog.update(self.catalog, self.root)
        self.root.rename(self.moved)
        plan = reconnect.preview(self.moved)
        self.root.mkdir()
        catalog.update(self.catalog, self.old)
        with patch("oneploom.projects.catalog._save", side_effect=OSError):
            with self.assertRaises(Problem) as failure:
                reconnect.apply(self.moved, plan, evidence=self.evidence)
        self.assertEqual(failure.exception.reason, "catalog_move_pending")
        self.assertEqual(connect.resume_connection(self.moved).wiki_root, self.wiki)
        self.assertEqual(connect.cleanup_request(self.moved)["status"], "complete")
        self.assertCountEqual(catalog.read_catalog(self.catalog), [p.as_posix() for p in (self.root, self.moved, self.old)])
