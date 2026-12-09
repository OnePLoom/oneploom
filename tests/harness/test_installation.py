import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.harness import bundle, installation
from oneploom.installation import editing
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "Windows 하네스 설치")
class HarnessInstallationTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.old.mkdir()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf-8")
        self.evidence = {"channel": "terminal", "response": "y"}

    def install(self):
        plan = installation.prepare(self.root)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        return plan

    def test_preview_is_read_only_and_unapproved_plan_does_not_create_assets(self):
        before = self.files()
        view = installation.preview(self.root)
        self.assertEqual(view["status"], "preview")
        self.assertEqual(self.files(), before)
        plan = installation.prepare(self.root)
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "harness_confirmation_required")
        self.assertFalse((self.root / "oneploom").exists())
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_install_reuses_records_and_keeps_later_user_changes(self):
        plan = self.install()
        for name, body in bundle.assets().items():
            self.assertEqual((self.root / name).read_bytes(), body)
        self.assertTrue(installation.read_installation(self.root).completed)
        skill = self.root / ".agents/skills/oneploom-verify/SKILL.md"
        skill.write_bytes(skill.read_bytes() + "\n팀 추가 정책\n".encode())
        before = self.files()
        same = installation.prepare(self.root)
        self.assertEqual(same.reference(), plan.reference())
        self.assertTrue(installation.apply(self.root, plan.reference())["reused"])
        self.assertEqual(self.files(), before)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM harness_installations").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM file_edits WHERE result_json IS NULL").fetchone(), (0,))
        self.assertFalse((self.root / "oneploom/install.json").exists())
        self.assertFalse((self.root / "oneploom/cli.py").exists())

    def test_existing_instructions_hook_settings_staged_content_and_private_skill_are_preserved(self):
        agents = self.root / "AGENTS.md"
        original = "# 기존 팀\r\n우선 규칙\r\n".encode()
        agents.write_bytes(original)
        subprocess.run(["git", "-C", str(self.root), "add", "AGENTS.md"], check=True, capture_output=True)
        staged = (self.root / ".git/index").read_bytes()
        agents.write_bytes(original + b"uncommitted\r\n")
        codex = self.root / ".codex"
        codex.mkdir()
        config = codex / "config.toml"
        config.write_bytes(b'model = "user-selected"\n')
        hooks = {"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "other-hook"}]}]}}
        (codex / "hooks.json").write_text(json.dumps(hooks))
        other = self.root / ".agents/skills/personal/SKILL.md"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"private unchanged")
        self.install()
        self.assertTrue(agents.read_bytes().startswith(original + b"uncommitted\r\n"))
        self.assertEqual((self.root / ".git/index").read_bytes(), staged)
        self.assertEqual(config.read_bytes(), b'model = "user-selected"\n')
        self.assertEqual(other.read_bytes(), b"private unchanged")
        self.assertEqual(json.loads((codex / "hooks.json").read_bytes())["hooks"]["SessionStart"][0], hooks["hooks"]["SessionStart"][0])

    def test_existing_override_receives_connection_without_hiding_original(self):
        (self.root / "AGENTS.md").write_bytes(b"original instructions")
        (self.root / "AGENTS.override.md").write_bytes(b"effective instructions")
        self.install()
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), b"original instructions")
        self.assertTrue((self.root / "AGENTS.override.md").read_bytes().startswith(b"effective instructions"))

    def test_existing_complete_team_assets_are_reused_without_claiming_generated_base(self):
        for name, body in bundle.assets().items():
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(body + (b"\n# team change\n" if file.suffix == ".py" else b"\nteam change\n"))
        before = {name: (self.root / name).read_bytes() for name in bundle.assets()}
        plan = self.install()
        self.assertFalse(set(before) & set(plan.scope()["change"]["context"]["candidates"]))
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in before})

    def test_partial_existing_asset_set_does_not_overwrite_or_fill_unknown_ownership(self):
        target = self.root / "oneploom/followup.py"
        target.parent.mkdir()
        target.write_bytes(b"user content")
        self.assert_rejected("harness_assets_conflict", lambda: installation.prepare(self.root))

    def test_changed_existing_config_stops_before_any_asset_write(self):
        plan = installation.prepare(self.root)
        path = self.root / ".codex/config.toml"
        path.parent.mkdir()
        path.write_bytes(b'model = "changed"')
        self.assert_rejected("harness_inputs_changed", lambda: installation.apply(self.root, plan.reference(), evidence=self.evidence))
        self.assertFalse((self.root / "oneploom").exists())

    def test_cancelled_plan_keeps_history_and_new_plan_uses_changed_files(self):
        first = installation.prepare(self.root)
        agents = self.root / "AGENTS.md"
        agents.write_bytes(b"new user instructions")
        installation.cancel(self.root, first.reference(), evidence=self.evidence)
        self.assertIsNone(installation.read_installation(self.root))
        second = installation.prepare(self.root)
        self.assertNotEqual(first.reference(), second.reference())
        installation.apply(self.root, second.reference(), evidence=self.evidence)
        self.assertTrue(agents.read_bytes().startswith(b"new user instructions"))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM harness_installations").fetchone(), (2,))
        with self.assertRaises(Problem):
            installation.apply(self.root, first.reference(), evidence=self.evidence)

    def test_cancel_does_not_discard_started_file_application(self):
        plan = installation.prepare(self.root)
        with patch.object(editing, "_write_body", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assert_rejected("harness_apply_started", lambda: installation.cancel(self.root, plan.reference(), evidence=self.evidence))
        self.assertEqual(installation.read_installation(self.root).reference(), plan.reference())

    def test_completed_installation_cannot_be_cancelled(self):
        plan = self.install()
        self.assert_rejected("harness_apply_started", lambda: installation.cancel(self.root, plan.reference(), evidence=self.evidence))

    def test_interruption_after_a_file_write_resumes_same_plan_without_duplicate_assets(self):
        plan = installation.prepare(self.root)
        write = editing._write_body
        stopped = False
        def interrupt(stream, path, content):
            nonlocal stopped
            result = write(stream, path, content)
            if path.name == "SKILL.md" and not stopped:
                stopped = True
                raise RuntimeError("interrupted after file flush")
            return result
        with patch.object(editing, "_write_body", interrupt), self.assertRaises(RuntimeError):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertFalse(installation.read_installation(self.root).completed)
        self.assertEqual(installation.prepare(self.root).reference(), plan.reference())
        installation.apply(self.root, plan.reference())
        self.assertTrue(installation.read_installation(self.root).completed)

    def test_partial_file_from_interruption_is_not_overwritten_as_empty_or_finished(self):
        plan = installation.prepare(self.root)
        def partial(stream, path, content):
            stream.write(content[:8])
            stream.flush()
            os.fsync(stream.fileno())
            raise RuntimeError("partial write")
        with patch.object(editing, "_write_body", partial), self.assertRaises(RuntimeError):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        before = self.files()
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "edit_recovery_required")
        self.assertEqual(self.files(), before)

    def test_existing_file_inserted_after_approval_is_preserved(self):
        plan = installation.prepare(self.root)
        name = plan.scope()["changes"][0]["details"]["path"]
        target = self.root / name
        target.parent.mkdir(parents=True)
        target.write_bytes(b"user arrived")
        with self.assertRaises(Problem):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(target.read_bytes(), b"user arrived")
        self.assertFalse(installation.read_installation(self.root).completed)
