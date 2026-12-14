"""사용자가 실제로 골라 둔 Git 내용과 커밋, 남겨 둔 변경을 비교한다."""

from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from oneploom.errors import Problem
from oneploom.projects.commits import commit


class SelectionTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True).stdout.strip()

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.git("init", "-b", "work")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "dev@example.org")
        self.git("config", "commit.gpgSign", "false")
        self.git("config", "core.autocrlf", "false")
        self.selected = self.root / "검토 파일.md"
        self.selected.write_bytes(b"before\n")
        (self.root / "old.txt").write_bytes(b"old\n")
        self.git("add", "--", self.selected.name, "old.txt")
        self.git("commit", "-m", "initial")
        self.selected.write_bytes(b"selected\n")
        (self.root / "unrelated").write_bytes(b"other\n")
        self.git("add", "--", self.selected.name, "unrelated")
        self.selected.write_bytes(b"selected\nnot yet\n")
        self.data = dict(role="code", head=self.git("rev-parse", "HEAD").decode(), branch="work",
                         paths=[self.selected.name], message="검토한 부분만 저장")

    def invoke(self, apply=None):
        result, _ = commit(self.root, self.root / ".git", SimpleNamespace(input="-", apply=apply),
                           StringIO(json.dumps(self.data)))
        return result

    def test_partial_file_and_unrelated_stage_survive_selection_and_retry(self):
        self.data["message"] += "\r\n\r\n선택한 줄만 저장합니다.\r\n"
        self.git("rm", "old.txt")
        self.data["paths"].append("old.txt")
        index = self.git("ls-files", "--stage", "-z")
        plan = self.invoke()["plan"]
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), self.data["head"])
        result = self.invoke(plan)
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), result["sha"])
        self.assertEqual(self.git("show", "HEAD:" + self.selected.name), b"selected")
        self.assertNotIn(b"old.txt", self.git("ls-tree", "HEAD"))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"unrelated")
        self.assertEqual(self.git("ls-files", "--stage", "-z"), index)
        self.assertEqual(self.selected.read_bytes(), b"selected\nnot yet\n")
        with self.assertRaises(Problem) as error:
            self.invoke(plan)
        self.assertEqual(error.exception.reason, "commit_head")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), b"2")

    def test_message_hook_keeps_one_commit_and_holds_publication(self):
        hooks = self.root / "team-hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", str(hooks))
        hook = hooks / "commit-msg"
        hook.write_bytes(b'#!/bin/sh\nprintf "team message\\n" > "$1"\n')
        hook.chmod(0o755)
        before = self.git("ls-files", "--stage", "-z")
        plan = self.invoke()["plan"]
        with self.assertRaises(Problem) as changed:
            self.invoke(plan)
        self.assertEqual(changed.exception.reason, "commit_message_changed")
        self.assertEqual(self.git("log", "-1", "--format=%B"), b"team message")
        self.assertEqual(self.git("ls-files", "--stage", "-z"), before)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"unrelated")
        self.assertEqual(self.selected.read_bytes(), b"selected\nnot yet\n")
        with self.assertRaises(Problem) as retry:
            self.invoke(plan)
        self.assertEqual(retry.exception.reason, "commit_head")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), b"2")

    def test_drift_ignored_and_unselected_files_cannot_be_committed(self):
        plan = self.invoke()["plan"]
        self.git("add", self.selected.name)
        with self.assertRaises(Problem) as error:
            self.invoke(plan)
        self.assertEqual(error.exception.reason, "commit_changed")
        (self.root / ".gitignore").write_text("unrelated\n")
        for path, reason in (("unrelated", "commit_ignored"), (".env", "commit_private"),
                             (".oneploom/file", "commit_private"), ("*.md", "commit_selection"), (".", "commit_input")):
            self.data["paths"] = [path]
            with self.subTest(path=path), self.assertRaises(Problem) as error:
                self.invoke()
            self.assertEqual(error.exception.reason, reason)
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), self.data["head"])
