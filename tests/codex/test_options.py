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

    def parse(self, args):
        return parse_options(args, root=self.root, wiki_root=self.wiki, cwd=self.base)

    def fails(self, reason, args):
        with self.assertRaises(Problem) as error:
            self.parse(args)
        self.assertEqual(error.exception.reason, reason)
        return error.exception

    def test_default_only_adds_project_and_external_wiki(self):
        value = self.parse([])
        self.assertEqual(value.arguments, ("--cd", str(self.root), "--add-dir", str(self.wiki)))
        self.assertEqual(value.query_arguments, ())

    def test_internal_wiki_is_not_added_as_external_root(self):
        wiki = self.root / "docs"; wiki.mkdir()
        value = parse_options([], root=self.root, wiki_root=wiki, cwd=self.base)
        self.assertNotIn("--add-dir", value.arguments)

    def test_model_and_config_are_preserved_without_shell_expansion(self):
        source = ["--model=model-selected", '--config=model_reasoning_effort="high"',
                  '--config=developer_instructions="literal %PATH% & !x!"', "--no-alt-screen"]
        self.assertEqual(list(self.parse(source).arguments[:len(source)]), source)

    def test_relative_paths_are_resolved_from_original_cwd_once(self):
        value = self.parse(["--add-dir=extra", "--cd=" + str(self.root)])
        self.assertEqual(value.arguments, ("--cd", str(self.root), "--add-dir", str(self.extra), "--add-dir", str(self.wiki)))

    def test_same_paths_are_deduplicated_but_host_options_keep_their_order(self):
        value = self.parse(["--add-dir=wiki", "--add-dir=" + str(self.wiki), "--cd=" + str(self.root),
                            "--model=a", "--model=a"])
        self.assertEqual(value.arguments.count("--add-dir"), 1)
        self.assertEqual(value.arguments.count("--cd"), 1)
        self.assertEqual(value.arguments[:2], ("--model=a", "--model=a"))

    def test_other_project_is_never_overridden_by_last_cd(self):
        self.fails("project_mismatch", ["--cd=" + str(self.extra), "--cd=" + str(self.root)])

    def test_codex_owns_permission_and_config_precedence_and_conflicts(self):
        for args in (["--sandbox=workspace-write", '--config=sandbox_mode="read-only"'],
                     ["--model=a", '--config=model="b"'],
                     ["--model=a", "--model=b"], ["--enable=x", "--disable=x"],
                     ["--approve-for-me", "--sandbox=read-only"],
                     ["--sandbox=workspace-write", '--config=default_permissions="minimal"'],
                     ["--dangerously-bypass-approvals-and-sandbox", "--approve-for-me"]):
            with self.subTest(args=args):
                self.assertEqual(self.parse(args).arguments[:len(args)], tuple(args))

    def test_host_options_values_and_invalid_syntax_are_not_whitelisted(self):
        for args in (["--future-option=value", "--future-flag"],
                     ["--model"], ["--model="], ["--search=yes"],
                     ["--include-non-interactive"],
                     ["--sandbox=future-value", "--ask-for-approval=future-policy"]):
            with self.subTest(args=args):
                self.assertEqual(self.parse(args).arguments[:len(args)], tuple(args))

    def test_query_arguments_never_include_model_or_automatic_permission_flags(self):
        value = self.parse(["--model=chosen", "--sandbox=workspace-write", "--profile=user", "--enable=x"])
        self.assertEqual(value.query_arguments, ("--enable=x",))
        self.assertEqual(value.profile, "user")

    def test_bare_values_prompts_subcommands_and_short_options_have_clear_guidance(self):
        for args in (["exec"], ["hi"], ["--", "hi"], ["--model", "exec"],
                     ["--model=a", "exec"], ["--future-option", "value"],
                     ["-C", str(self.extra)], ["-C" + str(self.extra)], ["-m=a"]):
            with self.subTest(args=args):
                error = self.fails("invalid_codex_arguments", args)
                self.assertIn("--model=NAME", str(error))

    def test_remote_and_automatic_resume_are_rejected_in_both_value_forms(self):
        for name in ("--all", "--last", "--worktree", "--remote", "--remote-auth-token-env", "--cloud", "--env"):
            for suffix in ("", "=example"):
                with self.subTest(name=name, suffix=suffix):
                    self.fails("unsupported_codex_arguments", [name + suffix])

    def test_invalid_array_and_control_characters_are_not_echoed(self):
        for args in ([""], ["\x00secret"], [None], ["\ud800"], "--model=a"):
            self.fails("invalid_codex_arguments", args)

    def test_connection_paths_still_require_nonempty_values(self):
        for option in ("--cd", "--add-dir", "--image"):
            for suffix in ("", "="):
                self.fails("invalid_codex_arguments", [option + suffix])

    def test_config_cannot_redirect_the_connected_project(self):
        for key in ("cwd", '"cwd"', "remote.address", "worktree.path", "cloud"):
            self.fails("conflicting_codex_arguments", ["--config=" + key + '= "C:/other"'])

    def test_host_store_and_config_syntax_are_left_to_codex(self):
        for value in ('codex_home="C:/user-choice"', 'sqlite_home="C:/user-state"', "foo", "[x]=1"):
            argument = "--config=" + value
            with self.subTest(value=value):
                self.assertEqual(self.parse([argument]).arguments[0], argument)

    def test_missing_file_and_drive_relative_add_dir_fail(self):
        for path in ("missing", "C:wiki", "\\wiki", "\\\\host\\wiki"):
            self.fails("invalid_runtime_path", ["--add-dir=" + path])

    def test_image_paths_preserve_comma_lists_and_repeated_options_across_cd(self):
        paths = [self.base / "그림 &%.png", self.base / "second.png"]
        for path in paths:
            path.write_bytes(b"synthetic")
        value = self.parse(["--image=" + ",".join(path.name for path in paths), "--image=" + paths[0].name])
        self.assertEqual(value.arguments[:2], ("--image=" + ",".join(map(str, paths)), "--image=" + str(paths[0])))
        self.fails("invalid_codex_image", ["--image=missing.png"])
        self.fails("invalid_codex_image", ["--image=" + paths[0].name + ","])
