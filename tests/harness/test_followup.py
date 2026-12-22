from contextlib import redirect_stdout
import io
import json
import os
import unittest

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.platforms.windows.files import protected_file
from tests.harness.fixtures import prepare

from oneploom.harness import followup, installation
from tests.projects.fixtures import ConnectedFixture


@unittest.skipUnless(os.name == "nt", "Windows 프로젝트 복구")
class FollowupTests(ConnectedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf-8")
        plan = prepare(self.root)
        installation.apply(self.root, plan.reference(), evidence={"channel": "terminal", "response": "y"})
        self.folder = self.root / ".oneploom/followup"

    def invoke(self, mode):
        out = io.StringIO()
        with redirect_stdout(out):
            result = followup.run(self.root, mode)
        self.assertEqual(result, 0)
        return json.loads(out.getvalue())

    def command(self, mode, expected=0):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["followup", mode, "--project", str(self.root)]), expected)
        return json.loads(output.getvalue())

    def test_no_active_emits_no_context_and_does_not_create_work_records(self):
        before = self.files()
        self.assertEqual(self.invoke("session-start"), {"continue": True})
        self.assertEqual(self.invoke("post-compact"), {"continue": True})
        self.assertEqual(self.invoke("pre-compact"), {"continue": True})
        self.assertEqual(self.files(), before)

    def test_short_active_and_scope_recover_code_and_external_wiki_without_sending_bodies(self):
        active = self.folder / "active.md"
        active.write_text("# 목표\nPRIVATE_BODY_KEEP_LOCAL\n", encoding="utf-8")
        (self.root / "source.py").write_bytes(b"original")
        (self.old / "rules.md").write_bytes(b"wiki rule")
        scope = self.folder / "scope.json"
        scope.write_text(json.dumps({"code": ["source.py"], "wiki": ["rules.md"]}))
        self.assertEqual(self.invoke("mark"), {"status": "marked"})
        self.assertEqual(self.invoke("status"), {"status": "current"})
        start = self.invoke("session-start")
        self.assertEqual(start["hookSpecificOutput"]["additionalContext"], start["systemMessage"])
        self.assertIn(".oneploom/followup/active.md", start["systemMessage"])
        self.assertNotIn("PRIVATE_BODY_KEEP_LOCAL", json.dumps(start))
        self.assertEqual(self.invoke("pre-compact"), {"continue": True})
        self.assertFalse((self.folder / "precompact.json").exists())
        (self.old / "rules.md").write_bytes(b"new rule")
        self.assertEqual(self.invoke("status"), {"status": "stale"})
        result = self.invoke("pre-compact")
        self.assertTrue(result["continue"])
        snapshot = json.loads((self.folder / "precompact.json").read_bytes())
        self.assertIn("wiki:rules.md", snapshot["observation"]["files"])
        for mode in ("post-compact", "session-start"):
            response = self.invoke(mode)
            self.assertIn(".oneploom/followup/active.md", response["systemMessage"])
            self.assertNotIn("PRIVATE_BODY_KEEP_LOCAL", json.dumps(response))
        self.assertEqual(active.read_text(encoding="utf-8"), "# 목표\nPRIVATE_BODY_KEEP_LOCAL\n")

    def test_locked_wiki_allows_reminders_but_cannot_confirm_recovery(self):
        (self.folder / "active.md").write_bytes(b"work")
        (self.folder / "scope.json").write_text('{"wiki":["rules.md"]}')
        rules = self.old / "rules.md"
        rules.write_bytes(b"original")
        self.invoke("mark")
        rules.write_bytes(b"edited")
        with protected_file(rules):
            for mode in ("post-compact", "session-start"):
                reminder = self.invoke(mode)
                self.assertTrue(reminder["continue"])
                self.assertIn("active.md", reminder["systemMessage"])
            for mode in ("status", "mark"):
                with self.subTest(mode=mode):
                    self.assertEqual(self.command(mode, expected=1)["reason"], "file_busy")
            response = self.command("pre-compact")
            self.assertTrue(response["continue"])
            self.assertIn("file_busy", response["systemMessage"])
            self.assertNotIn("stopReason", response)
        self.assertFalse((self.folder / "precompact.json").exists())
        self.assertEqual(self.invoke("status"), {"status": "stale"})
        self.assertTrue(self.command("pre-compact")["continue"])
        snapshot = self.folder / "precompact.json"
        saved = snapshot.read_bytes()
        rules.write_bytes(b"later edit")
        with protected_file(rules):
            self.assertIn("file_busy", self.command("pre-compact")["systemMessage"])
        self.assertEqual(snapshot.read_bytes(), saved)
        self.assertEqual(self.command("status"), {"status": "stale"})

    def test_unavailable_active_does_not_suggest_a_read_or_stop_a_turn(self):
        active = self.folder / "active.md"
        active.write_bytes(b"local note")
        with protected_file(active):
            for mode in ("post-compact", "session-start"):
                with self.subTest(mode=mode):
                    response = self.command(mode)
                    self.assertTrue(response["continue"])
                    self.assertIn("file_busy", response["systemMessage"])
                    self.assertNotIn("active.md", json.dumps(response))
                    self.assertEqual("hookSpecificOutput" in response, mode == "session-start")
        self.assertIn("active.md", self.command("session-start")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(active.read_bytes(), b"local note")

    def test_removed_and_changed_scope_is_not_validated_by_old_marker(self):
        (self.folder / "active.md").write_bytes(b"work")
        (self.root / "source.py").write_bytes(b"data")
        scope = self.folder / "scope.json"
        scope.write_text('{"code":["source.py"]}')
        self.invoke("mark")
        (self.root / "source.py").unlink()
        self.assertEqual(self.invoke("status"), {"status": "stale"})
        self.invoke("mark")
        scope.write_text('{"code":["../outside.txt"]}')
        with self.assertRaises(Problem) as caught:
            self.invoke("mark")
        self.assertEqual(caught.exception.reason, "followup_scope_invalid")

    def test_user_edited_handler_is_executed_and_not_replaced(self):
        script = self.root / "oneploom/followup.py"
        changed = b'''def main(mode, root):
    if mode == "status":
        print('{"custom": true}')
    else:
        print('{"continue": false, "stopReason": "team"}')
    return 0
'''
        script.write_bytes(changed)
        self.assertEqual(self.invoke("status"), {"custom": True})
        self.assertEqual(self.command("pre-compact"), {"continue": False, "stopReason": "team"})
        self.assertEqual(script.read_bytes(), changed)

    def test_invalid_json_does_not_replace_snapshot_or_claim_marked(self):
        (self.folder / "active.md").write_bytes(b"work")
        (self.folder / "scope.json").write_bytes(b'{"code":[],"code":["source.py"]}')
        with self.assertRaises(Problem):
            self.invoke("mark")
        self.assertFalse((self.folder / "marker.json").exists())
