from contextlib import redirect_stdout
import io
import json
import os
import unittest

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
            for mode in ("status", "mark", "pre-compact"):
                with self.subTest(mode=mode), self.assertRaises(Problem) as caught:
                    self.invoke(mode)
                self.assertEqual(caught.exception.reason, "file_busy")
        self.assertFalse((self.folder / "precompact.json").exists())
        self.assertEqual(self.invoke("status"), {"status": "stale"})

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
        changed = b'def main(mode, root):\n    print(\'{"custom": true}\')\n    return 0\n'
        script.write_bytes(changed)
        self.assertEqual(self.invoke("status"), {"custom": True})
        self.assertEqual(script.read_bytes(), changed)

    def test_invalid_json_does_not_replace_snapshot_or_claim_marked(self):
        (self.folder / "active.md").write_bytes(b"work")
        (self.folder / "scope.json").write_bytes(b'{"code":[],"code":["source.py"]}')
        with self.assertRaises(Problem):
            self.invoke("mark")
        self.assertFalse((self.folder / "marker.json").exists())
