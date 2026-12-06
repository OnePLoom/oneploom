"""내부 WIKI의 첫 로컬 준비부터 저장, 재사용, 중단 재개까지 확인한다."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.projects import connect, local_setup
from oneploom.projects.loading import load_connection
from oneploom.state.database import inspect_database
from oneploom.state.setup import find_setup_records
from tests.projects.fixtures import ConnectRequestFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "실제 Windows 로컬 준비")
class InternalSetupTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        self.shared["wiki"]["path"] = "docs"
        self.write_json(self.config, self.shared)
        self.internal = self.root / "docs"
        self.internal.mkdir()
        self.map = self.internal / "map.json"
        self.map.write_text('{"note":"공유 위치표"}', encoding="utf8")
        self.note = self.internal / "내용.md"
        self.note.write_text("사용자 원문\n", encoding="utf8")
        self.original = {p: p.read_bytes() for p in (self.config, self.map, self.note)}

    def prepare_local(self):
        return connect.prepare_request(self.root, initialize_local=True)

    def assert_originals(self):
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)

    def request(self, args=(), data=None, *, terminal=None):
        argv = ["connect", "--project", str(self.root), *args]
        stream = Terminal(terminal) if terminal is not None else io.StringIO(json.dumps(data or {}))
        if terminal is None:
            argv.extend(("--input", "-", "--json"))
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.stdin", stream), redirect_stdout(output), redirect_stderr(errors):
            code = main(argv)
        self.assertEqual(errors.getvalue(), "")
        return code, output.getvalue() if terminal is not None else json.loads(output.getvalue())

    def test_missing_state_needs_first_clone_confirmation(self):
        self.assert_rejected("local_setup_confirmation_required", lambda: connect.prepare_request(self.root))
        self.assertFalse(self.path.exists())
        self.assertEqual(find_setup_records(self.root), ())

    def test_preview_without_path_does_not_write_or_create_state(self):
        before = self.files()
        code, result = self.request(("--preview",))
        self.assertEqual(code, 0)
        self.assertEqual(result["wiki_root"], str(self.internal))
        self.assertEqual(self.files(), before)

    def test_prepare_approve_handoff_and_repeat_preserve_shared_paths(self):
        first = self.prepare_local()
        self.assertEqual(first.review.operation, local_setup.OPERATION)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.prepare_local(), first)
        result = self.apply(first)
        self.assertEqual(result.wiki_root, self.internal)
        with inspect_database(self.path) as db:
            self.assertEqual(db.execute("SELECT revision,wiki_path FROM current_connection").fetchone(), (0, None))
            self.assertEqual(db.execute("SELECT count(*) FROM attempt_connections").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT state FROM handoffs").fetchall(), [("active",)])
            identity = db.execute("SELECT db_id FROM metadata").fetchone()
        with inspect_database(first.state_path) as db:
            self.assertEqual(db.execute("SELECT db_id FROM metadata").fetchone(), identity)
        before = self.files()
        self.assertIsNone(connect.prepare_request(self.root))
        self.assertEqual(connect.resume_connection(self.root), result)
        self.assertEqual(self.apply(first), result)
        self.assertEqual(self.files(), before)
        self.assert_originals()

    def test_explicit_same_internal_path_is_not_external_registration(self):
        plan = connect.prepare_request(self.root, "docs", initialize_local=True)
        self.apply(plan)
        with inspect_database(self.path) as db:
            self.assertIsNone(db.execute("SELECT wiki_path FROM current_connection").fetchone()[0])

    def test_other_path_cannot_convert_shared_internal_wiki(self):
        self.assert_rejected("connection_conflict", lambda: connect.prepare_request(self.root, str(self.wiki), initialize_local=True))
        self.assertFalse(self.path.exists())

    def test_cancelled_prepare_does_not_activate_and_can_be_prepared_again(self):
        first = self.prepare_local()
        self.assertIsNone(self.apply(first, decision="cancelled"))
        self.assertFalse(self.path.exists())
        second = self.prepare_local()
        self.assertEqual(first.state_path, second.state_path)
        self.assertNotEqual(first.review.plans, second.review.plans)
        self.apply(second)
        self.assertEqual(load_connection(self.root).wiki_root, self.internal)
        self.assert_originals()

    def test_unapproved_start_does_not_create_local_database(self):
        self.prepare_local()
        self.assert_rejected("connection_not_approved", lambda: connect.resume_connection(self.root))
        self.assertFalse(self.path.exists())

    def test_pending_cancel_uses_saved_internal_plan_when_map_is_missing(self):
        first = self.prepare_local()
        self.map.unlink()
        code, text = self.request(("--cancel",), terminal="y\n")
        self.assertEqual(code, 0)
        self.assertIn("첫 로컬 준비", text)
        self.assertFalse(self.path.exists())
        self.assertTrue(first.state_path.exists())
        self.assertIsNone(connect.read_pending_request(self.root))
        self.assertEqual(self.config.read_bytes(), self.original[self.config])
        self.assertEqual(self.note.read_bytes(), self.original[self.note])

    def test_changed_mapping_after_prepare_is_not_approved_for_new_content(self):
        plan = self.prepare_local()
        self.map.write_text('{"changed":true}', encoding="utf8")
        with self.assertRaises(Problem) as error:
            self.apply(plan)
        self.assertEqual(error.exception.reason, "local_setup_changed")
        self.assertFalse(self.path.exists())

    def test_changed_shared_location_is_not_automatically_rebound(self):
        plan = self.prepare_local()
        self.shared["wiki"]["path"] = None
        self.write_json(self.config, self.shared)
        with self.assertRaises(Problem) as error:
            self.apply(plan)
        self.assertEqual(error.exception.reason, "connection_conflict")
        self.assertFalse(self.path.exists())

    def test_missing_mapping_is_not_replaced_with_empty_file(self):
        self.map.unlink()
        self.assert_rejected("wiki_map_not_found", self.prepare_local)
        self.assertFalse(self.path.exists())

    def test_invalid_path_does_not_reach_state_preparation(self):
        for path in (42, "C:docs", "\\\\server\\share", ""):
            with self.subTest(path=path):
                self.assert_rejected("connection_conflict", lambda: connect.prepare_request(self.root, path, initialize_local=True))

    def test_external_wiki_still_requires_an_explicit_path(self):
        self.shared["wiki"]["path"] = None
        self.write_json(self.config, self.shared)
        self.assert_rejected("wiki_path_required", lambda: connect.prepare_request(self.root, initialize_local=True))

    def test_existing_invalid_database_is_not_replaced(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"broken database")
        self.assert_rejected("state_database_failed", self.prepare_local)

    def test_initial_preparation_rechecks_committed_result(self):
        original = local_setup.initialize_database
        def change_after(*args, **kwargs):
            result = original(*args, **kwargs)
            self.map.write_text('{"changed":true}', encoding="utf8")
            return result
        with patch.object(local_setup, "initialize_database", side_effect=change_after), self.assertRaises(Problem) as error:
            self.prepare_local()
        self.assertEqual(error.exception.reason, "local_setup_changed")
        self.assertEqual(len(find_setup_records(self.root)), 1)
        self.assertFalse(self.path.exists())

    def test_git_exclusion_is_prepared_before_activation(self):
        (self.root / ".gitignore").unlink()
        plan = self.prepare_local()
        self.assertFalse((self.root / ".oneploom").exists())
        self.apply(plan)
        self.assertEqual((self.root / ".oneploom/.gitignore").read_text(), "*\n")
        visible = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=self.root)
        self.assertNotIn(b".oneploom", visible)

    def test_json_prepare_and_apply_omit_external_path(self):
        code, prepared = self.request(("--prepare",), {"initialize_local": True})
        self.assertEqual(code, 0)
        self.assertEqual(prepared["preparation"], "local_state")
        code, result = self.request(("--apply",), {"plan_ref": prepared["plan_ref"], "decision": "approved",
                                                      "evidence": {"channel": "agent", "response": "첫 준비 승인"}})
        self.assertEqual(code, 0)
        self.assertEqual(result["wiki_root"], str(self.internal))
        self.assert_originals()

    def test_interactive_first_use_does_not_ask_for_known_wiki_path(self):
        code, text = self.request(terminal="y\ny\n")
        self.assertEqual(code, 0)
        self.assertNotIn("연결할 WIKI 폴더", text)
        self.assertIn("로컬 기록만 준비", text)
        self.assertEqual(load_connection(self.root).wiki_root, self.internal)

    def test_actual_child_interruption_resumes_approved_handoff(self):
        self._interrupt_handoff("oneploom.projects.connect.handoff_state")

    def test_actual_child_interruption_after_copy_resumes_same_database(self):
        self._interrupt_handoff("oneploom.state.handoff_execution._finish")

    def _interrupt_handoff(self, stop_at):
        plan = self.prepare_local()
        request = json.dumps({"reference": plan.reference(), "local_data": str(self.local_data)}, ensure_ascii=False)
        script = '''
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from oneploom.projects import connect
data = json.loads(sys.argv[2])
with patch("oneploom.state.setup.local_app_data", return_value=Path(data["local_data"])), \\
     patch(sys.argv[3], side_effect=lambda *a, **k: os._exit(61)):
    connect.apply_request(Path(sys.argv[1]), data["reference"], decision="approved",
                          evidence={"channel":"terminal","response":"y"})
'''
        child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.root), request, stop_at],
                               cwd=Path(__file__).resolve().parents[2], capture_output=True)
        self.assertEqual(child.returncode, 61, child.stderr.decode("utf8", errors="replace"))
        connected = connect.resume_connection(self.root)
        self.assertEqual(connected.wiki_root, self.internal)
        self.assert_originals()

    def test_actual_cli_preparation_and_repeated_connect(self):
        env = os.environ.copy()
        env["LOCALAPPDATA"] = str(self.local_data)
        command = [sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "connect", "--project", str(self.root), "--input", "-", "--json"]
        def run(extra, data):
            child = subprocess.run([*command, *extra], input=json.dumps(data), text=True, encoding="utf8",
                                   capture_output=True, cwd=Path(__file__).resolve().parents[2], env=env)
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            return json.loads(child.stdout)
        prepared = run(["--prepare"], {"initialize_local": True})
        result = run(["--apply"], {"plan_ref": prepared["plan_ref"], "decision": "approved", "evidence": self.evidence})
        self.assertEqual(result["wiki_root"], str(self.internal))
        self.assertEqual(run([], {})["wiki_root"], str(self.internal))
        self.assert_originals()
