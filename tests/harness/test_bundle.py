import json
import unittest

from oneploom.errors import Problem
from oneploom.harness import bundle


class BundleTests(unittest.TestCase):
    def test_instructions_preserve_original_bytes_and_user_edits(self):
        before = b"\xef\xbb\xbf# Team\r\nPreserve this line\r\n"
        generated = bundle.instructions(before)
        self.assertTrue(generated.startswith(before))
        edited = generated.replace(b"## OnepLoom", b"## Custom OnepLoom")
        self.assertEqual(bundle.instructions(edited), edited)
        self.assertNotIn(b"\n", generated.replace(b"\r\n", b""))

    def test_incomplete_and_duplicate_managed_regions_are_not_appended(self):
        for body in (bundle.BEGIN, bundle.END, bundle.END + bundle.BEGIN, bundle.BEGIN * 2 + bundle.END):
            with self.subTest(body=body), self.assertRaises(Problem):
                bundle.instructions(body.encode())

    def test_hooks_preserve_unrelated_handlers_and_reuse_inline_registration(self):
        original = {"description": "existing", "future": {"x": 4}, "hooks": {"PreToolUse": [
            {"matcher": "Edit", "hooks": [{"type": "command", "command": "team-check"}]}]}}
        config = b'''[[hooks.SessionStart]]
matcher = "startup|resume"
[[hooks.SessionStart.hooks]]
type = "command"
command = "oneploom followup session-start"
'''
        body = bundle.hooks(json.dumps(original).encode(), config)
        actual = json.loads(body)
        self.assertEqual(actual["hooks"]["PreToolUse"], original["hooks"]["PreToolUse"])
        self.assertEqual(actual["future"], original["future"])
        self.assertNotIn("SessionStart", actual["hooks"])
        self.assertEqual(bundle.hooks(body, config), body)

    def test_duplicate_hook_sources_and_invalid_config_are_not_overwritten(self):
        body = bundle.hooks(None, None)
        repeated = json.loads(body)
        repeated["hooks"]["SessionStart"] *= 2
        for value, config in ((json.dumps(repeated).encode(), None), (b'{"hooks":[],"hooks":{}}', None),
                              (None, b"[hooks\n"), (b"[]", None)):
            with self.subTest(body=value, config=config), self.assertRaises(Problem):
                bundle.hooks(value, config)

    def test_mention_in_an_unrelated_command_does_not_hide_the_actual_hook(self):
        existing = {"matcher": "startup", "hooks": [{"type": "command", "command": "echo oneploom followup session-start"}]}
        result = json.loads(bundle.hooks(json.dumps({"hooks": {"SessionStart": [existing]}}).encode(), None))
        self.assertEqual(result["hooks"]["SessionStart"][0], existing)
        self.assertEqual(len(result["hooks"]["SessionStart"]), 2)

    def test_packaged_templates_have_native_paths_and_conditional_skill_metadata(self):
        assets = bundle.assets()
        for name in bundle.SKILLS:
            body = assets[f".agents/skills/oneploom-{name}/SKILL.md"].decode()
            self.assertTrue(body.startswith("---\nname: oneploom-" + name + "\n"))
            self.assertIn("\ndescription:", body)
        compile(assets["oneploom/followup.py"], "followup.py", "exec")
        self.assertFalse(any(name.startswith(".oneploom/") for name in assets))
