import base64
from contextlib import redirect_stdout
import io
import hashlib
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from tests.harness.fixtures import prepare, reviewed

from oneploom.harness import bundle, installation, integration
from oneploom.installation import editing
from tests.projects.fixtures import ConnectedFixture


@unittest.skipUnless(os.name == "nt", "Windows 하네스 설치")
class HarnessInstallationTests(ConnectedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf-8")
        self.evidence = {"channel": "terminal", "response": "y"}

    def install(self):
        plan = prepare(self.root)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        return plan

    def test_review_can_reference_the_exclusion_rule_already_protected_by_installation(self):
        rule = self.root / ".gitignore"
        candidate = reviewed(self.root)
        candidate.sources[rule.name] = integration.read_source(self.root, rule.name)[0]
        plan = installation.prepare(self.root, reviewed=candidate)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(rule.read_text(encoding="utf8"), "/.oneploom/\n")
        self.assertTrue((self.root / ".agents/skills/oneploom-docs/SKILL.md").is_file())

    def test_changed_exclusion_evidence_still_prevents_applying_the_review(self):
        rule = self.root / ".gitignore"
        candidate = reviewed(self.root)
        candidate.sources[rule.name] = integration.read_source(self.root, rule.name)[0]
        plan = installation.prepare(self.root, reviewed=candidate)
        rule.write_text("/.oneploom/\n/other/\n", encoding="utf8")
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(caught.exception.reason, "harness_inputs_changed")
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertEqual(rule.read_text(encoding="utf8"), "/.oneploom/\n/other/\n")

    def test_preview_is_read_only_and_unapproved_plan_does_not_create_assets(self):
        before = self.files()
        view = installation.preview(self.root)
        self.assertEqual(view["status"], "analysis_required")
        self.assertEqual(self.files(), before)
        plan = prepare(self.root)
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference())
        self.assertEqual(caught.exception.reason, "harness_confirmation_required")
        self.assertFalse((self.root / "oneploom").exists())
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_explainer_is_opt_in_at_install_and_reuses_user_edits(self):
        path = self.root / bundle.EXPLAINER
        self.assertNotIn(bundle.EXPLAINER, bundle.assets())
        plan = installation.prepare(self.root, reviewed=reviewed(self.root), explainers=True)
        self.assertFalse(path.exists())
        installation.apply(self.root, plan.reference(), evidence=self.evidence, explainers=True)
        self.assertIn("oneploom docs --role explainer", path.read_text(encoding="utf-8"))
        path.write_text("team edit", encoding="utf-8")
        self.assertTrue(installation.prepare(self.root, explainers=True).completed)
        self.assertEqual(path.read_text(encoding="utf-8"), "team edit")
        self.assertEqual(installation.read_installation(self.root).reference(), plan.reference())

    def test_explainer_addition_has_separate_approval_and_preserves_base(self):
        base = self.install()
        path = self.root / bundle.EXPLAINER
        self.assertFalse(path.exists())
        docs = self.root / ".agents/skills/oneploom-docs/SKILL.md"
        docs.write_text("original user docs", encoding="utf-8")
        untouched = [docs, self.root / "AGENTS.md", self.root / ".codex/hooks.json", self.root / bundle.NOTICE]
        before = [p.read_bytes() for p in untouched]
        preview = installation.preview(self.root, explainers=True)
        self.assertEqual(preview["changes"], [{"action": "create", "path": bundle.EXPLAINER}])
        plan = installation.prepare(self.root, explainers=True)
        self.assertNotEqual(base.reference(), plan.reference())
        self.assertFalse(path.exists())
        self.assertEqual(installation.read_installation(self.root).reference(), base.reference())
        self.assert_rejected("harness_plan_changed", lambda: installation.apply(
            self.root, base.reference(), evidence=self.evidence, explainers=True))
        installation.apply(self.root, plan.reference(), evidence=self.evidence, explainers=True)
        self.assertEqual(path.read_bytes(), bundle.assets(explainers=True)[bundle.EXPLAINER])
        self.assertEqual([p.read_bytes() for p in untouched], before)
        self.assertEqual(installation.prepare(self.root, explainers=True).reference(), plan.reference())

    def test_optional_extension_cli_keeps_preview_and_approval_separate(self):
        self.install()
        def invoke(*extra, data=None, expected=0):
            with redirect_stdout(io.StringIO()) as out, patch("sys.stdin", io.StringIO(json.dumps(data))):
                code = main(["init", "--project", str(self.root), "--explainers", "--json", *extra])
                self.assertEqual(code, expected, out.getvalue())
                return json.loads(out.getvalue())

        with patch("oneploom.harness.analysis.analyze", side_effect=AssertionError("unexpected analysis")), \
                patch("oneploom.platforms.windows.paths.local_app_data", side_effect=AssertionError("unexpected registration")):
            self.assertEqual(invoke("--preview")["status"], "available")
            self.assertEqual(invoke(expected=3)["reason"], "extension_plan_required")
            self.assertIsNone(installation.read_installation(self.root, explainers=True))
            plan = invoke("--prepare")
            self.assertIsNone(plan["review"])
            self.assertFalse((self.root / bundle.EXPLAINER).exists())
            result = invoke("--apply", "--input", "-", data={"plan_ref": plan["plan_ref"], "evidence": self.evidence})
            self.assertIn("$oneploom-explain", result["message"])
            self.assertEqual(invoke()["status"], "ready")

    def test_preserved_docs_skill_is_checked_before_adding_explainer(self):
        self.install()
        plan = installation.prepare(self.root, explainers=True)
        docs = self.root / ".agents/skills/oneploom-docs/SKILL.md"
        docs.write_bytes(b"later version")
        self.assert_rejected("harness_inputs_changed", lambda: installation.apply(
            self.root, plan.reference(), evidence=self.evidence, explainers=True))
        self.assertEqual(docs.read_bytes(), b"later version")
        self.assertFalse((self.root / bundle.EXPLAINER).exists())
        installation.cancel(self.root, plan.reference(), evidence=self.evidence, explainers=True)
        self.assertTrue(installation.read_installation(self.root).completed)
        self.assertIsNone(installation.read_installation(self.root, explainers=True))

    def test_explainer_conflict_preserves_user_skill_and_existing_install(self):
        plan = self.install()
        path = self.root / bundle.EXPLAINER
        path.parent.mkdir()
        path.write_bytes(b"user version")
        self.assert_rejected("explainer_conflict", lambda: installation.prepare(self.root, explainers=True))
        self.assertEqual(path.read_bytes(), b"user version")
        self.assertEqual(installation.prepare(self.root).reference(), plan.reference())

    def test_install_reuses_records_and_keeps_later_user_changes(self):
        plan = self.install()
        for name, body in bundle.assets().items():
            self.assertEqual((self.root / name).read_bytes(), body)
        self.assertTrue(installation.read_installation(self.root).completed)
        instructions = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        for name in ("oneploom-connect", "oneploom-write-tests", "oneploom-verify"):
            self.assertIn(name, instructions)
            skill = self.root / ".agents/skills" / name / "SKILL.md"
            skill.write_bytes(skill.read_bytes() + "\n팀 추가 정책\n".encode())
        before = self.files()
        same = prepare(self.root)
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
        self.assert_rejected("harness_assets_conflict", lambda: prepare(self.root))

    def test_changed_existing_config_stops_before_any_asset_write(self):
        plan = prepare(self.root)
        path = self.root / ".codex/config.toml"
        path.parent.mkdir()
        path.write_bytes(b'model = "changed"')
        self.assert_rejected("harness_inputs_changed", lambda: installation.apply(self.root, plan.reference(), evidence=self.evidence))
        self.assertFalse((self.root / "oneploom").exists())

    def test_cancelled_plan_keeps_history_and_new_plan_uses_changed_files(self):
        first = prepare(self.root)
        agents = self.root / "AGENTS.md"
        agents.write_bytes(b"new user instructions")
        installation.cancel(self.root, first.reference(), evidence=self.evidence)
        self.assertIsNone(installation.read_installation(self.root))
        second = prepare(self.root)
        self.assertNotEqual(first.reference(), second.reference())
        installation.apply(self.root, second.reference(), evidence=self.evidence)
        self.assertTrue(agents.read_bytes().startswith(b"new user instructions"))
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM harness_installations").fetchone(), (2,))
        with self.assertRaises(Problem):
            installation.apply(self.root, first.reference(), evidence=self.evidence)

    def test_cancel_does_not_discard_started_file_application(self):
        plan = prepare(self.root)
        with patch.object(editing, "_write_body", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assert_rejected("harness_apply_started", lambda: installation.cancel(self.root, plan.reference(), evidence=self.evidence))
        self.assertEqual(installation.read_installation(self.root).reference(), plan.reference())

    def test_completed_installation_cannot_be_cancelled(self):
        plan = self.install()
        self.assert_rejected("harness_apply_started", lambda: installation.cancel(self.root, plan.reference(), evidence=self.evidence))

    def test_interruption_after_a_file_write_resumes_same_plan_without_duplicate_assets(self):
        plan = prepare(self.root)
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
        self.assertEqual(prepare(self.root).reference(), plan.reference())
        installation.apply(self.root, plan.reference())
        self.assertTrue(installation.read_installation(self.root).completed)

    def test_partial_file_from_interruption_is_not_overwritten_as_empty_or_finished(self):
        plan = prepare(self.root)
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
        plan = prepare(self.root)
        positions = {c["details"]["path"]: c["position"] for c in plan.scope()["changes"]}
        self.assertEqual(positions[bundle.NOTICE], 0)
        for name in (bundle.NOTICE, bundle.BASE_SKILLS["connect"]):
            with self.subTest(name=name):
                target = self.root / name
                target.parent.mkdir(parents=True)
                target.write_bytes(b"user arrived")
                with self.assertRaises(Problem):
                    installation.apply(self.root, plan.reference(), evidence=self.evidence)
                self.assertEqual(target.read_bytes(), b"user arrived")
                self.assertFalse(installation.read_installation(self.root).completed)
                self.assertEqual({p for p in positions if (self.root / p).exists()}, {name})
                target.unlink()
