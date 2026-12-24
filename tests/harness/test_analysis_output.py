"""공식 최종 stdout 수신과 Windows 종료 시 임시 출력 수명."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from oneploom.harness import analysis
from tests.projects.fixtures import ConnectedFixture
from tests.harness.test_integration import proposal


@unittest.skipUnless(os.name == "nt", "Windows 출력 핸들과 실제 프로세스 종료")
class AnalysisOutputTests(ConnectedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf-8")

    def test_child_stdout_returns_full_utf8_proposal_without_persistent_result(self):
        data = proposal(self.root)
        data["findings"][0]["reason"] = "기존 사용자 규칙을 보존합니다."
        script = "import sys; sys.stdin.read(); sys.stdout.buffer.write(" + repr(json.dumps(data, ensure_ascii=False).encode("utf-8")) + ")"
        executable = SimpleNamespace(command=(sys.executable, "-B", "-c", script))
        state = self.root / ".oneploom/state"
        before = sorted(p.name for p in state.iterdir())
        with patch.object(analysis, "discover_codex", return_value=executable), patch.object(analysis.host, "check_installation"):
            reviewed = analysis.analyze(self.root)
        self.assertEqual(reviewed.instructions_path, "AGENTS.md")
        self.assertEqual(sorted(p.name for p in state.iterdir()), before)
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_failed_analysis_never_relays_child_output_or_retries(self):
        script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from oneploom.errors import Problem
from oneploom.harness import analysis
child = "import sys; sys.stdin.read(); print('private-answer'); sys.stderr.write('private-input'); sys.exit(9)"
exe = SimpleNamespace(command=(sys.executable, '-B', '-c', child))
with patch.object(analysis, 'discover_codex', return_value=exe), patch.object(analysis.host, 'check_installation'), \
     patch.object(analysis, 'run_console', wraps=analysis.run_console) as run:
    try:
        analysis.analyze(Path(sys.argv[1]))
    except Problem as error:
        assert error.reason == 'harness_analysis_failed' and error.code == 3
        print(error)
    run.assert_called_once()
"""
        source = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(self.root)],
                                cwd=source, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(b"private-", result.stdout)
        self.assertIn(b"codex login status", result.stdout)
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_forced_exit_releases_output_without_finally_or_next_launch(self):
        state = self.root / ".oneploom/state"
        sentinel = state / "integration-user-note.txt"
        sentinel.write_bytes(b"user-owned")
        before = {p.name for p in state.iterdir()}
        script = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from oneploom.harness import analysis
def stop(command, cwd, **options):
    output = options['stdout']
    output.write(b'partial private response')
    output.flush()
    assert Path(output.name).exists()
    os._exit(37)
with patch.object(analysis, 'discover_codex', return_value=SimpleNamespace(command=('unused.exe',))), patch.object(analysis, 'run_console', side_effect=stop), patch.object(analysis.host, 'check_installation'):
    analysis.analyze(Path(sys.argv[1]))
"""
        source = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root)], cwd=source,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual({p.name for p in state.iterdir()}, before)
        self.assertEqual(sentinel.read_bytes(), b"user-owned")
        self.assertFalse((self.root / "AGENTS.md").exists())


if __name__ == "__main__":
    unittest.main()
