"""여러 작업 사본을 사용하는 Windows 계정의 등록, 제거와 실행 경계."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.harness import installation
from oneploom.platforms.windows.files import protected_file
from oneploom.projects import catalog
from tests.harness.fixtures import prepare
from tests.projects.fixtures import ConnectRequestFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows 사용자별 프로젝트 목록")
class CatalogUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.path = self.base / "OnepLoom/projects.json"
        self.first = self.base / "첫 사본/Project"
        self.second = self.base / "다른 사본/Project"
        for root in (self.first, self.second):
            root.mkdir(parents=True)
        user = patch("oneploom.platforms.windows.paths.local_app_data", return_value=self.base)
        user.start()
        self.addCleanup(user.stop)

    def invoke(self, action, *args, expected=0):
        with redirect_stdout(io.StringIO()) as output:
            code = main(["projects", action, *args, "--json"])
        self.assertEqual(code, expected, output.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual((result["operation"], result["stage"]), (f"projects.{action}", "catalog"))
        if action != "list":
            self.assertNotIn("projects", result)
        return result

    def test_missing_list_and_missing_entry_do_not_create_storage(self):
        self.assertEqual(self.invoke("list")["projects"], [])
        self.invoke("remove", "--project", str(self.first))
        self.assertFalse(self.path.parent.exists())

    def test_invalid_input_never_creates_or_removes_entries(self):
        for action in ("add", "remove"):
            for args in ([], ["--project", ""], ["--project", "C:folder"],
                         ["--project", ".", "--project", "."], ["--project", "file://private"]):
                with self.subTest(action=action, args=args):
                    result = self.invoke(action, *args, expected=2)
                    self.assertEqual(result["reason"], "invalid_input")
        self.assertFalse(self.path.parent.exists())

    def test_same_name_copies_are_distinct_and_missing_root_removal_is_exact(self):
        self.assertTrue(catalog.update(self.path, self.first))
        self.assertTrue(catalog.update(self.path, self.second))
        with patch("oneploom.projects.catalog._save", side_effect=AssertionError):
            self.assertFalse(catalog.update(self.path, self.first.with_name("PROJECT")))
            self.invoke("remove", "--project", str(self.first.parent))
        self.assertEqual(self.invoke("list")["projects"], [self.first.as_posix(), self.second.as_posix()])
        self.first.rename(self.first.with_name("moved"))
        result = self.invoke("remove", "--project", str(self.first))
        self.assertNotIn("project_root", result)
        self.assertEqual(self.invoke("list")["projects"], [self.second.as_posix()])
        self.invoke("remove", "--project", str(self.second))
        self.assertTrue(self.second.is_dir())
        self.assertEqual(self.invoke("list")["projects"], [])

    def test_invalid_or_busy_catalog_is_not_replaced(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b'["PRIVATE_VALUE"')
        result = self.invoke("remove", "--project", str(self.first), expected=1)
        self.assertEqual(result["reason"], "invalid_project_catalog")
        self.assertNotIn("PRIVATE_VALUE", result["message"])
        self.assertEqual(self.path.read_bytes(), b'["PRIVATE_VALUE"')
        self.path.write_bytes(b"[]")
        with protected_file(self.path), self.assertRaises(Problem) as caught:
            catalog.update(self.path, self.first)
        self.assertEqual(caught.exception.reason, "invalid_project_catalog")
        self.assertEqual(self.path.read_bytes(), b"[]")

    def test_explicit_access_policy_is_not_reset_to_inherited_permissions(self):
        catalog.update(self.path, self.first)
        subprocess.run(["icacls.exe", str(self.path), "/inheritance:d"], check=True, capture_output=True)
        with self.assertRaises(Problem) as caught:
            catalog.update(self.path, self.second)
        self.assertEqual(caught.exception.reason, "project_catalog_write_failed")
        self.assertEqual(catalog.read_catalog(self.path), [self.first.as_posix()])

    def test_failure_before_replace_preserves_previous_and_unrelated_files(self):
        catalog.update(self.path, self.first)
        unrelated = self.path.with_name("projects-other.tmp")
        unrelated.write_bytes(b"old")
        for operation, error in (("fsync", OSError("no space")), ("replace", PermissionError())):
            with self.subTest(operation=operation), patch.object(os, operation, side_effect=error), self.assertRaises(Problem) as caught:
                catalog.update(self.path, self.second)
            self.assertEqual(caught.exception.reason, "project_catalog_write_failed")
            self.assertEqual(catalog.read_catalog(self.path), [self.first.as_posix()])
            self.assertCountEqual(self.path.parent.iterdir(), [self.path, unrelated])
        self.assertEqual(unrelated.read_bytes(), b"old")

    def test_external_change_is_preserved_and_interrupted_result_can_be_retried(self):
        catalog.update(self.path, self.first)
        real_flush = os.fsync

        def changed(descriptor):
            real_flush(descriptor)
            self.path.write_bytes(b"[]")

        with patch.object(os, "fsync", changed), self.assertRaises(Problem):
            catalog.update(self.path, self.second)
        self.assertEqual(self.path.read_bytes(), b"[]")
        replace = os.replace

        def interrupted(source, target):
            replace(source, target)
            raise KeyboardInterrupt

        with patch.object(os, "replace", interrupted), self.assertRaises(KeyboardInterrupt):
            catalog.update(self.path, self.second)
        self.assertFalse(catalog.update(self.path, self.second))
        self.assertEqual(catalog.read_catalog(self.path), [self.second.as_posix()])


@unittest.skipUnless(os.name == "nt", "Windows Git 작업 사본과 설치 기준")
class ProjectSelectionTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.catalog = self.local_data / "OnepLoom/projects.json"
        user = patch("oneploom.platforms.windows.paths.local_app_data", return_value=self.local_data)
        user.start()
        self.addCleanup(user.stop)

    def test_only_ready_copy_can_be_added_and_selected_for_resume(self):
        (self.root / "src").mkdir()
        args = ["projects", "add", "--project", "src", "--json"]
        with patch.object(Path, "cwd", return_value=self.root), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args), 3, out.getvalue())
            self.assertEqual(json.loads(out.getvalue())["reason"], "harness_required")
            self.assertFalse(self.catalog.exists())
            installation.apply(self.root, prepare(self.root).reference(), evidence=self.evidence)
            self.assertEqual(main(args), 0, out.getvalue())
        self.assertEqual(catalog.read_catalog(self.catalog), [self.root.as_posix()])
        with patch("sys.stdin", Terminal("1\n")), redirect_stdout(Terminal()) as out, \
                patch("oneploom.cli.prepare_launch") as launch, patch("oneploom.cli.run_launch", return_value=7):
            self.assertEqual(main(["resume", "session", "--select"]), 7, out.getvalue())
        self.assertEqual(launch.call_args.args[0], self.root)
        self.assertEqual(launch.call_args.args[1].wiki_root, self.old)
        self.assertEqual(launch.call_args.kwargs["session"], "session")

    def test_selected_nested_folder_cannot_fall_back_to_parent_or_setup(self):
        for selected in (self.root / "nested", self.root):
            selected.mkdir(exist_ok=True)
            self.catalog.parent.mkdir(exist_ok=True)
            self.write_json(self.catalog, [selected.as_posix()])
            with self.subTest(selected=selected), patch("sys.stdin", Terminal("1\n")), \
                    redirect_stdout(Terminal()), redirect_stderr(io.StringIO()), \
                    patch("oneploom.cli.initialize.ensure_connection") as setup, patch("oneploom.cli.prepare_launch") as launch:
                self.assertEqual(main(["start", "--select"]), 3)
                setup.assert_not_called()
                launch.assert_not_called()
