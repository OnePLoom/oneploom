"""실제 Windows Python/Git/PowerShell 프로세스의 입력과 출력 검사."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from oneploom.platforms.windows.files import directory_identity
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan

@unittest.skipUnless(os.name == "nt", "실제 Windows 프로세스 검사")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-process-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "한글 프로젝트 ' A"
        self.root.mkdir()
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True, capture_output=True)
        (self.root / "docs").mkdir()
        (self.root / "docs/map.json").write_text("{}", encoding="utf-8")
        self.prepare_database(self.root, self.root / "docs")
        self.source = Path(__file__).resolve().parents[1]
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(self.source)
        # 미리보기는 이 합성 공개 진입을 발견만 하고 실행하지 않는다.
        executable = self.base / "tools/codex.exe"
        executable.parent.mkdir()
        executable.write_bytes(b"preview-only synthetic executable")
        self.env["PATH"] = str(executable.parent) + os.pathsep + self.env["PATH"]

    def prepare_database(self, root, wiki=None):
        path = root / ".oneploom/state/state.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            initialize_database(path, db_id="process-db", task=task_plan())
            with transaction(path, db_id="process-db", schema_version=SCHEMA_VERSION, write=True) as db:
                db.execute("INSERT INTO current_connection(singleton,project_id,project_root,revision,project_identity) VALUES(1,?,?,0,?)",
                           ("test", str(root), directory_identity(root)))
        if wiki is not None:
            with transaction(path, db_id="process-db", schema_version=SCHEMA_VERSION, write=True) as db:
                db.execute("UPDATE current_connection SET wiki_path=?,revision=revision+1", (str(wiki),))

    def run_cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-B", "-m", "oneploom.cli", *args],
                              cwd=cwd or self.root, env=self.env, input=b"", capture_output=True)

    def test_actual_subprocess_preserves_project_and_returns_utf8_json(self):
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob("*") if p.is_file()}
        result = self.run_cli("start", "--project", str(self.root), "--preview", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        output = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual(output["project_root"], str(self.root))
        self.assertEqual(output["wiki_root"], str(self.root / "docs"))
        self.assertEqual(output["status"], "ready")
        after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_current_directory_and_nested_directory_resolve_same_root(self):
        child = self.root / "nested"
        child.mkdir()
        for cwd in (self.root, child):
            with self.subTest(cwd=cwd):
                result = self.run_cli("start", "--preview", "--json", cwd=cwd)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output["project_root"], str(self.root))
                self.assertEqual(output["wiki_root"], str(self.root / "docs"))

    def test_external_wiki_is_reused_without_saving_or_creating_files(self):
        external = self.base / "외부 WIKI ' B"
        (self.root / "docs").rename(external)
        (self.root / ".oneploom").mkdir(exist_ok=True)
        self.prepare_database(self.root, external)
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        for command in ("start", "resume"):
            with self.subTest(command=command):
                result = self.run_cli(command, "--preview", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output["wiki_root"], str(external))
                self.assertEqual(output["status"], "ready")
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_missing_connection_does_not_fall_back_to_internal_docs(self):
        with transaction(self.root / ".oneploom/state/state.db", db_id="process-db", schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL")
        result = self.run_cli("start", "--preview", "--json")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "wiki_not_connected")
        self.assertNotIn("wiki_root", json.loads(result.stdout))

    def test_two_projects_with_same_id_keep_separate_external_wikis(self):
        second = self.base / "프로젝트 B"
        second.mkdir()
        subprocess.run(["git", "-C", str(second), "init", "-q"], check=True, capture_output=True)
        (second / "oneploom").mkdir()
        (second / "oneploom/cli.py").write_text('raise RuntimeError("must not run")', encoding="utf-8")
        targets = [(self.root, self.base / "WIKI A"), (second, self.base / "WIKI B")]
        for root, wiki in targets:
            wiki.mkdir()
            (wiki / "map.json").write_text("{}", encoding="utf-8")
            (root / ".oneploom").mkdir(exist_ok=True)
            self.prepare_database(root, wiki)
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        for root, wiki in targets:
            with self.subTest(root=root):
                result = self.run_cli("start", "--project", str(root), "--preview", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output["project_root"], str(root))
                self.assertEqual(output["wiki_root"], str(wiki))
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_invalid_saved_path_stops_without_echoing_input(self):
        with transaction(self.root / ".oneploom/state/state.db", db_id="process-db", schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("UPDATE current_connection SET codex_path='SECRET_VALUE'")
        result = self.run_cli("start", "--preview", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "invalid_connection_state")
        self.assertNotIn(b"SECRET_VALUE", result.stdout + result.stderr)

    def test_valid_explicit_target_outside_current_project(self):
        result = self.run_cli("start", "--project", str(self.root), "--preview", "--json", cwd=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["project_root"], str(self.root))

    def test_outside_json_is_not_interactive(self):
        result = self.run_cli("start", "--preview", "--json", cwd=self.base)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "project_selection_required")
        self.assertEqual(result.stderr, b"")

    def test_help_without_git(self):
        self.env["PATH"] = ""
        result = self.run_cli("--help", cwd=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("프로젝트", result.stdout.decode("utf-8"))

    def test_actual_powershell_keeps_project_argument(self):
        # PowerShell 리터럴의 작은따옴표는 두 번 쓴다. 셸 변수로 경로를 재해석하지 않는다.
        python = str(Path(sys.executable)).replace("'", "''")
        project = str(self.root).replace("'", "''")
        command = f"& '{python}' -B -m oneploom.cli start --project '{project}' --preview --json; exit $LASTEXITCODE"
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                cwd=self.source, env=self.env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.decode("utf-8"))["project_root"], str(self.root))

    def test_actual_windows_share_denial_preserves_database(self):
        from oneploom.platforms.windows.files import protected_file
        path = self.root / ".oneploom/state/state.db"
        before = path.read_bytes()
        with protected_file(path):
            result = self.run_cli("start", "--preview", "--json")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("wiki_root", json.loads(result.stdout))
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
