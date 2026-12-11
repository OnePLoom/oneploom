import contextlib
from dataclasses import asdict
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
        for arguments in ([], ["--preview", "--models"], ["--models", "--scope", "src"],
                          ["--preview", "--", "--model=unused"], ["--preview", "--codex", "unused"]):
            with self.subTest(arguments=arguments), self.assertRaises(Problem):
                parse_args(["reconstruct", *arguments])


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

    def test_model_query_keeps_settings_and_only_prints_sanitized_catalog(self):
        catalog = ModelCatalog("chatgpt", True, (ModelOption("model-a", "backend", "Model A", ("low",), "low", True),))
        output = io.StringIO()
        with patch("oneploom.commands.reconstruct.discover_codex") as discover, \
                patch("oneploom.commands.reconstruct.read_model_catalog", return_value=catalog) as read, \
                contextlib.redirect_stdout(output):
            code = cli.main(["reconstruct", "--project", str(self.root), "--models", "--json", "--", "--profile=chosen"])
        self.assertEqual(code, 0)
        self.assertEqual(read.call_args.args[2].profile, "chosen")
        self.assertEqual(json.loads(output.getvalue())["catalog"], json.loads(json.dumps(asdict(catalog))))
        discover.assert_called_once()

    def test_unconnected_wiki_keeps_actionable_error(self):
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(["reconstruct", "--project", str(self.root), "--preview", "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(output.getvalue())["reason"], "wiki_not_connected")
