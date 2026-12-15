"""프로젝트 발견, 설치 경계와 등록 목록을 실제 Windows에서 확인한다."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.catalog import read_catalog
from oneploom.projects.discovery import _git_root, resolve_project


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name).resolve() / "config.json"

    def test_catalog_missing_does_not_create_files(self):
        self.assertEqual(read_catalog(self.path), [])
        self.assertFalse(self.path.exists())

    def test_catalog_does_not_open_registered_projects(self):
        content = '["C:/missing A", "D:/missing A"]'
        self.path.write_text(content, encoding="utf-8")
        with patch("oneploom.projects.discovery._git_root", side_effect=AssertionError("not allowed")):
            self.assertEqual(read_catalog(self.path), ["C:/missing A", "D:/missing A"])
        self.assertEqual(self.path.read_text(), content)

    def test_bad_catalog_is_not_repaired(self):
        for value in [{}, [1], [["C:/A"]], ["C:relative"], ["C:/A", "C:/A"], [""],
                      ["C:/"], ["C:/A/../B"], ["C:/A", "C:\\A"]]:
            content = json.dumps(value)
            self.path.write_text(content)
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                read_catalog(self.path)
            self.assertEqual(caught.exception.reason, "invalid_project_catalog")
            self.assertEqual(self.path.read_text(), content)

    def test_permission_failure_is_not_missing_catalog(self):
        with patch.object(Path, "lstat", side_effect=PermissionError), self.assertRaises(Problem) as caught:
            read_catalog(self.path)
        self.assertEqual(caught.exception.reason, "invalid_project_catalog")


@unittest.skipUnless(os.name == "nt", "실제 Windows Git과 파일 검사")
class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "프로젝트 A"
        self.root.mkdir()
        self.git(self.root, "init", "-q")

    def git(self, root, *args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()


    def test_root_and_nested_directory(self):
        nested = self.root / "하위 폴더"
        nested.mkdir()
        self.assertEqual(resolve_project(".", nested), self.root)
        self.assertEqual(resolve_project("프로젝트 A", self.base), self.root)

    def test_nested_repository_is_not_parent(self):
        nested = self.root / "nested"
        nested.mkdir()
        self.git(nested, "init", "--quiet")
        self.assertEqual(resolve_project(None, nested), nested)
        self.assertEqual(resolve_project(str(self.root), nested), self.root)

    def test_worktree_git_file_is_supported(self):
        self.git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "test fixture")
        other = self.base / "linked worktree"
        self.git(self.root, "worktree", "add", "--detach", str(other))
        self.assertTrue((other / ".git").is_file())
        self.assertEqual(resolve_project(str(other), self.root), other)

    def test_inherited_git_directory_is_not_used(self):
        other = self.base / "other"
        other.mkdir()
        self.git(other, "init", "-q")
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            self.assertEqual(resolve_project(str(self.root), self.base), self.root)

    def test_project_outside_does_not_scan_children(self):
        self.assertIsNone(_git_root(self.base))
        with self.assertRaises(Problem) as caught:
            resolve_project(str(self.base), self.root)
        self.assertEqual(caught.exception.reason, "project_not_found")

    def test_missing_or_file_target_is_rejected(self):
        file = self.base / "file"
        file.write_text("unchanged")
        for value in [str(self.base / "absent"), str(file)]:
            with self.subTest(value=value), self.assertRaises(Problem):
                resolve_project(value, self.root)
        self.assertFalse((self.base / "absent").exists())
        self.assertEqual(file.read_text(), "unchanged")

    def test_broken_git_boundary_is_not_outside(self):
        child = self.root / "child"
        child.mkdir()
        (child / ".git").write_text("not a gitfile")
        with self.assertRaises(Problem) as caught:
            _git_root(child)
        self.assertEqual(caught.exception.reason, "project_lookup_failed")

    def test_bare_repository_is_not_a_project(self):
        bare = self.base / "bare"
        bare.mkdir()
        self.git(bare, "init", "--bare", "-q")
        with self.assertRaises(Problem):
            _git_root(bare)

    def test_missing_git_is_explicit(self):
        with patch("oneploom.projects.git.shutil.which", return_value=None), self.assertRaises(Problem) as caught:
            _git_root(self.root)
        self.assertEqual(caught.exception.reason, "git_not_found")


    def test_home_and_drive_root_are_not_targets(self):
        with patch("oneploom.projects.discovery.Path.home", return_value=self.root), self.assertRaises(Problem) as caught:
            resolve_project(str(self.root), self.base)
        self.assertEqual(caught.exception.reason, "invalid_project")


    def test_network_drive_classification_stops_before_git(self):
        with patch("oneploom.platforms.windows.paths.ctypes.WinDLL") as native, patch("oneploom.projects.discovery._git_root") as git:
            native.return_value.GetDriveTypeW.return_value = 4
            with self.assertRaises(Problem) as caught:
                resolve_project(str(self.root), self.base)
            self.assertEqual(caught.exception.reason, "unsupported_project_location")
            git.assert_not_called()

    def test_git_worktree_configuration_cannot_redirect_explicit_target(self):
        other = self.base / "redirected"
        other.mkdir()
        self.git(self.root, "config", "core.worktree", str(other))
        with self.assertRaises(Problem) as caught:
            resolve_project(str(self.root), self.base)
        self.assertEqual(caught.exception.reason, "project_mismatch")
