import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.harness import bundle
from oneploom.updates.comparison import compare
from oneploom.updates.merge import merge, merge_instructions, text
from .fixtures import DOCS, VERIFY, UpdateFixture


class MergeTests(unittest.TestCase):
    def test_disjoint_changes_keep_user_format_without_conflict_markers(self):
        result = merge("notes", b"a\nb\nc\n", b"\xef\xbb\xbfA\r\nb\r\nc\r\n", b"a\nb\nC\n")
        self.assertEqual(result, b"\xef\xbb\xbfA\r\nb\r\nC\r\n")

    def test_collisions_and_sensitive_input_are_not_copied_into_messages(self):
        for local in (b"local\n", b"password=PRIVATE_VALUE\n"):
            with self.assertRaises(Problem) as caught:
                merge("notes", b"base\n", local, b"incoming\n")
            self.assertNotIn("PRIVATE_VALUE", str(caught.exception))

    def test_only_a_complete_variable_reference_in_an_example_can_be_preserved(self):
        sample = b"Use password=${EXAMPLE_VAR} here.\n"
        self.assertEqual(text("AGENTS.md", sample), sample.decode())
        with self.assertRaises(Problem) as blocked:
            text(".codex/hooks.json", sample)
        self.assertEqual(blocked.exception.reason, "update_content_unsafe")
        for value in (b"PRIVATE_VALUE", b"${EXAMPLE_VAR}PRIVATE_VALUE", b'"${EXAMPLE_VAR} PRIVATE_VALUE"',
                      b"${EXAMPLE_VAR:-PRIVATE_VALUE}", b"${EXAMPLE_VAR} but token=PRIVATE_VALUE"):
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                text("AGENTS.md", b"Use password=" + value)
            self.assertNotIn("PRIVATE_VALUE", str(caught.exception))

    def test_team_controls_writing_during_a_release_update(self):
        previous = bundle.instructions().strip()
        guide, = (line for line in previous.splitlines() if line.startswith("- **글쓰기** ".encode()))
        revised = guide + b" Updated."
        incoming = previous.replace(guide, revised).replace(b"## OnepLoom", b"## Updated OnepLoom")
        installed = b"# Team\n" + previous + b"\n"
        for local in (guide, b"- Team voice", b""):
            with self.subTest(local=local):
                body = installed.replace(guide + b"\n", local + b"\n" if local else b"").replace(b"\n", b"\r\n")
                expected = body.replace(b"## OnepLoom", b"## Updated OnepLoom").replace(guide, revised)
                self.assertEqual(merge_instructions("AGENTS.md", previous, body, incoming, managed=True), (expected, None))

    def test_custom_instructions_ignore_only_optional_writing_changes(self):
        previous = bundle.instructions().strip()
        revised = previous.replace("**글쓰기** ".encode(), "**글쓰기** Revised ".encode())
        team = b"# Team instructions\r\n"
        without_guide = previous.split("- **글쓰기** ".encode())[0].rstrip() + b"\n" + bundle.END.encode()
        for old, new in ((without_guide, previous), (previous, revised)):
            self.assertEqual(merge_instructions("AGENTS.override.md", old, team, new, managed=False), (team, None))
        changed = revised.replace(b"oneploom-verify", b"new-verify")
        result, rules = merge_instructions("AGENTS.override.md", previous, team, changed, managed=False)
        self.assertEqual(result, team)
        self.assertEqual(rules, (without_guide.decode(), without_guide.decode().replace("oneploom-verify", "new-verify")))


@unittest.skipUnless(os.name == "nt", "Windows 파일과 DB")
class ComparisonTests(UpdateFixture, unittest.TestCase):
    def test_optional_git_files_are_not_needed_by_an_independent_project(self):
        with patch.object(bundle, "git_assets", side_effect=FileNotFoundError):
            self.install()
            plan = compare(self.root, self.release)
        self.assertFalse(plan.after)

    def test_only_selected_owned_assets_and_managed_instructions_have_candidates(self):
        self.install()
        current = self.root / DOCS
        current.write_bytes(current.read_bytes() + b"\nTeam\n")
        instructions_path = self.root / "AGENTS.md"
        team = instructions_path.read_bytes() + b"Use `password=${EXAMPLE_VAR}` here.\r\n"
        instructions_path.write_bytes(team)
        original = self.files()
        targets = self.original | {DOCS: self.original[DOCS].replace(b"\n---\n", b"\nextra: true\n---\n", 1),
                                   bundle.EXPLAINER: b"not selected"}
        instructions = bundle.instructions().replace(b"## OnepLoom", b"## Updated OnepLoom")
        with self.distribution(targets), patch.object(bundle, "instructions", return_value=instructions):
            plan = compare(self.root, self.release)
        self.assertEqual(set(plan.after), {DOCS, "AGENTS.md"})
        self.assertTrue(plan.after[DOCS].endswith(b"\nTeam\n"))
        self.assertIn(b"extra: true", plan.after[DOCS])
        self.assertEqual(plan.after["AGENTS.md"], team.replace(b"## OnepLoom", b"## Updated OnepLoom"))
        self.assertNotIn(bundle.EXPLAINER, plan.source["assets"])
        self.assertEqual(original, self.files())

    def test_no_ownership_from_same_names_or_incomplete_source(self):
        for name, body in bundle.assets().items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        self.install()
        with self.assertRaises(Problem) as blocked:
            compare(self.root, self.release)
        self.assertEqual(blocked.exception.reason, "update_baseline_unknown")

    def test_hook_update_preserves_other_handlers_and_does_not_claim_team_entry(self):
        hooks = self.root / ".codex/hooks.json"
        hooks.parent.mkdir()
        hooks.write_bytes(b'{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"custom"}]}]}}')
        self.install()
        before = hooks.read_bytes()
        with patch.dict(bundle.HOOKS, {"SessionStart": ("startup|resume", "session-start")}):
            plan = compare(self.root, self.release)
        self.assertEqual(plan.after[".codex/hooks.json"], before.replace(b"startup|resume|clear|compact|fork", b"startup|resume"))
        self.assertEqual(hooks.read_bytes(), before)

    def test_partial_team_registration_is_not_expanded_over_the_next_update(self):
        config = self.root / ".codex/config.toml"
        config.parent.mkdir()
        original = (b'[[hooks.SessionStart]]\nmatcher="startup"\n[[hooks.SessionStart.hooks]]\n'
                    b'type="command"\ncommand="oneploom followup session-start"\n')
        config.write_bytes(original)
        self.install()
        plan = compare(self.root, self.release)
        self.assertEqual(plan.source["hooks"]["SessionStart"]["matcher"], "resume|clear|compact|fork")
        self.assertNotIn(".codex/hooks.json", plan.after)
        self.assertEqual(config.read_bytes(), original)
        config.write_bytes(original.replace(b"startup", b"startup|fork"))
        with self.assertRaises(Problem):
            compare(self.root, self.release)

    def test_missing_file_and_changed_instruction_priority_are_not_repaired(self):
        self.install()
        override = self.root / "AGENTS.override.md"
        override.write_bytes(b"")
        with self.assertRaises(Problem):
            compare(self.root, self.release)
        override.unlink()
        (self.root / VERIFY).unlink()
        with self.assertRaises(Problem):
            compare(self.root, self.release)
        self.assertFalse((self.root / VERIFY).exists())
