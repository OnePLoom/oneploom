import json
import os
import unittest

from oneploom.errors import Problem
from oneploom.harness import bundle
from oneploom.updates.comparison import HANDLER, HOOKS
from oneploom.updates.detach import compare_detach
from .fixtures import DOCS, UpdateFixture


@unittest.skipUnless(os.name == "nt", "Windows 설치 사본")
class DetachPlanTests(UpdateFixture, unittest.TestCase):
    def test_detach_preserves_the_spelling_and_order_of_later_team_edits(self):
        path = self.root / HOOKS
        path.parent.mkdir(exist_ok=True)
        before = b'\xef\xbb\xbf{\r\n "hooks" : { "SessionStart" : [] }, "user" : 1.0\r\n}\r\n'
        path.write_bytes(before)
        self.install()
        team = b'{"hooks" : [ {"type" : "command", "command" : "notify"} ]}'
        saved = path.read_bytes().replace(b'"SessionStart" : [', b'"SessionStart" : [' + team + b',')
        path.write_bytes(saved)
        plan = compare_detach(self.root)
        self.assertEqual(plan.after[HOOKS], before.replace(b'[]', b'[' + team + b']'))
        self.assertEqual(path.read_bytes(), saved)

    def test_shared_files_and_later_edits(self):
        hooks = self.root / HOOKS
        hooks.parent.mkdir(exist_ok=True)
        hooks.write_bytes(b'{"hooks":{"Stop":[]}}')
        self.install(explainers=True)
        instructions = self.root / "AGENTS.md"
        instructions.write_bytes(instructions.read_bytes() + b"Team addition\r\n")
        value = json.loads(hooks.read_bytes())
        value["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "custom"}]})
        hooks.write_text(json.dumps(value), encoding="utf8")
        plan = compare_detach(self.root)
        self.assertEqual(plan.after["AGENTS.md"], b"# Team\r\nTeam addition\r\n")
        self.assertEqual(json.loads(plan.after[HOOKS]), {"hooks": {"Stop": value["hooks"]["Stop"]}})
        self.assertIsNone(plan.after[bundle.EXPLAINER])
        self.assertIsNone(plan.after[HANDLER])
        self.assertIn(bundle.BEGIN.encode(), instructions.read_bytes())

    def test_unsafe_team_content_is_not_an_ownership_conflict(self):
        self.install()
        source = self.root / "AGENTS.md"
        content = source.read_bytes() + b"password=PRIVATE_VALUE\r\n"
        source.write_bytes(content)
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as blocked:
            compare_detach(self.root)
        self.assertEqual(blocked.exception.reason, "detach_content_unsafe")
        self.assertNotIn("PRIVATE_VALUE", str(blocked.exception))
        self.assertEqual((source.read_bytes(), self.path.read_bytes()), (content, before))

    def test_reused_team_assets_are_not_owned(self):
        for name, body in bundle.assets().items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        self.install()
        self.assertEqual(set(compare_detach(self.root).after), {"AGENTS.md", HOOKS})
        self.assertEqual((self.root / bundle.NOTICE).read_bytes(), bundle.notice(None))

    def test_team_notice_is_reused_verbatim_without_acquiring_ownership(self):
        path = self.root / bundle.NOTICE
        path.parent.mkdir()
        team = bundle.notice(None).replace(b"\n", b"\r\n")
        path.write_bytes(team)
        self.install()
        self.assertNotIn(bundle.NOTICE, compare_detach(self.root).after)
        self.assertEqual(path.read_bytes(), team)

    def test_detach_keeps_replaced_or_edited_notice_and_any_copy_needed_by_a_shared_skill(self):
        self.install()
        path = self.root / bundle.NOTICE
        original = path.read_bytes()
        path.write_bytes(b"team changes")
        self.assertNotIn(bundle.NOTICE, compare_detach(self.root).after)
        path.write_bytes(original)
        skill = self.root / bundle.EXPLAINER
        skill.parent.mkdir(parents=True)
        skill.write_bytes(self.original[bundle.EXPLAINER])
        self.assertNotIn(bundle.NOTICE, compare_detach(self.root).after)
        skill.unlink()
        path.rename(path.with_name("old"))
        path.write_bytes(original)
        self.assertNotIn(bundle.NOTICE, compare_detach(self.root).after)

    def test_same_name_replacement_and_customization_stop_planning(self):
        self.install()
        path = self.root / DOCS
        path.write_bytes(self.original[DOCS] + b"Team edit")
        with self.assertRaisesRegex(Problem, "SKILL.md"):
            compare_detach(self.root)
        path.rename(path.with_name("team.md"))
        path.write_bytes(self.original[DOCS])
        with self.assertRaisesRegex(Problem, "SKILL.md"):
            compare_detach(self.root)
        self.assertTrue((self.root / HANDLER).is_file())

    def test_user_hook_must_keep_its_handler(self):
        config = self.root / ".codex/config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_bytes(b'[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype="command"\ncommand="oneploom followup session-start"\n')
        self.install()
        with self.assertRaisesRegex(Problem, "처리기"):
            compare_detach(self.root)
