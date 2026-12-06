import os
from pathlib import Path
import tempfile
import unittest

from oneploom.codex.options import parse_options
from oneploom.errors import Problem


@unittest.skipUnless(os.name == "nt", "Windows 실행 경로")
class OptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-options-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root, self.wiki, self.extra = [self.base / name for name in ("한글 프로젝트 & 100%", "wiki", "extra")]
        for path in (self.root, self.wiki, self.extra):
            path.mkdir()

    def parse(self, args, **kwargs):
        return parse_options(args, root=self.root, wiki_root=self.wiki, cwd=self.base, **kwargs)

    def fails(self, reason, args, **kwargs):
        with self.assertRaises(Problem) as error:
            self.parse(args, **kwargs)
        self.assertEqual(error.exception.reason, reason)

    def test_default_only_adds_project_and_external_wiki(self):
        value = self.parse([])
        self.assertEqual(value.arguments, ("--cd", str(self.root), "--add-dir", str(self.wiki)))
        self.assertEqual(value.query_arguments, ())

    def test_internal_wiki_is_not_added_as_external_root(self):
        wiki = self.root / "docs"; wiki.mkdir()
        value = parse_options([], root=self.root, wiki_root=wiki, cwd=self.base)
        self.assertNotIn("--add-dir", value.arguments)

    def test_model_and_config_are_preserved_without_shell_expansion(self):
        source = ["-m", "model-selected", "-c", 'model_reasoning_effort="high"',
                  "--config", 'developer_instructions="literal %PATH% & !x!"', "--no-alt-screen"]
        self.assertEqual(list(self.parse(source).arguments[:len(source)]), source)

    def test_relative_paths_are_resolved_from_original_cwd_once(self):
        value = self.parse(["--add-dir", "extra", "--cd", str(self.root)])
        self.assertEqual(value.arguments, ("--cd", str(self.root), "--add-dir", str(self.extra), "--add-dir", str(self.wiki)))

    def test_same_paths_are_deduplicated_but_host_options_keep_their_order(self):
        value = self.parse(["--add-dir", "wiki", "--add-dir=" + str(self.wiki), "-C" + str(self.root),
                            "--model=a", "-ma"])
        self.assertEqual(value.arguments.count("--add-dir"), 1)
        self.assertEqual(value.arguments.count("--cd"), 1)
        self.assertIn("--model=a", value.arguments)
        self.assertEqual(value.arguments[:2], ("--model=a", "-ma"))

    def test_other_project_is_never_overridden_by_last_cd(self):
        self.fails("project_mismatch", ["--cd", str(self.extra), "--cd", str(self.root)])

    def test_codex_owns_permission_and_config_precedence_and_conflicts(self):
        for args in (["-s", "workspace-write", "-c", 'sandbox_mode="read-only"'],
                     ["-m", "a", "-c", 'model="b"'],
                     ["--model", "a", "--model", "b"], ["--enable", "x", "--disable", "x"],
                     ["--approve-for-me", "--sandbox", "read-only"],
                     ["--sandbox", "workspace-write", "-c", 'default_permissions="minimal"'],
                     ["--dangerously-bypass-approvals-and-sandbox", "--approve-for-me"]):
            with self.subTest(args=args):
                self.assertEqual(self.parse(args).arguments[:len(args)], tuple(args))

    def test_host_values_are_not_limited_to_one_codex_version(self):
        args = ["--sandbox", "future-value", "--ask-for-approval", "future-policy",
                "--config", 'default_permissions="custom-user-profile"']
        self.assertEqual(self.parse(args).arguments[:len(args)], tuple(args))

    def test_query_arguments_never_include_model_or_automatic_permission_flags(self):
        value = self.parse(["-m", "chosen", "-s", "workspace-write", "--profile", "user", "--enable", "x"])
        self.assertEqual(value.query_arguments, ("--enable", "x"))
        self.assertEqual(value.profile, "user")

    def test_prompt_subcommand_remote_and_automatic_resume_are_rejected(self):
        for args in (["exec"], ["hi"], ["--", "hi"], ["--all"], ["--last"], ["--worktree"],
                     ["--remote", "ws://remote"], ["--cloud"], ["--future-mode"]):
            self.fails("unsupported_codex_arguments", args)

    def test_resume_specific_option_does_not_change_default_start(self):
        self.fails("invalid_codex_arguments", ["--include-non-interactive"])
        self.assertIn("--include-non-interactive", self.parse(["--include-non-interactive"], resume=True).arguments)

    def test_invalid_option_values_and_input_do_not_echo_secrets(self):
        for args in (["--model"], ["--model="], ["--model", "--search"], ["--search=yes"], ["\x00secret"], [None], ["\ud800"]):
            self.fails("invalid_codex_arguments", args)

    def test_config_cannot_redirect_the_connected_project(self):
        for key in ("cwd", '"cwd"', "remote.address", "worktree.path", "cloud"):
            self.fails("conflicting_codex_arguments", ["-c", key + '="C:/other"'])

    def test_host_store_and_config_syntax_are_left_to_codex(self):
        for value in ('codex_home="C:/user-choice"', 'sqlite_home="C:/user-state"', "foo", "[x]=1"):
            with self.subTest(value=value):
                self.assertEqual(self.parse(["-c", value]).arguments[:2], ("-c", value))

    def test_missing_file_and_drive_relative_add_dir_fail(self):
        for path in ("missing", "C:wiki", "\\wiki", "\\\\host\\wiki"):
            self.fails("invalid_runtime_path", ["--add-dir", path])

    def test_image_paths_preserve_files_across_cd(self):
        paths = [self.base / "그림 &%.png", self.base / "second.png"]
        for path in paths:
            path.write_bytes(b"synthetic")
        value = self.parse(["-i", paths[0].name, paths[1].name])
        self.assertEqual(value.arguments[:4], ("--image", str(paths[0]), "--image", str(paths[1])))
        self.fails("invalid_codex_image", ["--image", "missing.png"])
