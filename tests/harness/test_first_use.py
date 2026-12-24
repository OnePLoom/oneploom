from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.harness import bundle, installation
from oneploom.projects.loading import load_connection
from tests.harness.test_commands import Terminal
from tests.harness.fixtures import reviewed


@unittest.skipUnless(os.name == "nt", "Windows 새 작업 사본의 최초 진입")
class FirstUseTests(unittest.TestCase):
    def setUp(self):
        analysis = patch("oneploom.commands.initialize.analysis.analyze", side_effect=reviewed)
        analysis.start()
        self.addCleanup(analysis.stop)
        temp = tempfile.TemporaryDirectory(prefix="oneploom-first-use-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "팀 프로젝트"
        self.root.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        self.local = self.base / "사용자 상태"
        self.local.mkdir()
        redirect = patch("oneploom.state.setup.local_app_data", return_value=self.local)
        redirect.start()
        self.addCleanup(redirect.stop)
        user = patch("oneploom.platforms.windows.paths.local_app_data", return_value=self.local)
        user.start()
        self.addCleanup(user.stop)

    def invoke(self, args, response, *, terminal=True, cwd=None):
        output = Terminal()
        with patch("sys.stdin", Terminal(response) if terminal else io.StringIO(response)), \
                patch.object(Path, "cwd", return_value=cwd or self.root), redirect_stdout(output):
            code = main(args)
        return code, output.getvalue()

    def test_redirected_questions_never_consume_keyboard_input_or_authorize_changes(self):
        (self.root / "docs").mkdir()
        for command in ("connect", "init", "start"):
            stream = Terminal("docs\ny\n\ny\ny\n")
            with (self.subTest(command=command), patch("sys.stdin", stream), redirect_stdout(io.StringIO()) as out,
                  patch.object(Path, "cwd", return_value=self.root),
                  patch("oneploom.commands.initialize.analysis.analyze", side_effect=AssertionError("hidden analysis"))):
                self.assertEqual(main([command]), 3, out.getvalue())
                self.assertNotIn("[y/n", out.getvalue())
                self.assertEqual(stream.tell(), 0)
                self.assertFalse((self.root / "AGENTS.md").exists())
                self.assertFalse((self.root / ".oneploom").exists())

    def test_cancelling_at_the_first_question_stops_before_analysis_with_one_result(self):
        for command in ("init", "start"):
            with self.subTest(command=command), patch("oneploom.cli.run_launch") as launch:
                code, text = self.invoke([command], "q\n")
                self.assertEqual(code, 4, text)
                self.assertEqual(text.count("경로 입력을 취소했습니다"), 1)
                self.assertNotIn("최초 연결을 중단했습니다", text)
                self.assertTrue(text.endswith("\n\n"))
                self.assertFalse((self.root / ".oneploom").exists())
                launch.assert_not_called()

    def test_first_init_connects_internal_wiki_and_harness_without_shared_local_configuration(self):
        wiki = self.root / "docs"
        wiki.mkdir()
        (wiki / "existing.md").write_bytes(b"existing document")
        (wiki / "LICENSE").write_bytes(b"wiki terms")
        (self.root / "LICENSE").write_bytes(b"project terms")
        code, output = self.invoke(["init"], "docs\ny\n\ny\n")
        self.assertEqual(code, 0, output)
        self.assertEqual(load_connection(self.root).wiki_root, wiki)
        catalog = self.local / "OnepLoom/projects.json"
        self.assertEqual(json.loads(catalog.read_bytes()), [self.root.as_posix()])
        self.assertTrue(installation.read_installation(self.root).completed)
        self.assertEqual((wiki / "existing.md").read_bytes(), b"existing document")
        self.assertFalse((self.root / ".gitignore").exists())
        self.assertEqual((self.root / ".oneploom/.gitignore").read_text().strip(), "*")
        files = subprocess.run(["git", "-C", str(self.root), "ls-files", "--others", "--exclude-standard"],
                               check=True, capture_output=True, text=True).stdout.splitlines()
        self.assertFalse(any(p.startswith(".oneploom/") for p in files))
        self.assertFalse(any(p.endswith(("project.json", "install.json", "state.db", "cli.py")) for p in files))
        self.assertTrue(set(bundle.assets()) <= set(files))
        self.assertIn("oneploom/LICENSE", files)
        original = (Path(__file__).resolve().parents[2] / "LICENSE").read_bytes()
        self.assertEqual((self.root / "oneploom/LICENSE").read_bytes(), original.replace(b"\r\n", b"\n"))
        self.assertEqual((self.root / "LICENSE").read_bytes(), b"project terms")
        self.assertEqual((wiki / "LICENSE").read_bytes(), b"wiki terms")
        code, output = self.invoke(["projects", "remove", "--project", "."], "")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(catalog.read_bytes()), [])
        nested = self.root / "src"
        nested.mkdir()
        code, output = self.invoke(["init"], "", cwd=nested)
        self.assertEqual(code, 0, output)
        self.assertNotIn("[y/n", output)
        self.assertFalse((nested / "AGENTS.md").exists())
        self.assertEqual(json.loads(catalog.read_bytes()), [])
        self.assertEqual(load_connection(self.root).wiki_root, wiki)

    def test_noninteractive_first_use_never_creates_private_state_or_approves_files(self):
        code, output = self.invoke(["init", "--json"], "", terminal=False)
        self.assertEqual(code, 3, output)
        self.assertEqual(json.loads(output)["reason"], "connection_setup_required")
        self.assertFalse((self.root / ".oneploom").exists())

    def test_invalid_hook_is_preserved_before_file_application(self):
        wiki = self.base / "wiki"
        wiki.mkdir()
        codex = self.root / ".codex"
        codex.mkdir()
        original = b'{"hooks": []}'
        (codex / "hooks.json").write_bytes(original)
        code, output = self.invoke(["init"], str(wiki) + "\ny\ny\n")
        self.assertEqual(code, 3, output)
        self.assertEqual((codex / "hooks.json").read_bytes(), original)
        self.assertFalse((self.root / "AGENTS.md").exists())
