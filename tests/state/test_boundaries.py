"""저장 기반과 Windows 파일 보호가 상위 작업 구현을 불러오지 않는지 확인한다."""

from pathlib import Path
import subprocess
import sys
import unittest


class ImportBoundaryTests(unittest.TestCase):
    def test_database_and_file_protection_do_not_load_task_workflows(self):
        cases = (
            ("oneploom.state.database", ("oneploom.plans", "oneploom.state.initialization",
                                         "oneploom.projects", "oneploom.cli")),
            ("oneploom.state.backup", ("oneploom.plans", "oneploom.state.initialization",
                                       "oneploom.projects", "oneploom.cli")),
            ("oneploom.state.content", ("oneploom.plans", "oneploom.state.initialization",
                                        "oneploom.projects", "oneploom.cli")),
            ("oneploom.platforms.windows.files", ("oneploom.state", "oneploom.plans",
                                                 "oneploom.projects", "oneploom.cli")),
        )
        script = """
import importlib, sys
importlib.import_module(sys.argv[1])
blocked = sys.argv[2:]
unexpected = [name for name in sys.modules
              if any(name == prefix or name.startswith(prefix + '.') for prefix in blocked)]
assert not unexpected, unexpected
"""
        for module, blocked in cases:
            with self.subTest(module=module):
                result = subprocess.run([sys.executable, "-B", "-c", script, module, *blocked],
                                        cwd=Path(__file__).resolve().parents[2],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
