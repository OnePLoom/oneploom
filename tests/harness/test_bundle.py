import json
import shlex
import unittest

from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.harness import bundle


class BundleTests(unittest.TestCase):
    def test_backup_cleanup_skill_separates_preview_and_explicit_input(self):
        body = bundle.assets()[".agents/skills/oneploom-followup/SKILL.md"].decode()
        check, apply, review, confirm = [parse_args(shlex.split(line.replace("ID", "a" * 32))[1:])
                        for line in body.splitlines() if line.startswith("oneploom backup cleanup ")]
        self.assertTrue(check.check and check.json and not check.apply)
        self.assertTrue(apply.apply and apply.json)
        self.assertEqual(apply.identifier, check.identifier)
        self.assertEqual(apply.input, "-")
        self.assertFalse(check.edits or apply.edits)
        self.assertTrue(review.check and review.json and review.edits)
        self.assertTrue(confirm.apply and confirm.json and confirm.edits)
        self.assertEqual(confirm.input, "-")
        with self.assertRaises(Problem):
            parse_args(["backup", "cleanup", "a" * 32, "--edits"])

    def test_connection_skill_uses_chat_input_for_both_steps(self):
        body = bundle.assets()[".agents/skills/oneploom-connect/SKILL.md"].decode()
        commands = [parse_args(shlex.split(line)[1:]) for line in body.splitlines()
                    if line.startswith("oneploom connect ")]
        prepare, apply = commands
        self.assertTrue(prepare.prepare and apply.apply)
        for command in commands:
            self.assertTrue(command.chat and command.json)
            self.assertEqual(command.input, "-")

    def test_document_skill_separates_lookup_from_comparison_and_recording(self):
        body = bundle.assets()[".agents/skills/oneploom-docs/SKILL.md"].decode()
        commands = [parse_args(shlex.split(line.replace("TOKEN", "a" * 64))[1:])
                    for line in body.splitlines() if line.startswith("oneploom docs --role ")]
        lookup, compare, record = commands
        self.assertTrue(lookup.scope)
        self.assertFalse(lookup.code_path)
        self.assertFalse(lookup.changes)
        self.assertIsNone(lookup.record)
        self.assertTrue(compare.code_path)
        self.assertIsNone(compare.record)
        self.assertEqual(record.record, "a" * 64)
        self.assertEqual((compare.role, compare.scope, compare.code_path),
                         (record.role, record.scope, record.code_path))

    def test_restore_skill_explains_changes_and_separates_viewing_from_sending(self):
        body = bundle.assets()[".agents/skills/oneploom-reconstruct/SKILL.md"].decode()
        for instruction in ("--scope PATH --chat --json", "--document", "--requirements", "--exclude",
                            "복원 모델 목록 보여줘", "이번 복원만", "앞으로 이 대화", "Codex 설정에 다시",
                            "--no-history", "--commit-notes", "--set-chat-model", "--approve-analysis",
                            "--continue-analysis", "직접 요청", "--review N --json", "--retry", "이번 재전송",
                            "--recheck 번호", "--input -", "review_ref", "manuscript", "decision_evidence",
                            "--resume --json", "--resume N --json --input -", "번호 없이", "단위와 적용 시점",
                            "continue_batch", "registration.entries", "map.json", "--draft N --json",
                            "--draft N --apply --json --input -", "plan_ref", "실제 승인", "questions",
                            "detail_roles", "remaining", "outside", "질문 도구", "직접 최종 원고",
                            "$OutputEncoding", "UTF8Encoding", "context_action", "set_chat_model",
                            "reset_chat_model", "별도 실행 승인"):
            self.assertIn(instruction, body)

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
        self.assertEqual(actual["hooks"]["SessionStart"][0]["matcher"], "clear|compact|fork")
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
