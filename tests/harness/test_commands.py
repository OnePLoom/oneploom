from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.harness import installation
from oneploom.installation import editing
from tests.projects.fixtures import ConnectRequestFixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


@unittest.skipUnless(os.name == "nt", "Windows 최초 준비 명령")
class InitializationCommandTests(ConnectRequestFixture, unittest.TestCase):
    def invoke(self, args, response="", *, terminal=False):
        stream = Terminal(response) if terminal else io.StringIO(response)
        output = Terminal() if terminal else io.StringIO()
        with patch("sys.stdin", stream), patch.object(Path, "cwd", return_value=self.root), redirect_stdout(output):
            code = main(args)
        return code, output.getvalue()

    def test_init_json_prepares_without_implicit_approval_and_applies_same_reference(self):
        code, out = self.invoke(["init", "--prepare", "--json"])
        self.assertEqual(code, 0, out)
        value = json.loads(out)
        self.assertEqual(value["status"], "prepared")
        self.assertFalse((self.root / "AGENTS.md").exists())
        data = {"plan_ref": value["plan_ref"], "evidence": {"channel": "terminal", "response": "y"}}
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["status"], "ready")

    def test_empty_answer_cancels_and_mixed_case_yes_applies(self):
        code, out = self.invoke(["init"], "\n", terminal=True)
        self.assertEqual(code, 4, out)
        self.assertIn("Enter=취소", out)
        self.assertFalse((self.root / "AGENTS.md").exists())
        code, out = self.invoke(["init"], "YeS\n", terminal=True)
        self.assertEqual(code, 0, out)
        self.assertIn("하네스 파일 준비 [####################] 8/8개", out)
        before = self.files()
        code, out = self.invoke(["init"], "", terminal=True)
        self.assertEqual(code, 0, out)
        self.assertNotIn("[y/n", out)
        self.assertEqual(self.files(), before)

    def test_start_prepares_assets_once_before_codex_and_does_not_launch_on_cancel(self):
        launch = SimpleNamespace(installation=SimpleNamespace(entry_path=Path("C:/Codex/codex.exe")))
        with patch("oneploom.cli.prepare_launch", return_value=launch), patch("oneploom.cli.run_launch", return_value=0) as run:
            code, out = self.invoke(["start"], "n\n", terminal=True)
            self.assertEqual(code, 4, out)
            run.assert_not_called()
            code, out = self.invoke(["start"], "y\n", terminal=True)
            self.assertEqual(code, 0, out)
            run.assert_called_once_with(launch)
            before = self.files()
            code, out = self.invoke(["start"], "", terminal=True)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.files(), before)
            self.assertEqual(run.call_count, 2)

    def test_hook_error_uses_native_shape_and_does_not_expose_exception_details(self):
        code, out = self.invoke(["followup", "session-start"])
        self.assertEqual(code, 0, out)
        result = json.loads(out)
        self.assertFalse(result["continue"])
        self.assertIn("systemMessage", result)
        self.assertNotIn(str(self.root), out)

    def test_unknown_apply_reference_is_rejected_even_after_installation(self):
        plan = installation.prepare(self.root)
        installation.apply(self.root, plan.reference(), evidence={"channel": "terminal", "response": "y"})
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"],
                                json.dumps({"plan_ref": {}, "evidence": {}}))
        self.assertEqual(code, 3, out)
        self.assertEqual(json.loads(out)["reason"], "harness_plan_changed")

    def test_cancel_preview_and_negative_answer_keep_plan_until_explicit_apply(self):
        plan = installation.prepare(self.root)
        code, out = self.invoke(["init", "--cancel"], "\n", terminal=True)
        self.assertEqual(code, 4, out)
        self.assertEqual(installation.read_installation(self.root).reference(), plan.reference())
        before = self.files()
        code, out = self.invoke(["init", "--cancel", "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.files(), before)
        data = {"plan_ref": json.loads(out)["plan_ref"], "decision": "cancelled", "evidence": self.evidence}
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 0, out)
        self.assertIsNone(installation.read_installation(self.root))
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 3, out)
        self.assertEqual(json.loads(out)["reason"], "harness_plan_changed")

    def test_partial_write_is_explained_then_recovered_with_exact_current_reference(self):
        plan = installation.prepare(self.root)

        def partial(stream, path, body):
            stream.write(body[:8])
            stream.flush()
            raise RuntimeError("interrupted")

        with patch.object(editing, "_write_body", partial), self.assertRaises(RuntimeError):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        before = self.files()
        code, out = self.invoke(["init"], "n\n", terminal=True)
        self.assertEqual(code, 4, out)
        self.assertIn("중단된 파일:", out)
        self.assertIn("로컬 DB에 보존", out)
        self.assertEqual(self.files(), before)
        code, out = self.invoke(["init", "--json"])
        self.assertEqual(code, 3, out)
        current = json.loads(out)
        self.assertEqual(current["reason"], "edit_recovery_required")
        data = {"plan_ref": current["plan_ref"], "evidence": self.evidence, "recovery_ref": current["recovery_ref"]}
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["status"], "ready")
