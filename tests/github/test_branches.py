"""GitHub 응답만 대역으로 두고 실제 브랜치와 작업 파일을 대조한다."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.github import branches, client, drafts


class BranchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("remote", "add", "origin", "https://github.com/team/code.git")
        self.request = {"repo": "team/code", "base": "main"}

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=dev@example.org",
                               "-c", "commit.gpgSign=false", "-c", "core.autocrlf=false", *args],
                              cwd=self.root, capture_output=True, check=True).stdout.strip()

    def save(self, name, body):
        path = self.root / name
        if body is None:
            path.unlink()
        else:
            path.write_bytes(body)
        self.git("add", "--", name)
        self.git("commit", "-m", "edit")
        return self.git("rev-parse", "HEAD").decode()

    def prepare(self, **metadata):
        repo = {"id": "project", "visibility": "PUBLIC", **metadata}
        for role, ref in (("base", "main"), ("head", "review")):
            repo[role] = {"target": {"oid": self.git("rev-parse", ref).decode()}}
        with patch.object(client, "repository", return_value=repo):
            return branches.prepare(self.root, self.request, role="code")[0]

    def test_origin_is_read_locally_and_must_identify_a_single_destination(self):
        with patch.object(client, "graphql") as network:
            state = branches.location(self.root, "code")
            self.assertEqual((state["origin"], state["has_commit"]), ("github", False))
            with self.assertRaises(Problem) as missing:
                branches.prepare(self.root, self.request, role="code")
            self.assertEqual(missing.exception.reason, "git_head_missing")
            self.git("remote", "set-url", "--push", "origin", "git@github.com:team/code.git")
            self.assertEqual(branches.checkout(self.root)[1], "team/code")
            self.git("remote", "set-url", "--push", "origin", "git@github.com:other/project.git")
            state = branches.location(self.root, "code")
            self.assertEqual(state["origin"], "unverified")
            self.assertNotIn("other", str(state))
            with self.assertRaises(Problem):
                branches.prepare(self.root, self.request, role="code")
            network.assert_not_called()

    def test_folder_without_git_does_not_block_references_to_the_published_code(self):
        wiki = self.root.parent / "notes"
        wiki.mkdir()
        linked = SimpleNamespace(wiki_root=wiki)
        sha = self.save("item", b"code")
        with patch.object(drafts, "load_connection", return_value=linked), \
                patch.object(branches, "load_connection", return_value=linked), patch.object(client, "graphql") as network:
            draft = {"title": "Release", "body": f"Checked {sha} with 12345678 rows."}
            self.assertEqual(branches.location(self.root, "wiki")["scope"], "folder")
            drafts.check_companion(self.root, "code", "team/code", draft)
            with self.assertRaises(Problem):
                drafts.check_companion(self.root, "code", "team/code", dict(draft, body="team/other#2"))
            self.git("init", str(wiki))
            with patch.object(self, "root", wiki):
                local = self.save("notes", b"local")
            self.assertEqual(branches.location(self.root, "wiki")["origin"], "none")
            drafts.check_companion(self.root, "code", "team/code", draft)
            with self.assertRaises(Problem) as private:
                drafts.check_companion(self.root, "code", "team/code", dict(draft, body=local[:10]))
            self.assertEqual(private.exception.reason, "pr_private")
            network.assert_not_called()

    def test_diverging_branches_and_resolution_keep_unrelated_edits(self):
        self.save("item", b"start\n")
        self.git("switch", "-c", "review")
        sha = self.save("item", b"mine\n")
        self.git("switch", "main")
        self.save("new", b"theirs\n")
        self.git("switch", "review")
        other = {"headRepository": {"id": "project"}, "baseRefName": "other"}
        with self.assertRaises(Problem) as changed:
            self.prepare(opened={"nodes": [other], "pageInfo": {"hasNextPage": False}})
        self.assertEqual(changed.exception.reason, "pr_base_changed")
        self.git("config", "merge.team.driver", "git version")
        with self.assertRaises(Problem) as unknown:
            self.prepare()
        self.assertEqual(unknown.exception.reason, "pr_merge_unknown")
        self.git("config", "--unset", "merge.team.driver")
        self.assertEqual(self.prepare()["sha"], sha)
        self.git("switch", "main")
        self.save("item", b"changed\n")
        self.git("switch", "review")
        extra = self.root / "other"
        extra.write_bytes(b"staged")
        self.git("add", "other")
        extra.write_bytes(b"editing")
        before = self.git("write-tree")
        with self.assertRaises(Problem) as blocked:
            self.prepare()
        self.assertEqual(blocked.exception.reason, "pr_conflict")
        self.assertTrue(str(blocked.exception).startswith("⚠️ 코드"))
        self.assertEqual(self.git("write-tree"), before)
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), sha)
        self.assertEqual(extra.read_bytes(), b"editing")
        self.assertFalse((self.root / ".git/MERGE_HEAD").exists())

        self.git("restore", "--staged", "other")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "main")
        with self.assertRaises(Problem) as in_progress:
            self.prepare()
        self.assertEqual(in_progress.exception.reason, "commit_conflict")
        self.assertTrue(str(in_progress.exception).startswith("⚠️ "))
        self.assertTrue((self.root / ".git/MERGE_HEAD").exists())
        resolved = self.save("item", b"both\n")
        self.assertEqual(self.prepare()["sha"], resolved)
        self.assertEqual(extra.read_bytes(), b"editing")

    def test_code_only_checks_every_outgoing_commit_even_when_a_document_was_removed(self):
        self.save("item", b"before")
        self.git("switch", "-c", "review")
        self.save("item", b"after")
        wiki = self.root / "Notes [team]"
        wiki.mkdir()
        with patch.object(branches, "load_connection", return_value=SimpleNamespace(wiki_root=wiki)):
            self.assertEqual(branches.location(self.root, "wiki")["scope"], "shared")
        branches.check_wiki_history(self.root, wiki, self.prepare())
        page = wiki.name + "/draft.md"
        self.save(page, b"local")
        self.save(page, None)
        proposed = self.prepare()
        self.assertEqual(self.git("diff", "--name-only", "main...HEAD"), b"item")
        with self.assertRaises(Problem) as blocked:
            branches.check_wiki_history(self.root, wiki, proposed)
        self.assertEqual(blocked.exception.reason, "pr_wiki_history")
        self.assertNotIn("draft.md", str(blocked.exception))
