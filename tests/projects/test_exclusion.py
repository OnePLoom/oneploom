"""실제 Windows Git의 제외 해석과 조회 중 원본 보호를 확인한다."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.exclusion import protected_state_exclusion


@unittest.skipUnless(os.name == "nt", "실제 Windows Git 제외 검사")
class StateExclusionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-exclusion-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "프로젝트 # 10%"
        self.root.mkdir()
        self.git("init", "--quiet")
        self.area = self.root / ".oneploom"
        (self.area / "state").mkdir(parents=True)
        self.rules = self.root / ".gitignore"
        self.rules.write_text("# 기존 규칙\n/.oneploom/\n", encoding="utf8")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, check=True)

    def snapshot(self):
        return {str(p.relative_to(self.base)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.base.rglob("*") if p.is_file()}

    def inspect(self):
        with protected_state_exclusion(self.root):
            pass

    def assert_rejected(self, reason):
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.inspect()
        self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
        self.assertEqual(self.snapshot(), before)

    def test_shared_directory_exclusion_preserves_all_files_and_index(self):
        self.git("add", ".gitignore")
        before = self.snapshot()
        self.inspect()
        self.assertEqual(self.snapshot(), before)

    def test_directory_rule_does_not_have_to_use_exact_installer_spelling(self):
        self.rules.write_text(".oneploom/\n", encoding="utf8")
        self.inspect()

    def test_ignored_parent_prevents_child_reinclusion(self):
        self.rules.write_text("/.oneploom/\n!/.oneploom/state/state.db\n", encoding="utf8")
        self.inspect()

    def test_parent_reinclusion_is_not_treated_as_successful_exclusion(self):
        self.rules.write_text("/.oneploom/\n!/.oneploom/\n", encoding="utf8")
        self.assert_rejected("state_exclusion_required")

    def test_children_only_rule_does_not_exclude_whole_state_folder(self):
        self.rules.write_text("/.oneploom/*\n", encoding="utf8")
        self.assert_rejected("state_exclusion_required")

    def test_missing_rule_does_not_write_a_rule(self):
        self.rules.write_text("# preserved\n", encoding="utf8")
        self.assert_rejected("state_exclusion_required")

    def test_missing_ignore_file_is_not_created(self):
        self.rules.unlink()
        self.assert_rejected("state_exclusion_required")

    def test_missing_state_folder_is_not_created(self):
        self.area.rename(self.root / "kept")
        self.assert_rejected("state_exclusion_required")

    def test_file_in_place_of_state_folder_is_preserved(self):
        self.area.rename(self.root / "kept")
        self.area.write_text("PRIVATE_VALUE", encoding="utf8")
        self.assert_rejected("unsupported_state_location")

    def test_local_exclude_is_not_shared_exclusion(self):
        self.rules.write_text("# preserved\n", encoding="utf8")
        (self.root / ".git/info/exclude").write_text("/.oneploom/\n", encoding="utf8")
        self.assert_rejected("state_exclusion_required")

    def test_external_excludes_file_is_not_shared_exclusion(self):
        self.rules.write_text("# preserved\n", encoding="utf8")
        external = self.base / "outside-ignore"
        external.write_text("/.oneploom/\n", encoding="utf8")
        self.git("config", "--local", "core.excludesFile", str(external))
        self.assert_rejected("state_exclusion_required")

    def test_forced_tracked_state_file_is_detected_despite_ignore_rule(self):
        (self.area / "state/private.db").write_text("PRIVATE_VALUE", encoding="utf8")
        self.git("add", "-f", ".oneploom/state/private.db")
        self.assert_rejected("state_files_tracked")

    def test_deleted_but_indexed_state_file_is_still_tracked(self):
        value = self.area / "state/private.db"
        value.write_text("PRIVATE_VALUE", encoding="utf8")
        self.git("add", "-f", ".oneploom/state/private.db")
        value.unlink()
        self.assert_rejected("state_files_tracked")

    def test_case_variant_index_path_is_still_tracked_on_windows(self):
        upper = self.root / ".ONEPLOOM"
        self.area.rename(upper)
        (upper / "state/private.db").write_text("PRIVATE_VALUE", encoding="utf8")
        self.git("add", "-f", ".ONEPLOOM/state/private.db")
        self.assert_rejected("state_files_tracked")

    def test_inherited_pathspec_controls_cannot_hide_tracked_state(self):
        (self.area / "state/private.db").write_text("PRIVATE_VALUE", encoding="utf8")
        self.git("add", "-f", ".oneploom/state/private.db")
        for name in ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "1"}):
                self.assert_rejected("state_files_tracked")

    def test_index_query_failure_does_not_fall_through_to_ignore_success(self):
        original = subprocess.run
        def fail(args, **kwargs):
            if "ls-files" in args:
                raise subprocess.CalledProcessError(128, args, stderr=b"PRIVATE_VALUE")
            return original(args, **kwargs)
        with patch("oneploom.projects.exclusion.subprocess.run", side_effect=fail):
            self.assert_rejected("state_git_lookup_failed")

    def test_other_repository_environment_does_not_redirect_queries(self):
        other = self.base / "other"
        self.git("init", "--quiet", str(other))
        before = self.snapshot()
        values = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                  "GIT_INDEX_FILE": str(other / "foreign-index")}
        with patch.dict(os.environ, values):
            self.inspect()
            self.assertEqual({k: os.environ[k] for k in values}, values)
        self.assertEqual(self.snapshot(), before)

    def test_linked_worktree_uses_its_own_index(self):
        self.git("add", ".gitignore")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        linked = self.base / "linked"
        self.git("worktree", "add", "--detach", str(linked))
        (linked / ".oneploom/state").mkdir(parents=True)
        before = self.snapshot()
        with protected_state_exclusion(linked):
            pass
        self.assertEqual(self.snapshot(), before)

    def test_rules_allow_reads_but_block_write_and_replace_until_release(self):
        replacement = self.base / "replacement"
        replacement.write_text("new", encoding="utf8")
        before = self.snapshot()
        with protected_state_exclusion(self.root):
            self.assertIn("/.oneploom/", self.rules.read_text(encoding="utf8"))
            with self.assertRaises(OSError):
                self.rules.write_text("changed", encoding="utf8")
            with self.assertRaises(OSError):
                os.replace(replacement, self.rules)
        self.assertEqual(self.snapshot(), before)
        self.rules.write_text("# released\n", encoding="utf8")

    def test_interruption_releases_protection_without_changing_rules(self):
        before = self.snapshot()
        with self.assertRaises(KeyboardInterrupt):
            with protected_state_exclusion(self.root):
                raise KeyboardInterrupt()
        self.assertEqual(self.snapshot(), before)
        self.rules.write_text("# released\n", encoding="utf8")

    def test_git_error_is_not_reported_as_excluded(self):
        original = subprocess.run
        def fail(args, **kwargs):
            if "check-ignore" in args:
                return subprocess.CompletedProcess(args, 128, b"", b"PRIVATE_VALUE")
            return original(args, **kwargs)
        with patch("oneploom.projects.exclusion.subprocess.run", side_effect=fail):
            self.assert_rejected("state_git_lookup_failed")

    def test_invalid_result_shapes_are_rejected(self):
        original = subprocess.run
        valid = b".gitignore\x001\x00/.oneploom/\x00.oneploom\x00.gitignore\x001\x00/.oneploom/\x00.oneploom/state/state.db\x00"
        for payload in (b"\xff", b"", valid[:-1], valid.replace(b"state.db", b"other.db"),
                        valid.replace(b"\x001\x00", b"\x00-1\x00")):
            with self.subTest(payload=payload):
                def malformed(args, **kwargs):
                    if "check-ignore" in args:
                        return subprocess.CompletedProcess(args, 0, payload, b"")
                    return original(args, **kwargs)
                with patch("oneploom.projects.exclusion.subprocess.run", side_effect=malformed):
                    self.assert_rejected("state_git_lookup_failed")

    def test_junction_state_folder_is_not_followed(self):
        kept = self.root / "kept"
        self.area.rename(kept)
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(self.area), str(kept)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.addCleanup(self.area.rmdir)
        self.assert_rejected("unsupported_state_location")

    def test_hardlinked_ignore_file_is_rejected(self):
        os.link(self.rules, self.base / "linked-ignore")
        with self.assertRaises(Problem):
            self.inspect()

    def test_subdirectory_is_not_silently_promoted_to_project(self):
        self.root = self.area
        self.assert_rejected("project_mismatch")
