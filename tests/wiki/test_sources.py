"""선택 경로와 실제 Git/로컬 WIKI 목록의 차이를 Windows 파일로 검증한다."""

import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki.sources import SourceStatus, collect_sources
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "Windows WIKI 복원 범위")
class SourceTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n/cache/\nlocal.toml\n", encoding="utf-8")
        self.source = self.root / "src"
        self.source.mkdir()
        (self.source / "core.py").write_text("limit = 100\n", encoding="utf-8")
        (self.source / "test_core.py").write_text("assert limit > 0\n", encoding="utf-8")
        (self.root / "README.md").write_text("# Project\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "--", ".gitignore", "src", "README.md"],
                       check=True, capture_output=True)

    def scan(self, **values):
        return collect_sources(self.root, self.wiki, **({"cwd": self.root} | values))

    def by_path(self, result, root="code"):
        return {item.path: item for item in result.entries if item.root == root}

    def test_nested_scope_overlap_exclusion_and_untracked_input(self):
        (self.source / "new.py").write_text("# untracked\n")
        result = self.scan(includes=("src/core.py", "src", str(self.source)), excludes=("src/test_core.py",))
        self.assertEqual(result.includes, ("src",))
        files = self.by_path(result)
        self.assertEqual(set(files), {"src/core.py", "src/test_core.py", "src/new.py"})
        self.assertEqual(files["src/test_core.py"].reason, "user_excluded")
        self.assertEqual(files["src/new.py"].status, SourceStatus.AVAILABLE)
        self.assertFalse(files["src/new.py"].tracked)
        self.assertTrue(files["src/core.py"].tracked)
        self.assertIsNone(result.head)  # 첫 커밋 전인 프로젝트도 범위를 확인할 수 있다.

    def test_default_is_current_directory_not_project_or_script_location(self):
        result = self.scan(cwd=self.source)
        self.assertEqual(result.includes, ("src",))
        self.assertNotIn("README.md", self.by_path(result))

    def test_external_and_ambiguous_paths_are_rejected(self):
        for values in ({"includes": (str(self.wiki),)}, {"cwd": self.base}, {"includes": ("C:relative",)},
                       {"excludes": ("../outside",)}, {"includes": ("missing",)}, {"includes": ("",)}):
            with self.subTest(values=values), self.assertRaises(Problem) as caught:
                self.scan(**values)
            self.assertEqual(caught.exception.reason, "invalid_source_scope")

    def test_explicit_file_cannot_override_ignore_even_inside_an_ignored_directory(self):
        cache = self.root / "cache"
        cache.mkdir()
        (cache / "large.data").write_bytes(b"data")
        (self.root / "local.toml").write_text("feature = true\n")
        files = self.by_path(self.scan())
        self.assertEqual(files["cache"].reason, "git_ignored")
        self.assertEqual(files["local.toml"].reason, "git_ignored")
        selected = self.by_path(self.scan(includes=("local.toml",)))
        self.assertEqual(selected["local.toml"].status, SourceStatus.EXCLUDED)
        self.assertTrue(selected["local.toml"].explicit)
        selected = self.by_path(self.scan(includes=("cache/large.data",)))
        self.assertEqual(selected["cache/large.data"].reason, "git_ignored")

    def test_ignored_tracked_files_and_local_exclusions(self):
        with (self.root / ".gitignore").open("a") as rules:
            rules.write("src/core.py\n")
        (self.root / ".git/info/exclude").write_text("src/test_core.py\n")
        for selection in (("src",), ("src/core.py", "src/test_core.py")):
            files = self.by_path(self.scan(includes=selection))
            for path in ("src/core.py", "src/test_core.py"):
                self.assertTrue(files[path].tracked)
                self.assertEqual(files[path].reason, "git_ignored")
                self.assertIsNone(files[path].size)

    def test_plain_wiki_honors_nested_rules_without_adding_a_repository(self):
        folder = self.wiki / "설계 문서"
        folder.mkdir()
        (self.wiki / ".gitignore").write_text("*.md\n")
        (folder / ".gitignore").write_text("!public.md\n")
        (folder / "draft.md").write_bytes(b"private")
        (folder / "public.md").write_bytes(b"public")
        before = self.files()
        wiki = self.by_path(self.scan(), "wiki")
        self.assertEqual(wiki["설계 문서/draft.md"].reason, "git_ignored")
        self.assertEqual(wiki["설계 문서/public.md"].status, SourceStatus.AVAILABLE)
        self.assertEqual(self.files(), before)
        self.assertFalse((self.wiki / ".git").exists())

    def test_nested_repository_is_not_part_of_a_plain_wiki(self):
        child = self.wiki / "other"
        child.mkdir()
        subprocess.run(["git", "init", "--quiet", str(child)], check=True, capture_output=True)
        (child / "internal.md").write_bytes(b"not part of this wiki")
        entries = self.by_path(self.scan(), "wiki")
        self.assertEqual(entries["other"].reason, "nested_repository")
        self.assertNotIn("other/internal.md", entries)

    def test_sensitive_paths_are_excluded_even_if_tracked_or_selected(self):
        names = (".env", "credentials.json", "private.pem", "application-secret.yml",
                 "application-secrets.properties", "settings.Credentials.json", "secrets.yaml.bak", "local.env")
        for name in names:
            (self.source / name).write_text("not-a-real-secret\n")
        subprocess.run(["git", "-C", str(self.root), "add", "--", "src"], check=True, capture_output=True)
        files = self.by_path(self.scan(includes=("src", "src/.env")))
        for name in names:
            self.assertEqual(files["src/" + name].reason, "sensitive_filename")
            self.assertIsNone(files["src/" + name].size)
        self.assertEqual(self.by_path(self.scan())[".oneploom"].reason, "private_directory")

    def test_deleted_tracked_file_is_missing_not_success_or_silent_omission(self):
        (self.source / "core.py").unlink()
        self.assertEqual(self.by_path(self.scan())["src/core.py"].status, SourceStatus.MISSING)

    def test_unresolved_git_conflict_is_not_available_source(self):
        def git(*args, input=None):
            return subprocess.run(["git", "-C", str(self.root), *args], input=input,
                                  check=True, capture_output=True).stdout
        before = git("hash-object", "-w", "--stdin", input=b"before\n").strip()
        after = git("hash-object", "-w", "--stdin", input=b"other\n").strip()
        git("update-index", "--index-info", input=(b"0 " + b"0" * 40 + b"\tsrc/core.py\n"
             + b"100644 " + before + b" 2\tsrc/core.py\n" + b"100644 " + after + b" 3\tsrc/core.py\n"))
        item = self.by_path(self.scan())["src/core.py"]
        self.assertEqual(item.reason, "git_conflict")
        self.assertEqual(item.status, SourceStatus.EXCLUDED)

    def test_internal_wiki_is_not_duplicated_as_code(self):
        wiki = self.root / "docs"
        wiki.mkdir()
        (wiki / "requirements.md").write_text("# Requirements\n")
        result = collect_sources(self.root, wiki, cwd=self.root)
        self.assertNotIn("docs/requirements.md", self.by_path(result))
        self.assertEqual(set(self.by_path(result, "wiki")), {"requirements.md"})

    def test_plain_local_wiki_and_git_wiki_preserve_originals(self):
        before = self.files()
        result = self.scan()
        self.assertEqual(set(self.by_path(result, "wiki")), {"map.json"})
        self.assertEqual(self.files(), before)
        subprocess.run(["git", "init", "--quiet", str(self.wiki)], check=True, capture_output=True)
        (self.wiki / ".gitignore").write_text("private/\n")
        (self.wiki / "private").mkdir()
        (self.wiki / "private/note.md").write_text("private\n")
        result = self.scan()
        self.assertEqual(self.by_path(result, "wiki")["private"].reason, "git_ignored")

    def test_wiki_git_failure_is_not_treated_as_unversioned_directory(self):
        (self.wiki / ".git").write_text("gitdir: missing\n")
        with self.assertRaises(Problem) as caught:
            self.scan()
        self.assertEqual(caught.exception.reason, "wiki_git_unavailable")

    def test_parent_git_environment_does_not_switch_source_repository(self):
        other = self.base / "other"
        other.mkdir()
        subprocess.run(["git", "init", "--quiet", str(other)], check=True, capture_output=True)
        (other / "other.txt").write_text("other\n")
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            self.assertIn("src/core.py", self.by_path(self.scan()))
            self.assertNotIn("other.txt", self.by_path(self.scan()))

    def test_junction_does_not_traverse_outside_wiki(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "hidden.txt").write_text("outside\n")
        link = self.wiki / "linked"
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
        try:
            wiki = self.by_path(self.scan(), "wiki")
            self.assertEqual(wiki["linked"].reason, "linked_path")
            self.assertNotIn("linked/hidden.txt", wiki)
        finally:
            link.rmdir()

    def test_directory_replaced_after_listing_is_not_followed(self):
        from oneploom.wiki import sources
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "hidden.txt").write_text("outside\n")
        selected = self.wiki / "selected"
        selected.mkdir()
        original = self.wiki / "original"
        protected = sources.protected_directory
        changed = False
        def replace_directory(path):
            nonlocal changed
            if path == selected and not changed:
                changed = True
                selected.rename(original)
                subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(selected), str(outside)], check=True, capture_output=True)
            return protected(path)
        try:
            with patch.object(sources, "protected_directory", side_effect=replace_directory):
                wiki = self.by_path(self.scan(), "wiki")
            self.assertEqual(wiki["selected"].status, SourceStatus.UNREADABLE)
            self.assertNotIn("selected/hidden.txt", wiki)
        finally:
            if changed:
                selected.rmdir()
