"""문서 선택과 필수 검사 판정이 실패나 실행 자산을 빠뜨리지 않는지 확인한다."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.ci import checks_passed, needs_tests, plan


class SelectionTests(unittest.TestCase):
    def test_only_known_development_documents_can_skip(self):
        self.assertFalse(needs_tests(["README.md", "CONTRIBUTING.md",
                                     ".github/ISSUE_TEMPLATE/feature.md",
                                     ".github/pull_request_template.md"]))

    def test_runtime_templates_unknown_and_empty_changes_run_tests(self):
        for path in ("oneploom/harness/templates/instructions.md", "oneploom/state/sql/header.sql",
                     "tests/test_runner.py", "pyproject.toml", ".github/workflows/windows-tests.yml",
                     "tools/ci.py", "new/guide.md", ".github/ISSUE_TEMPLATE/config.yml",
                     ".github/ISSUE_TEMPLATE/nested/template.md", "README.md\ncode.py"):
            with self.subTest(path=path):
                self.assertTrue(needs_tests(["README.md", path]))
        self.assertTrue(needs_tests([]))

    def test_merge_diff_and_main_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE)

            git("init", "-b", "main")
            git("config", "user.name", "Test Author")
            git("config", "user.email", "test@example.invalid")
            (root / "README.md").write_text("before\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "base")
            self.assertTrue(plan("pull_request", root))
            git("switch", "-c", "docs")
            (root / "README.md").write_text("after\n", encoding="utf-8")
            git("commit", "-am", "docs")
            git("switch", "main")
            git("merge", "--no-ff", "docs", "-m", "test merge")
            self.assertFalse(plan("pull_request", root))
            self.assertTrue(plan("push", root))
            git("switch", "-c", "runtime")
            git("mv", "README.md", "new.py")
            git("commit", "-m", "rename into runtime")
            git("switch", "main")
            git("merge", "--no-ff", "runtime", "-m", "runtime merge")
            self.assertTrue(plan("pull_request", root))

    def test_unavailable_comparison_defaults_to_full_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(plan("pull_request", Path(directory)))
            self.assertTrue(plan("unknown", Path(directory)))


class GateTests(unittest.TestCase):
    def test_expected_success_and_failure_combinations(self):
        states = ("success", "failure", "cancelled", "skipped", "timed_out", "")
        for planning in states:
            for selected in ("true", "false", "", None):
                for tested in states:
                    with self.subTest(planning=planning, selected=selected, tested=tested):
                        needs = {"plan": {"result": planning, "outputs": {"run_tests": selected}},
                                 "tests": {"result": tested}}
                        expected = planning == "success" and (
                            (selected == "true" and tested == "success") or
                            (selected == "false" and tested == "skipped"))
                        self.assertEqual(checks_passed(needs), expected)
        self.assertFalse(checks_passed({}))

    def test_failure_is_reported_as_nonzero_process_exit(self):
        env = os.environ.copy()
        env["NEEDS_JSON"] = json.dumps({"plan": {"result": "failure"},
                                        "tests": {"result": "skipped"}})
        result = subprocess.run([sys.executable, "-B", "tools/ci.py", "check"],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("did not run as expected", result.stdout)


if __name__ == "__main__":
    unittest.main()
