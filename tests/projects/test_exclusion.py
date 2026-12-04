"""실제 Windows Git의 제외 해석과 조회 중 원본 보호를 확인한다."""

import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from oneploom.errors import Problem
from oneploom.projects.exclusion import protected_state_exclusion
from oneploom.platforms.windows.files import candidate_file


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

    def inspect(self, *, prepare=False):
        with protected_state_exclusion(self.root, prepare=prepare):
            pass

    def assert_rejected(self, reason, *, prepare=False):
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.inspect(prepare=prepare)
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

    def test_internal_rules_are_read_without_rewriting_files_or_index(self):
        self.rules.unlink()
        internal = self.area / ".gitignore"
        internal.write_bytes(b"# local state\r\n\r\n*\r\n")
        (self.area / "state/state.db").write_bytes(b"PRIVATE_VALUE")
        before = self.snapshot()
        self.inspect()
        self.assertEqual(self.snapshot(), before)

    def test_existing_internal_rules_are_never_completed_or_overwritten(self):
        self.rules.unlink()
        internal = self.area / ".gitignore"
        for body in (b"", b"state/\n", b"*\n!state.db\n", b"\xff", b"\xef\xbb\xbf*\n"):
            with self.subTest(body=body):
                internal.write_bytes(body)
                self.assert_rejected("state_exclusion_required", prepare=True)

    def test_sufficient_shared_rules_do_not_require_internal_rules(self):
        internal = self.area / ".gitignore"
        internal.write_bytes(b"# unrelated existing file\n")
        before = self.snapshot()
        self.inspect(prepare=True)
        self.assertEqual(self.snapshot(), before)

    def test_explicit_preparation_creates_only_internal_rule_and_preserves_root(self):
        self.rules.write_bytes(b"# existing project rules\r\n*.log\r\n")
        before = self.snapshot()
        self.inspect(prepare=True)
        internal = self.area / ".gitignore"
        self.assertEqual(internal.read_bytes(), b"*\n")
        added = str(internal.relative_to(self.base))
        after = self.snapshot()
        self.assertEqual(set(after) - set(before), {added})
        self.assertEqual({k: v for k, v in after.items() if k != added}, before)

    def test_missing_local_area_is_created_only_by_explicit_preparation(self):
        self.rules.unlink()
        self.area.rename(self.base / "kept")
        self.assert_rejected("state_exclusion_required")
        self.assertFalse(self.area.exists())
        self.inspect(prepare=True)
        self.assertEqual((self.area / ".gitignore").read_bytes(), b"*\n")
        self.assertFalse(self.rules.exists())

    def test_repeated_preparation_preserves_existing_state_and_rule_identity(self):
        self.rules.unlink()
        self.inspect(prepare=True)
        internal = self.area / ".gitignore"
        identity = internal.stat().st_ino
        (self.area / "state/state.db").write_bytes(b"PRIVATE_VALUE")
        before = self.snapshot()
        self.inspect(prepare=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(internal.stat().st_ino, identity)

    def test_unknown_existing_material_is_not_hidden_by_new_rule(self):
        self.rules.unlink()
        for relative in ("local.json", "state/state.db", "extra/kept.txt"):
            with self.subTest(relative=relative):
                item = self.area / relative
                item.parent.mkdir(exist_ok=True)
                item.write_bytes(b"PRIVATE_VALUE")
                self.assert_rejected("state_exclusion_required", prepare=True)
                self.assertFalse((self.area / ".gitignore").exists())
                item.unlink()
                if relative.startswith("extra/"):
                    item.parent.rmdir()

    def test_existing_empty_other_directory_is_not_adopted(self):
        self.rules.unlink()
        (self.area / "another-tool").mkdir()
        self.assert_rejected("state_exclusion_required", prepare=True)

    def test_new_rule_excludes_itself_and_nested_material_from_normal_add(self):
        self.rules.unlink()
        self.inspect(prepare=True)
        (self.area / "state/state.db").write_bytes(b"PRIVATE_VALUE")
        self.git("add", ".")
        self.assertEqual(self.git("ls-files").stdout, b"")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").stdout, b"")

    def test_new_clone_and_worktree_prepare_their_own_private_rule(self):
        self.rules.unlink()
        (self.root / "README.md").write_text("fixture\n", encoding="utf8")
        self.git("add", "README.md")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        self.inspect(prepare=True)
        (self.area / "state/state.db").write_bytes(b"PRIVATE_VALUE")
        before = (self.area / ".gitignore").read_bytes()
        for kind in ("clone", "worktree"):
            with self.subTest(kind=kind):
                destination = self.base / kind
                if kind == "clone":
                    self.git("clone", "--no-hardlinks", str(self.root), str(destination))
                else:
                    self.git("worktree", "add", "--detach", str(destination))
                self.assertFalse((destination / ".oneploom").exists())
                with protected_state_exclusion(destination, prepare=True):
                    self.assertEqual((destination / ".oneploom/.gitignore").read_bytes(), b"*\n")
                    self.assertFalse((destination / ".oneploom/state/state.db").exists())
                result = subprocess.run(["git", "-C", str(destination), "status", "--porcelain",
                                         "--untracked-files=all"], capture_output=True, check=True)
                self.assertEqual(result.stdout, b"")
        self.assertEqual((self.area / ".gitignore").read_bytes(), before)
        self.assertEqual((self.area / "state/state.db").read_bytes(), b"PRIVATE_VALUE")

    def test_force_added_internal_rule_is_rejected_without_untracking(self):
        self.rules.unlink()
        self.inspect(prepare=True)
        self.git("add", "-f", ".oneploom/.gitignore")
        self.assert_rejected("state_files_tracked", prepare=True)

    def test_internal_rule_works_with_parent_reinclusion_and_child_negation(self):
        self.rules.write_text("/.oneploom/\n!/.oneploom/\n", encoding="utf8")
        self.inspect(prepare=True)
        (self.area / "state/.gitignore").write_text("!state.db\n", encoding="utf8")
        (self.area / "state/state.db").write_bytes(b"PRIVATE_VALUE")
        self.inspect()
        self.git("add", ".")
        self.assertEqual(self.git("ls-files").stdout, b".gitignore\n")

    def test_info_exclude_does_not_replace_required_internal_file(self):
        self.rules.unlink()
        (self.root / ".git/info/exclude").write_text("/.oneploom/\n", encoding="utf8")
        self.inspect(prepare=True)
        self.assertEqual((self.area / ".gitignore").read_bytes(), b"*\n")

    def test_internal_rule_is_protected_until_operation_finishes(self):
        self.rules.unlink()
        internal = self.area / ".gitignore"
        with protected_state_exclusion(self.root, prepare=True):
            self.assertEqual(internal.read_bytes(), b"*\n")
            with self.assertRaises(OSError):
                internal.write_bytes(b"changed")
            with self.assertRaises(OSError):
                internal.rename(self.area / "moved")
        internal.write_bytes(b"# released\n")

    def test_deleted_rule_does_not_silently_hide_existing_state_on_retry(self):
        self.rules.unlink()
        self.inspect(prepare=True)
        (self.area / "state/state.db").write_bytes(b"PRIVATE_VALUE")
        (self.area / ".gitignore").unlink()
        self.assert_rejected("state_exclusion_required", prepare=True)

    def test_short_write_leaves_incomplete_file_and_retry_preserves_it(self):
        self.rules.unlink()
        @contextmanager
        def short_write(path):
            with candidate_file(path) as stream:
                wrapped = Mock(wraps=stream)
                wrapped.write.return_value = 0
                yield wrapped
        with patch("oneploom.projects.exclusion.candidate_file", short_write):
            with self.assertRaises(Problem) as caught:
                self.inspect(prepare=True)
        self.assertEqual(caught.exception.reason, "state_exclusion_write_failed")
        self.assertEqual((self.area / ".gitignore").read_bytes(), b"")
        self.assert_rejected("state_exclusion_required", prepare=True)

    def test_flush_failure_is_not_reported_as_ready(self):
        self.rules.unlink()
        with patch("oneploom.projects.exclusion.os.fsync", side_effect=OSError("PRIVATE_VALUE")):
            with self.assertRaises(Problem) as caught:
                self.inspect(prepare=True)
        self.assertEqual(caught.exception.reason, "state_access_failed")
        self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
        self.assertTrue((self.area / ".gitignore").exists())

    def test_replaced_rule_between_creation_and_reopening_is_rejected(self):
        self.rules.unlink()
        @contextmanager
        def replace_after_close(path):
            with candidate_file(path) as stream:
                yield stream
            path.rename(self.base / "preserved-rule")
            path.write_bytes(b"*\n")
        with patch("oneploom.projects.exclusion.candidate_file", replace_after_close):
            with self.assertRaises(Problem) as caught:
                self.inspect(prepare=True)
        self.assertEqual(caught.exception.reason, "state_exclusion_changed")
        self.assertEqual((self.base / "preserved-rule").read_bytes(), b"*\n")
        self.assertEqual((self.area / ".gitignore").read_bytes(), b"*\n")

    def test_git_failure_after_creation_keeps_rule_but_does_not_enter_operation(self):
        self.rules.unlink()
        original = subprocess.run
        def fail(args, **kwargs):
            if "check-ignore" in args and (self.area / ".gitignore").exists():
                return subprocess.CompletedProcess(args, 128, b"", b"PRIVATE_VALUE")
            return original(args, **kwargs)
        with patch("oneploom.projects.exclusion.subprocess.run", side_effect=fail):
            with self.assertRaises(Problem) as caught:
                self.inspect(prepare=True)
        self.assertEqual(caught.exception.reason, "state_git_lookup_failed")
        self.assertEqual((self.area / ".gitignore").read_bytes(), b"*\n")

    def test_process_exit_after_file_reservation_preserves_partial_file(self):
        self.rules.unlink()
        script = '''
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
import os, sys
from oneploom.platforms.windows.files import candidate_file
from oneploom.projects.exclusion import protected_state_exclusion
@contextmanager
def interrupt(path):
    with candidate_file(path) as stream:
        os._exit(29)
        yield stream
with patch("oneploom.projects.exclusion.candidate_file", interrupt):
    with protected_state_exclusion(Path(sys.argv[1]), prepare=True):
        raise AssertionError("must not reach protected operation")
'''
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root)], capture_output=True)
        self.assertEqual(result.returncode, 29, result.stderr)
        self.assertEqual((self.area / ".gitignore").read_bytes(), b"")
        self.assert_rejected("state_exclusion_required", prepare=True)

    def test_invalid_preparation_flag_preserves_files(self):
        for value in (None, 1, "yes"):
            with self.subTest(value=value):
                self.assert_rejected("invalid_connection_request", prepare=value)

    def test_caller_error_is_not_reclassified_as_preparation_failure(self):
        failure = OSError("caller failed")
        with self.assertRaises(OSError) as caught:
            with protected_state_exclusion(self.root):
                raise failure
        self.assertIs(caught.exception, failure)

    def test_hardlinked_internal_rule_is_rejected(self):
        self.rules.unlink()
        internal = self.area / ".gitignore"
        internal.write_bytes(b"*\n")
        os.link(internal, self.base / "kept-rule")
        before = self.snapshot()
        with self.assertRaises(Problem):
            self.inspect(prepare=True)
        self.assertEqual(self.snapshot(), before)
