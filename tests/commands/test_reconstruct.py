import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom import cli
from oneploom.commands.arguments import parse_args
from oneploom.codex.models import ModelCatalog, ModelOption
from oneploom.errors import Problem
from tests.projects.fixtures import ConnectionFixture


class ReconstructionParsingTests(unittest.TestCase):
    def test_repeated_sources_and_model_query_are_distinct(self):
        args = parse_args(["reconstruct", "--preview", "--scope", "src", "--scope", "tests", "--exclude", "src/private"])
        self.assertEqual(args.scope, ["src", "tests"])
        self.assertEqual(args.exclude, ["src/private"])
        self.assertTrue(parse_args(["reconstruct", "--models", "--", "--profile=existing"]).models)

    def test_no_implicit_ai_execution_or_codex_option_silently_ignored(self):
        for arguments in (["--preview", "--models"], ["--models", "--scope", "src"],
                          ["--summary"], ["--models", "--summary"],
                          ["--models", "--feature", "pay"], ["--choices", "--preview"],
                          ["--choices", "--summary"], ["--choices", "--document", "abc"],
                          ["--scope", "path", "--summary"], ["--feature", "name"], ["--exclude", "file"],
                          ["--preview", "--max-documents", "0"], ["--preview", "--max-documents", "-1"],
                          ["--preview", "--max-documents", "1", "--max-documents", "2"],
                          ["--preview", "--max-documents", "1.5"], ["--", "--model=x"],
                          ["--preview", "--", "--model=unused"], ["--preview", "--codex", "unused"]):
            with self.subTest(arguments=arguments), self.assertRaises(Problem):
                parse_args(["reconstruct", *arguments])

    def test_no_arguments_show_guidance_without_reading_sources_or_starting_analysis(self):
        from oneploom.commands.reconstruct import run
        with patch("oneploom.commands.reconstruct.load_connection") as connect:
            result, code = run(None, parse_args(["reconstruct"]))
        connect.assert_not_called()
        self.assertEqual((code, result["stage"]), (0, "guide"))
        self.assertIn("--choices", result["examples"])
        self.assertIn("토큰", result["notice"])


@unittest.skipUnless(os.name == "nt", "Windows 복원 준비 명령")
class ReconstructionCommandTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n")
        (self.root / "cart.py").write_text("total = 0\n")
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?,codex_path=NULL", (str(self.wiki),))

    def test_actual_preview_never_requires_codex_or_creates_records(self):
        before = self.files()
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "reconstruct",
                                 "--project", str(self.root), "--preview", "--scope", str(self.root), "--json"],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["stage"], "preview")
        self.assertEqual(output["history"], "not_selected")
        self.assertEqual(output["tokens"], "unknown")
        self.assertEqual(output["files"], 3)  # .gitignore, cart.py, map.json
        self.assertEqual(self.files(), before)

    def test_summary_uses_the_same_scope_without_listing_paths_or_changing_state(self):
        folder = self.root / "결제 기능"
        folder.mkdir()
        (folder / "order.py").write_bytes(b"items")
        (folder / "secret.py").write_bytes(b"excluded")
        (folder / ".env").write_bytes(b"secret")
        before = self.files()
        args = ["reconstruct", "--project", str(self.root), "--preview", "--scope", str(folder),
                "--scope", str(folder / "order.py"), "--exclude", str(folder / "secret.py")]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--json"]), 0)
        full = json.loads(output.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--json", "--summary"]), 0)
        compact = json.loads(output.getvalue())
        self.assertEqual(compact["counts"]["code"], {"available": 1, "excluded": 2, "missing": 0, "unreadable": 0})
        self.assertEqual(compact["counts"]["wiki"]["available"], 1)
        self.assertEqual(compact["files"], full["files"])
        self.assertEqual(compact["bytes"], full["bytes"])
        self.assertEqual(compact["bytes"], len(b"items") + self.mapping.stat().st_size)
        self.assertEqual(compact["tokens"], "unknown")
        self.assertEqual(compact["notice"], full["notice"])
        self.assertNotIn("inventory", compact)
        for name in (self.base.name, folder.name, "secret.py", "order.py", ".env", "map.json"):
            self.assertNotIn(name, output.getvalue())
        self.assertEqual(self.files(), before)

    def test_summary_preserves_missing_and_unreadable_entries(self):
        from oneploom.wiki.sources import SourceEntry, SourceInventory, SourceStatus

        entries = (SourceEntry("code", "lost", SourceStatus.MISSING, "missing_file", None),
                   SourceEntry("wiki", "private", SourceStatus.UNREADABLE, "path_unavailable", None))
        inventory = SourceInventory("project", "wiki", (".",), (), None, "hash", entries)
        with patch("oneploom.commands.reconstruct.collect_sources", return_value=inventory), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(["reconstruct", "--project", str(self.root), "--preview", "--summary", "--json"])
        self.assertEqual(code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["files"], result["bytes"]), (0, 0))
        self.assertEqual(result["counts"]["code"]["missing"], 1)
        self.assertEqual(result["counts"]["wiki"]["unreadable"], 1)

    def test_summary_warns_about_limits_and_does_not_expose_error_paths(self):
        args = ["reconstruct", "--project", str(self.root), "--preview", "--summary"]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--scope", str(self.root)]), 0)
        for word in ("코드", "WIKI", "토큰", "중단", "--scope"):
            self.assertIn(word, output.getvalue())
        self.assertNotIn(self.base.name, output.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--scope", str(self.base), "--json"]), 3)
        self.assertEqual(json.loads(output.getvalue())["reason"], "invalid_source_scope")
        self.assertNotIn(self.base.name, output.getvalue())

    def test_model_query_keeps_settings_and_only_prints_sanitized_catalog(self):
        catalog = ModelCatalog("chatgpt", True, (ModelOption("model-a", "backend", "Model A", ("low",), "low", True),))
        output = io.StringIO()
        with patch("oneploom.commands.reconstruct.discover_codex") as discover, \
                patch("oneploom.commands.reconstruct.read_model_catalog", return_value=catalog) as read, \
                contextlib.redirect_stdout(output):
            code = cli.main(["reconstruct", "--project", str(self.root), "--models", "--json", "--", "--profile=chosen"])
        self.assertEqual(code, 0)
        self.assertEqual(read.call_args.args[2].profile, "chosen")
        result = json.loads(output.getvalue())["catalog"]
        self.assertEqual(set(result), {"authentication", "requires_openai_auth", "models"})
        self.assertEqual(result["models"][0]["id"], "model-a")
        discover.assert_called_once()

    def test_unconnected_wiki_keeps_actionable_error(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(["reconstruct", "--project", str(self.root), "--preview", "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(output.getvalue())["reason"], "wiki_not_connected")
