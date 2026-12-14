from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.projects import connect
from tests.projects.fixtures import ConnectRequestFixture


class DocumentParsingTests(unittest.TestCase):
    def test_invalid_or_conflicting_arguments(self):
        for tail in ([], ["--list", "--scope", "feature"], ["--role", "unknown"],
                     ["--list", "--role", "index"], ["--role", "index", "--", "--help"],
                     ["--list", "--project", ""], ["--list", "--project", "A", "--project", "B"]):
            with self.subTest(tail=tail), self.assertRaises(Problem):
                parse_args(["docs", *tail])

    def test_repeated_roles_and_scopes_are_retained(self):
        args = parse_args(["docs", "--role", "index", "--role", "requirements", "--scope", "A", "--scope", "B"])
        self.assertEqual(args.role, ["index", "requirements"])
        self.assertEqual(args.scope, ["A", "B"])

    def test_review_requires_explicit_paths_and_one_unambiguous_selection(self):
        path = ["--code-path", "src"]
        with self.assertRaises(Problem):
            parse_args(["docs", "--list", *path])
        for options in (["--changes"], ["--record", "a" * 64], [*path, "--changes", "--record", "a" * 64],
                        [*path, "--record", ""], [*path, "--record", "a" * 64, "--record", "b" * 64],
                        [*path, "--scope", "A", "--scope", "B"]):
            with self.subTest(options=options), self.assertRaises(Problem):
                parse_args(["docs", "--role", "requirements", *options])

    def test_invalid_input_json_does_not_echo_argument_text(self):
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            self.assertEqual(main(["docs", "--role", "PRIVATE_VALUE", "--json"]), 2)
        self.assertEqual(json.loads(output.getvalue())["reason"], "invalid_input")
        self.assertNotIn("PRIVATE_VALUE", output.getvalue())

    def test_invalid_role_text_returns_input_error_without_rendering_locations(self):
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = main(["docs", "--role", "PRIVATE_VALUE"])
        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertTrue(errors.getvalue())
        self.assertNotIn("PRIVATE_VALUE", errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())


@unittest.skipUnless(os.name == "nt", "실제 Windows DB 연결과 문서 CLI")
class DocumentCommandTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.apply(connect.prepare_request(self.root, str(self.wiki)))
        self.document = self.wiki / "요구.md"
        self.document.write_text("# 요구\nPRIVATE_DOCUMENT_BODY\n", encoding="utf8")
        self.write_json(self.mapping, {"entries": [{"role": "requirements", "scope": "common",
                                                  "root": "wiki", "path": self.document.name}]})

    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = main(["docs", "--project", str(self.root), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_connected_project_query_preserves_database_map_and_originals(self):
        before = self.files()
        code, body, errors = self.invoke("--role", "requirements", "--json")
        self.assertEqual((code, errors), (0, ""))
        result = json.loads(body)
        self.assertEqual(result["entries"][0]["path"], str(self.document))
        self.assertFalse(result["entries"][0]["content_read"])
        self.assertNotIn("PRIVATE_DOCUMENT_BODY", body)
        self.assertEqual(self.files(), before)

    def test_missing_document_is_partial_with_actionable_text_output(self):
        self.document.unlink()
        code, body, errors = self.invoke("--role", "requirements")
        self.assertEqual((code, errors), (3, ""))
        self.assertIn("map.json 항목 1", body)
        self.assertIn("document_not_found", body)

    def test_missing_map_returns_registered_roots_for_first_setup_without_creating_files(self):
        self.mapping.unlink()
        before = self.files()
        code, body, errors = self.invoke("--list", "--json")
        self.assertEqual((code, errors), (3, ""))
        result = json.loads(body)
        self.assertEqual(result["roots"], {"code": str(self.root), "wiki": str(self.wiki)})
        self.assertIn("map_not_found", [issue["reason"] for issue in result["issues"]])
        self.assertNotIn("PRIVATE_DOCUMENT_BODY", body)
        self.assertEqual(self.files(), before)

    def test_no_connection_does_not_initialize_or_start_codex(self):
        self.path.unlink()
        before = self.files()
        with patch("oneploom.cli.prepare_launch") as launch:
            code, body, errors = self.invoke("--list", "--json")
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(body)["reason"], "connection_setup_required")
        self.assertEqual(self.files(), before)
        launch.assert_not_called()

    def test_actual_unconnected_text_command_preserves_error_code_and_files(self):
        self.path.unlink()
        before = self.files()
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "docs",
                                 "--project", str(self.root), "--list"],
                                capture_output=True, text=True, encoding="utf8", timeout=30)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertTrue(result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("WIKI:", result.stdout)
        self.assertEqual(self.files(), before)

    def test_actual_module_command_returns_locations_without_ai_or_user_input(self):
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "docs",
                                 "--project", str(self.root), "--role", "requirements", "--json"],
                                capture_output=True, text=True, encoding="utf8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["entries"][0]["path"], str(self.document))
