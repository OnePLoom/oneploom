"""첫 위치 등록과 연결을 실제 Windows 파일/DB로 함께 확인한다."""

from contextlib import redirect_stdout, redirect_stderr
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
from oneploom.projects import registration
from oneploom.projects.discovery import find_module
from oneploom.projects.loading import load_connection
from tests.projects.fixtures import ConnectRequestFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "실제 Windows 첫 위치 등록")
class ModuleRegistrationTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.existing_db = self.path.read_bytes()
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        (self.root / ".gitignore").unlink()
        custom = self.root / "tools/내 설치본"
        custom.parent.mkdir()
        self.module.rename(custom)
        self.module = custom
        self.config = custom / "project.json"
        self.local = self.root / ".oneploom/local.json"

    def request(self, args=(), data=None, *, terminal=None):
        argv = ["connect", "--project", str(self.root), *args]
        stdin = Terminal(terminal) if terminal is not None else io.StringIO(json.dumps(data or {}, ensure_ascii=False))
        if terminal is None:
            argv.extend(("--input", "-", "--json"))
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            code = main(argv, module_path=self.module)
        self.assertEqual(err.getvalue(), "")
        return code, out.getvalue() if terminal is not None else json.loads(out.getvalue())

    def test_preview_and_missing_confirmation_do_not_write_location(self):
        before = self.files()
        data = {"wiki_root": str(self.wiki)}
        self.assertEqual(self.request(("--preview",), data)[0], 0)
        code, result = self.request(("--prepare",), data)
        self.assertEqual((code, result["reason"]), (3, "local_setup_confirmation_required"))
        self.assertEqual(self.files(), before)

    def test_first_prepare_apply_repeat_keeps_shared_files_and_private_location(self):
        before = self.files()
        data = {"wiki_root": str(self.wiki), "initialize_local": True}
        code, prepared = self.request(("--prepare",), data)
        self.assertEqual(code, 0, prepared)
        self.assertFalse(self.path.exists())
        self.assertEqual(json.loads(self.local.read_text(encoding="utf8")),
                         {"project_id": "project-a", "project_root": str(self.root), "module_path": "tools/내 설치본"})
        self.assertEqual((self.local.parent / ".gitignore").read_text(), "*\n")
        self.assertFalse((self.root / ".gitignore").exists())
        applied = {"plan_ref": prepared["plan_ref"], "decision": "approved", "evidence": self.evidence}
        self.assertEqual(self.request(("--apply",), applied)[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        after = self.files()
        self.assertEqual(self.request(data={})[0], 0)
        self.assertEqual(self.files(), after)
        for name, digest in before.items():
            self.assertEqual(after[name], digest)

    def test_internal_wiki_first_use_does_not_ask_external_path(self):
        self.shared["wiki"]["path"] = "docs"
        self.write_json(self.config, self.shared)
        target = self.root / "docs"
        target.mkdir()
        (target / "map.json").write_text("{}", encoding="utf8")
        code, text = self.request(terminal="y\n\n")
        self.assertEqual(code, 0, text)
        self.assertNotIn("연결할 WIKI 폴더", text)
        self.assertEqual(text.count("첫 연결을 준비할까요?"), 1)
        self.assertEqual(load_connection(self.root).wiki_root, target)

    def test_blank_or_no_first_confirmation_preserves_everything(self):
        before = self.files()
        for answer in ("\n\n", "N\n"):
            code, text = self.request(terminal=str(self.wiki) + "\n" + answer)
            self.assertEqual(code, 4, text)
            self.assertIn("[y/n, Enter=취소]", text)
            self.assertEqual(self.files(), before)

    def test_invalid_wiki_does_not_leave_location(self):
        before = self.files()
        code, _ = self.request(("--prepare",), {"wiki_root": str(self.base / "missing"), "initialize_local": True})
        self.assertNotEqual(code, 0)
        self.assertEqual(self.files(), before)

    def test_existing_database_without_pointer_is_not_new_clone(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.existing_db)
        self.assert_rejected("module_registration_recovery_required", lambda: registration.register_module(self.root, self.module))

    def test_existing_setup_record_is_preserved(self):
        before = self.files()
        with patch.object(registration, "find_setup_records", return_value=(self.local_data / "existing",)):
            with self.assertRaises(Problem) as caught:
                registration.register_module(self.root, self.module)
        self.assertEqual(caught.exception.reason, "module_registration_recovery_required")
        self.assertEqual(self.files(), before)

    def test_competing_destination_is_preserved_without_partial_json(self):
        original = registration.rename_file
        user = b"user content"
        def compete(stream, destination, **options):
            destination.write_bytes(user)
            return original(stream, destination, **options)
        with patch.object(registration, "rename_file", side_effect=compete), self.assertRaises(Problem) as caught:
            registration.register_module(self.root, self.module)
        self.assertEqual(caught.exception.reason, "file_destination_exists")
        self.assertEqual(self.local.read_bytes(), user)
        self.assertEqual(len(list(self.local.parent.glob("local-*.pending"))), 1)

    def test_failure_before_placement_can_retry_without_using_partial_candidate(self):
        with patch.object(registration, "rename_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            registration.register_module(self.root, self.module)
        remaining = {p: p.read_bytes() for p in self.local.parent.glob("local-*.pending")}
        self.assertEqual(len(remaining), 1)
        self.assertFalse(self.local.exists())
        code, result = self.request(("--prepare",), {"wiki_root": str(self.wiki), "initialize_local": True})
        self.assertEqual(code, 0, result)
        self.assertEqual({p: p.read_bytes() for p in remaining}, remaining)
        self.assertEqual(find_module(self.root).path, self.module)

    def test_failure_after_placement_reuses_location_and_prepares_connection(self):
        original = registration.rename_file
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt
        with patch.object(registration, "rename_file", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            registration.register_module(self.root, self.module)
        self.assertTrue(self.local.exists())
        before = self.local.read_bytes()
        code, prepared = self.request(("--prepare",), {"wiki_root": str(self.wiki), "initialize_local": True})
        self.assertEqual(code, 0, prepared)
        self.assertEqual(self.local.read_bytes(), before)
        self.assertEqual(self.request(("--apply",), {"plan_ref": prepared["plan_ref"], "decision": "approved", "evidence": self.evidence})[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_registered_other_location_is_not_replaced(self):
        other = self.root / "other"
        other.mkdir()
        self.local.parent.mkdir()
        self.write_json(self.local, {"project_id": "project-a", "project_root": str(self.root), "module_path": "other"})
        self.assert_rejected("project_mismatch", lambda: registration.register_module(self.root, self.module))

    def test_process_exit_before_placement_resumes_first_connection(self):
        self._interrupt_registration("before")

    def test_process_exit_after_placement_resumes_first_connection(self):
        self._interrupt_registration("after")

    def _interrupt_registration(self, point):
        script = '''
import os,sys
from pathlib import Path
from unittest.mock import patch
from oneploom.projects import registration
original = registration.rename_file
def stop(*args, **kwargs):
    if sys.argv[4] == "after": original(*args, **kwargs)
    os._exit(61)
with patch("oneploom.state.setup.local_app_data", return_value=Path(sys.argv[3])), patch.object(registration,"rename_file",side_effect=stop):
    registration.register_module(Path(sys.argv[1]), Path(sys.argv[2]))
'''
        child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                                str(self.root), str(self.module), str(self.local_data), point],
                               cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, encoding="utf8", timeout=30)
        self.assertEqual(child.returncode, 61, child.stdout + child.stderr)
        self.assertEqual(self.local.exists(), point == "after")
        code, prepared = self.request(("--prepare",), {"wiki_root": str(self.wiki), "initialize_local": True})
        self.assertEqual(code, 0, prepared)
        self.assertEqual(self.request(("--apply",), {"plan_ref": prepared["plan_ref"], "decision": "approved", "evidence": self.evidence})[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
