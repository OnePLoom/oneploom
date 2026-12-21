"""사용자가 실제로 골라 둔 Git 내용과 커밋, 남겨 둔 변경을 비교한다."""

from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.commits import commit
from oneploom.projects.git import GitQuery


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

    def test_git_never_returns_another_path_when_reviewing_an_exact_file(self):
        for name in ("[a].txt", "a.txt", "nested/other"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"pending\n")
            self.git("--literal-pathspecs", "add", "--", name)
        outputs = []
        run = GitQuery.run

        def observe(git, *args, **options):
            result = run(git, *args, **options)
            if "--raw" in args:
                outputs.append(result.stdout.split(b"\0")[1::2])
            return result

        with patch.object(GitQuery, "run", observe):
            self.data["paths"] = ["[a].txt"]
            self.assertEqual(self.invoke()["status"], "preview")
            self.data["paths"] = ["nested"]
            with self.assertRaises(Problem) as directory:
                self.invoke()
        self.assertEqual(directory.exception.reason, "commit_selection")
        self.assertEqual(outputs, [[b"[a].txt"], []])

    def test_unrelated_conflict_blocks_commit_without_naming_the_path(self):
        oid = self.git("rev-parse", "HEAD:old.txt")
        entry = b"100644 " + oid + b" 2\tunrelated\n"
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.root, input=entry, check=True)
        with self.assertRaises(Problem) as error:
            self.invoke()
        self.assertEqual(error.exception.reason, "commit_conflict")
        self.assertNotIn("unrelated", str(error.exception))

    def test_file_and_directory_replacement_cannot_delete_unselected_children(self):
        parent = self.root / "old.txt"
        parent.unlink()
        parent.mkdir()
        for name in ("one", "two"):
            (parent / name).write_text(name, encoding="utf-8")
        self.git("add", "--", parent.name)
        self.data["paths"] = ["old.txt/two", "old.txt", "old.txt/one"]
        self.data["head"] = self.invoke(self.invoke()["plan"])["sha"]
        self.assertEqual(self.git("show", "HEAD:old.txt/two"), b"two")

        for name in ("one", "two"):
            (parent / name).unlink()
        parent.rmdir()
        parent.write_bytes(b"replacement")
        self.git("add", "--", parent.name)
        index = self.git("ls-files", "--stage", "-z")
        self.data["paths"] = ["old.txt", "old.txt/one"]
        plan = self.invoke()["plan"]
        with self.assertRaises(Problem) as error:
            self.invoke(plan)
        self.assertEqual(error.exception.reason, "commit_overlap")
        self.assertNotIn("old.txt/two", str(error.exception))
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), self.data["head"])
        self.assertEqual(self.git("ls-files", "--stage", "-z"), index)
        self.data["paths"].append("old.txt/two")
        self.invoke(self.invoke()["plan"])
        self.assertEqual(self.git("show", "HEAD:old.txt"), b"replacement")
        self.assertEqual(self.git("ls-files", "--stage", "-z"), index)

    def test_long_selection_is_split_without_widening_or_losing_paths(self):
        directory = self.root / ("a" * 86)
        directory.mkdir()
        self.data["paths"] = [f"{directory.name}/line {n}.txt" for n in range(150)]
        for name in self.data["paths"]:
            (self.root / name).write_bytes(b"selected")
        (directory / "other").write_bytes(b"not requested")
        self.git("add", "--", directory.name)
        self.invoke(self.invoke()["plan"])
        selected = self.git("diff", "--name-only", "HEAD^", "HEAD").decode().splitlines()
        self.assertCountEqual(selected, self.data["paths"])
        self.assertIn(b"other", self.git("diff", "--cached", "--name-only"))

    def test_drift_ignored_and_unselected_files_cannot_be_committed(self):
        plan = self.invoke()["plan"]
        self.git("add", self.selected.name)
        with self.assertRaises(Problem) as error:
            self.invoke(plan)
        self.assertEqual(error.exception.reason, "commit_changed")
        (self.root / ".gitignore").write_text("unrelated\n")
        for path, reason in (("unrelated", "commit_ignored"), (".env", "commit_private"),
                             (".oneploom/file", "commit_private"), ("*.md", "commit_selection"), (".", "commit_input"),
                             ("../sibling", "commit_input"), ("a//b", "commit_input"), (":(glob)*", "commit_input")):
            self.data["paths"] = [path]
            with self.subTest(path=path), self.assertRaises(Problem) as error:
                self.invoke()
            self.assertEqual(error.exception.reason, reason)
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), self.data["head"])
