"""실제 Windows 프로젝트에서 같은 CLI의 대화형/JSON 연결 과정을 확인한다."""

from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.cli import main, parse_args
from oneploom.errors import Problem
from oneploom.projects.loading import load_connection
from tests.projects.fixtures import ConnectRequestFixture
from tests.test_cli import Terminal


class ConnectParsingTests(unittest.TestCase):
    def test_invalid_or_conflicting_modes(self):
        for args in [("--preview", "--prepare"), ("--apply",), ("--project", ""), ("--", "extra"), ("--pre",)]:
            with self.subTest(args=args), self.assertRaises(Problem):
                parse_args(["connect", *args])

    def test_prepare_and_apply_accept_json_without_preview(self):
        self.assertTrue(parse_args(["connect", "--prepare", "--json"]).prepare)
        self.assertTrue(parse_args(["connect", "--apply", "--input", "-", "--json"]).apply)


@unittest.skipUnless(os.name == "nt", "실제 Windows 연결 CLI")
class ConnectCommandTests(ConnectRequestFixture, unittest.TestCase):
    def invoke(self, args=(), data=None, *, terminal=None):
        options = ["connect", "--project", str(self.root), *args]
        stdin = Terminal(terminal) if terminal is not None else io.StringIO(json.dumps(data or {}, ensure_ascii=False))
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.stdin", stdin), redirect_stdout(output), redirect_stderr(errors):
            code = main(options)
        return code, output.getvalue(), errors.getvalue()

    def request(self, args=(), data=None):
        code, text, errors = self.invoke(["--input", "-", "--json", *args], data)
        self.assertEqual(errors, "")
        return code, json.loads(text)

    def test_prepare_and_apply_json_share_exact_scope(self):
        code, plan = self.request(["--prepare"], {"wiki_root": str(self.wiki)})
        self.assertEqual(code, 0)
        self.assertEqual(plan["stage"], "plan")
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        data = {"plan_ref": plan["plan_ref"], "decision": "approved", "evidence": {"channel": "agent", "response": "이 경로로 연결"}}
        code, result = self.request(["--apply"], data)
        self.assertEqual(code, 0)
        self.assertEqual(result["wiki_root"], str(self.wiki))
        before = self.files()
        self.assertEqual(self.request(["--apply"], data)[0], 0)
        self.assertEqual(self.files(), before)

    def test_preview_never_creates_plan_or_state(self):
        self.path.unlink()
        before = self.files()
        code, result = self.request(["--preview"], {"wiki_root": str(self.wiki), "initialize_local": True})
        self.assertEqual(code, 0)
        self.assertNotIn("plan_ref", result)
        self.assertEqual(self.files(), before)

    def test_noninteractive_request_never_assumes_confirmation(self):
        code, result = self.request(data={"wiki_root": str(self.wiki)})
        self.assertEqual(code, 3)
        self.assertIn("plan_ref", result)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_interactive_change_explains_then_applies_once(self):
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\nyes\n")
        self.assertEqual(code, 0)
        self.assertIn(str(self.old), text)
        self.assertIn(str(self.wiki), text)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(text.count("이 연결을 적용할까요?"), 1)

    def test_interactive_enter_cancels(self):
        code, _, _ = self.invoke(terminal=str(self.wiki) + "\n\n")
        self.assertEqual(code, 4)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_json_never_prompts_even_on_terminal(self):
        before = self.files()
        code, text, _ = self.invoke(["--json", "--prepare"], terminal="unexpected\n")
        self.assertEqual(code, 0)  # 같은 유효한 연결 조회
        self.assertEqual(json.loads(text)["stage"], "connection")
        self.assertEqual(self.files(), before)

    def test_project_input_conflict_does_not_write(self):
        self.assertEqual(self.request(["--prepare"], {"project_root": str(self.base), "wiki_root": str(self.wiki)})[0], 3)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_unknown_fields_and_device_registration_fail_before_changes(self):
        for data, expected in [({"features": []}, 2), ({"register_command": True}, 5), ({"initialize_local": "yes"}, 2)]:
            with self.subTest(data=data):
                before = self.files()
                self.assertEqual(self.request(["--prepare"], data)[0], expected)
                self.assertEqual(self.files(), before)

    def test_missing_confirmation_is_actionable(self):
        code, result = self.request(["--apply"], {"decision": "approved"})
        self.assertEqual(code, 3)
        self.assertEqual(result["stage"], "apply")

    def test_duplicate_json_keys_and_invalid_bytes_are_not_echoed(self):
        for value in ['{"wiki_root":"PRIVATE_VALUE","wiki_root":"other"}', '{"secret":NaN}']:
            with patch("sys.stdin", io.StringIO(value)), redirect_stdout(io.StringIO()) as output:
                code = main(["connect", "--project", str(self.root), "--input", "-", "--json"])
            self.assertEqual(code, 2)
            self.assertNotIn("PRIVATE_VALUE", output.getvalue())

    def test_subprocess_command_prepares_applies_and_rereads_actual_state(self):
        command = [sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "connect", "--project", str(self.root), "--input", "-", "--json"]
        source = Path(__file__).resolve().parents[2]
        def call(args, data):
            result = subprocess.run([*command, *args], input=json.dumps(data), encoding="utf8", capture_output=True, cwd=source, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)
        plan = call(["--prepare"], {"wiki_root": str(self.wiki)})
        applied = call(["--apply"], {"plan_ref": plan["plan_ref"], "decision": "approved", "evidence": self.evidence})
        self.assertEqual(applied["wiki_root"], str(self.wiki))
        self.assertEqual(call([], {})["wiki_root"], str(self.wiki))

    def test_interactive_first_setup_confirms_creation_then_connection(self):
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\ny\ny\n")
        self.assertEqual(code, 0)
        self.assertIn("기존 기록의 유실이 아닌", text)
        self.assertIn("승인 뒤 중단되면", text)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_first_setup_does_not_start_without_explicit_creation_input(self):
        self.path.unlink()
        before = self.files()
        code, result = self.request(["--prepare"], {"wiki_root": str(self.wiki)})
        self.assertEqual(code, 3)
        self.assertEqual(result["reason"], "local_setup_confirmation_required")
        self.assertEqual(self.files(), before)

    def test_missing_old_map_can_be_changed_interactively(self):
        (self.old / "map.json").unlink()
        code, _, _ = self.invoke(terminal=str(self.wiki) + "\ny\n")
        self.assertEqual(code, 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_eof_at_confirmation_preserves_prepared_plan_and_old_connection(self):
        code, _, _ = self.invoke(terminal=str(self.wiki) + "\n")
        self.assertEqual(code, 3)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        first = self.path.read_bytes()
        code, _ = self.request(["--prepare"], {"wiki_root": str(self.wiki)})
        self.assertEqual(code, 0)
        self.assertEqual(self.path.read_bytes(), first)
