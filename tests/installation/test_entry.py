"""설치된 표준 명령이 프로젝트의 실행 코드 없이 개인 연결을 사용한다."""

import json
import os
from pathlib import Path
import subprocess
import unittest

from oneploom.installation.execution import execute_registration
from oneploom.installation.planning import confirm_request, prepare_request
from oneploom.projects.planning import prepare_initial_connection
from tests.installation.fixtures import RegistrationFixture


class InstalledEntryTests(RegistrationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        plan = prepare_request("install", self.wheel, **self.options)
        approved, _ = confirm_request(plan.reference(), operation="install", decision="approved",
                                      evidence={"channel": "terminal", "response": "y"})
        execute_registration(approved)
        self.command = self.root / "bin/oneploom.exe"
        self.env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PYTHON")}
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.codex = self.area / "codex.exe"
        self.codex.write_bytes(b"synthetic, preview only; never executed")

    def project(self, name):
        root = self.area / name
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        return root

    def run_cli(self, root, arguments, *, data=None, expected=0):
        result = subprocess.run([str(self.command), *arguments], cwd=root, env=self.env,
                                input=json.dumps(data) if data is not None else "", capture_output=True,
                                encoding="utf8", timeout=60)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_one_installed_command_connects_internal_and_external_wikis_without_project_program(self):
        targets = []
        for name, internal in (("프로젝트 A", True), ("프로젝트 B", False)):
            root = self.project(name)
            wiki = root / "docs" if internal else self.area / "외부 WIKI"
            wiki.mkdir()
            note = wiki / "원문.md"
            note.write_text(name + "\n", encoding="utf8")
            initial = prepare_initial_connection(root / ".oneploom/state/state.db", root, str(wiki),
                db_id=name, task_id="first", plan_id="plan", verification_id="checks")
            from oneploom.projects.connect import ConnectionPlan
            reference = ConnectionPlan(root / ".oneploom/state/state.db", initial).reference()
            self.run_cli(root, ["connect", "--apply", "--input", "-", "--json"], data={
                "plan_ref": reference, "decision": "approved", "evidence": {"channel": "terminal", "response": "y"}})
            targets.append((root, wiki, note.read_bytes()))
        for root, wiki, original in targets:
            nested = root / "한글 하위 # 10%"
            nested.mkdir()
            result = self.run_cli(nested, ["start", "--codex", str(self.codex), "--preview", "--json"])
            self.assertEqual(result["wiki_root"], str(wiki))
            self.assertEqual(result["project_root"], str(root))
            self.assertEqual((wiki / "원문.md").read_bytes(), original)
            self.assertFalse((root / "oneploom").exists())
            self.assertFalse((root / "project.json").exists())
            self.assertFalse((wiki / "map.json").exists())
            visible = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root)
            self.assertNotIn(b".oneploom", visible)

    def test_project_files_cannot_replace_the_installed_program_or_supply_connection(self):
        root = self.project("untrusted project")
        package = root / "oneploom"
        package.mkdir()
        marker = root / "executed.txt"
        malicious = 'from pathlib import Path; Path("executed.txt").write_text("wrong program")\nraise RuntimeError("must not run")'
        for name in ("__init__.py", "cli.py"):
            (package / name).write_text(malicious, encoding="utf8")
        (package / "project.json").write_text('{"wiki":{"path":"docs"}}', encoding="utf8")
        before = {p: p.read_bytes() for p in package.iterdir()}
        result = self.run_cli(root, ["start", "--preview", "--json"], expected=3)
        self.assertEqual(result["reason"], "connection_setup_required")
        self.assertFalse(marker.exists())
        self.assertFalse((root / ".oneploom").exists())
        self.assertEqual({p: p.read_bytes() for p in package.iterdir()}, before)

    def test_installed_command_preserves_input_file_cwd_and_does_not_create_state_on_preview(self):
        root = self.project("input project")
        wiki = root / "docs"
        wiki.mkdir()
        request = root / "request.json"
        request.write_text(json.dumps({"wiki_root": "docs"}), encoding="utf8")
        result = self.run_cli(root, ["connect", "--preview", "--input", "request.json", "--json"])
        self.assertEqual(result["wiki_root"], str(wiki))
        self.assertFalse((root / ".oneploom").exists())
        self.assertEqual(list(wiki.iterdir()), [])
