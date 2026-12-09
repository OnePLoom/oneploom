"""호스트의 Git 신뢰는 유지하고 다른 작업 사본을 가리키는 환경은 제거한다."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.discovery import resolve_project
from oneploom.projects.git import _git_environment


@unittest.skipUnless(os.name == "nt", "Windows Git의 실제 환경 설정")
class GitEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-git-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root, self.other = [self.base / name for name in ("한글 프로젝트", "other")]
        for path in (self.root, self.other):
            subprocess.run(["git", "init", "--quiet", path], check=True)

    def command_values(self, git, environment, key):
        result = subprocess.run([git, "config", "--null", "--show-scope", "--get-all", key],
                                cwd=self.root, env=environment, capture_output=True, encoding="utf-8")
        self.assertIn(result.returncode, (0, 1))
        fields = result.stdout.split("\0")
        return [value for scope, value in zip(fields[0:-1:2], fields[1:-1:2]) if scope == "command"]

    def test_preserves_trust_order_and_reset_without_foreign_worktree_or_index(self):
        values = {
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": str(self.other),
            "GIT_CONFIG_KEY_1": "safe.directory", "GIT_CONFIG_VALUE_1": "",
            "GIT_CONFIG_KEY_2": "safe.directory", "GIT_CONFIG_VALUE_2": str(self.root),
            "GIT_CONFIG_KEY_3": "core.worktree", "GIT_CONFIG_VALUE_3": str(self.other),
            "GIT_DIR": str(self.other / ".git"), "GIT_INDEX_FILE": str(self.other / "foreign-index"),
        }
        with patch.dict(os.environ, values):
            before = os.environ.copy()
            git, environment = _git_environment(self.root)
            self.assertEqual(self.command_values(git, environment, "safe.directory"),
                             [str(self.other), "", str(self.root)])
            self.assertEqual(self.command_values(git, environment, "core.worktree"), [])
            self.assertNotIn("GIT_DIR", environment)
            self.assertNotIn("GIT_INDEX_FILE", environment)
            self.assertEqual(resolve_project(str(self.root), self.base), self.root)
            self.assertEqual(os.environ, before)
        self.assertFalse((self.other / "foreign-index").exists())

    def test_git_parses_parameter_quoting_and_only_existing_trust_is_kept(self):
        value = f"'safe.directory={self.root}' 'core.worktree={self.other}'"
        with patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": value}):
            git, environment = _git_environment(self.root)
            self.assertEqual(self.command_values(git, environment, "safe.directory"), [str(self.root)])
            self.assertEqual(self.command_values(git, environment, "core.worktree"), [])
            self.assertNotIn("GIT_CONFIG_PARAMETERS", environment)

    def test_unrelated_command_configuration_does_not_create_trust(self):
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.worktree",
                                     "GIT_CONFIG_VALUE_0": str(self.other)}):
            git, environment = _git_environment(self.root)
            self.assertEqual(self.command_values(git, environment, "safe.directory"), [])
            self.assertNotIn("GIT_CONFIG_COUNT", environment)

    def test_malformed_inherited_settings_stop_without_echoing_values(self):
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "PRIVATE_INVALID"}), self.assertRaises(Problem) as caught:
            _git_environment(self.root)
        self.assertEqual(caught.exception.reason, "project_lookup_failed")
        self.assertNotIn("PRIVATE_INVALID", str(caught.exception))
