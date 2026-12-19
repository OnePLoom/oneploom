"""선택 경로와 실제 Git/로컬 WIKI 목록의 차이를 Windows 파일로 검증한다."""

import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.git import GitQuery
from oneploom.wiki.sources import SourceStatus, collect_sources
from tests.projects.fixtures import ConnectionFixture
from tests.test_file_rename import set_junction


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

    def test_explicit_scope_does_not_follow_an_ignored_junction_to_a_different_directory(self):
        link = self.root / "cache" / "shortcut"
        link.mkdir(parents=True)
        set_junction(link, self.source)
        self.addCleanup(set_junction, link)
        for path in (link, link / "core.py"):
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                self.scan(includes=(str(path),))
            self.assertEqual(caught.exception.reason, "invalid_source_scope")
        result = self.scan(includes=("src/core.py",), excludes=("later/new.md",))
        self.assertEqual(result.includes, ("src/core.py",))
        self.assertEqual(result.excludes, ("later/new.md",))
        self.assertEqual(self.by_path(result)["src/core.py"].status, SourceStatus.AVAILABLE)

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

    def test_only_selected_tracked_names_are_checked_with_nested_ignore_exceptions(self):
        other = self.root / "src_extra"
        other.mkdir()
        (other / "public.py").write_bytes(b"other")
        folder = self.source / "공통 모듈"
        folder.mkdir()
        for name in ("public.py", "skip[1].py", "-private.py"):
            (folder / name).write_bytes(b"part")
        subprocess.run(["git", "-C", str(self.root), "add", "-f", "--", "src", "src_extra"],
                       check=True, capture_output=True)
        (folder / ".gitignore").write_bytes(b"*.py\n!public.py\n")
        received = []
        original = GitQuery.run

        def inspect(query, *args, **kwargs):
            if args[0] == "check-ignore" and query.directory == self.root:
                received.extend(kwargs["input"].decode().split("\0")[:-1])
            return original(query, *args, **kwargs)

        with patch.object(GitQuery, "run", inspect):
            files = self.by_path(self.scan(includes=("src/공통 모듈",)))
        self.assertCountEqual(received, ["src/공통 모듈/" + name for name in ("public.py", "skip[1].py", "-private.py")])
        self.assertEqual(files["src/공통 모듈/public.py"].status, SourceStatus.AVAILABLE)
        self.assertEqual(files["src/공통 모듈/skip[1].py"].reason, "git_ignored")
        self.assertEqual(files["src/공통 모듈/-private.py"].reason, "git_ignored")
        self.assertNotIn("src_extra/public.py", files)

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

    def test_private_parent_stays_excluded_for_tracked_code_and_wiki(self):
        path = ".ENV.local/sub/notes.md"
        for base in (self.root, self.wiki):
            item = base / path
            item.parent.mkdir(parents=True)
            item.write_text("local only")
        subprocess.run(["git", "-C", str(self.root), "add", "--", path], check=True, capture_output=True)
        result = self.scan(includes=(path,))
        self.assertEqual(self.by_path(result)[path].reason, "private_directory")
        self.assertNotIn(path, self.by_path(result, "wiki"))
        subprocess.run(["git", "init", "--quiet", str(self.wiki)], check=True, capture_output=True)
        self.assertEqual(self.by_path(self.scan(), "wiki")[path].reason, "private_directory")

    def test_deleted_tracked_file_is_missing_not_success_or_silent_omission(self):
        (self.source / "core.py").unlink()
        self.assertEqual(self.by_path(self.scan())["src/core.py"].status, SourceStatus.MISSING)

    def test_index_excludes_gitlinks_link_placeholders_and_sparse_paths(self):
        def git(*args, input=None):
            return subprocess.run(["git", "-C", str(self.root), *args], input=input, check=True,
                                  capture_output=True).stdout
        blob = git("hash-object", "-w", "--stdin", input=b"../folder").strip()
        git("update-index", "--index-info", input=b"120000 " + blob + b"\tsrc/alias\n160000 "
            + b"1" * len(blob) + b"\tsrc/other\n")
        # core.symlinks=false에서는 링크가 가리키는 경로가 일반 파일처럼 보인다.
        (self.source / "alias").write_bytes(b"../folder")
        git("update-index", "--skip-worktree", "src/core.py")
        (self.source / "core.py").unlink()
        files = self.by_path(self.scan())
        self.assertEqual(files["src/test_core.py"].status, SourceStatus.AVAILABLE)
        for name, reason in (("alias", "linked_path"), ("other", "nested_repository"),
                             ("core.py", "git_skip_worktree")):
            entry = files["src/" + name]
            self.assertEqual((entry.reason, entry.status, entry.size), (reason, SourceStatus.EXCLUDED, None))
        targeted = self.by_path(self.scan(includes=("src/alias",)))
        self.assertEqual(targeted["src/alias"].reason, "linked_path")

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
