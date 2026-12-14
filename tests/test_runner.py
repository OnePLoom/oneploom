"""검사 누락이나 실패가 성공 종료로 보고되지 않는지 실제 프로세스로 확인한다."""

from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "tests").mkdir()
        (self.root / "tests/__init__.py").write_text("", encoding="utf-8")
        self.source = Path(__file__).resolve().parents[1]

    def run_suite(self, body, *, shard=(1, 1), list_only=False):
        (self.root / "tests/test_example.py").write_text(body, encoding="utf-8")
        # 별도 프로세스로 실행해 발견된 tests 모듈이 현재 검사와 섞이지 않게 한다.
        return subprocess.run([
            sys.executable, "-B", "-X", "utf8", "-W", "error::DeprecationWarning", "-c",
            "from pathlib import Path; import sys; from tools.run_tests import run_tests; "
            "raise SystemExit(run_tests(Path(sys.argv[1]), "
            "tuple(map(int, sys.argv[2].split('/'))), list_only=sys.argv[3]=='true'))",
            str(self.root), f"{shard[0]}/{shard[1]}", str(list_only).lower(),
        ], cwd=self.source, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_success_requires_actual_tests(self):
        result = self.run_suite(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_first(self): self.assertEqual(1, 1)\n"
            "    def test_second(self): self.assertTrue(True)\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Ran 2 tests", result.stderr)

    def test_no_tests_fails(self):
        result = self.run_suite("# A module without tests.\n")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("No tests were discovered.", result.stderr)

    def test_assertion_failure_fails(self):
        result = self.run_suite(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_failure(self): self.fail('expected failure')\n"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("failures=1", result.stderr)

    def test_skip_with_or_without_passing_test_fails(self):
        body = (
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    @unittest.skip('required case not run')\n"
            "    def test_skip(self): pass\n"
        )
        for extra in ("", "    def test_pass(self): pass\n"):
            with self.subTest(passing_test=bool(extra)):
                result = self.run_suite(body + extra)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Skipped tests do not count", result.stderr)

    def test_import_error_fails(self):
        result = self.run_suite("raise ImportError('fixture import failure')\n")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("fixture import failure", result.stderr)

    def test_setup_error_fails(self):
        result = self.run_suite(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def setUp(self): raise RuntimeError('fixture setup failure')\n"
            "    def test_pass(self): pass\n"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("errors=1", result.stderr)

    def test_deprecation_warning_fails(self):
        result = self.run_suite(
            "import unittest, warnings\nclass Example(unittest.TestCase):\n"
            "    def test_warning(self): warnings.warn('fixture warning', DeprecationWarning)\n"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("DeprecationWarning", result.stderr)

    def test_interruption_does_not_pass(self):
        result = self.run_suite(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_interrupt(self): raise KeyboardInterrupt\n"
        )
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("KeyboardInterrupt", result.stderr)

    def test_partitions_preserve_all_tests_and_module_fixtures(self):
        body = (
            "import unittest\nfrom pathlib import Path\n"
            "events = Path(__file__).with_suffix('.events')\n"
            "def setUpModule(): events.write_text('module start\\n')\n"
            "def tearDownModule():\n"
            "    with events.open('a') as stream: stream.write('module end\\n')\n"
            "class Example(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        with events.open('a') as stream: stream.write('class start\\n')\n"
            "    @classmethod\n"
            "    def tearDownClass(cls):\n"
            "        with events.open('a') as stream: stream.write('class end\\n')\n"
            "    def test_first(self): self.assertTrue(True)\n"
            "    def test_second(self): self.assertTrue(True)\n"
        )
        for number in range(16):
            (self.root / f"tests/test_group_{number}.py").write_text(body, encoding="utf-8")
        whole = self.run_suite(body, list_only=True)
        self.assertEqual(whole.returncode, 0, whole.stderr)
        expected = set(json.loads(whole.stdout)["tests"])
        executed = set()
        owners = {}
        for index in range(1, 5):
            listing = self.run_suite(body, shard=(index, 4), list_only=True)
            self.assertEqual(listing.returncode, 0, listing.stderr)
            data = json.loads(listing.stdout)
            self.assertEqual(data["discovered"], len(expected))
            selected = set(data["tests"])
            self.assertTrue(selected)
            self.assertFalse(selected & executed)
            executed.update(selected)
            for name in selected:
                module = name.rsplit(".", 2)[0]
                self.assertEqual(owners.setdefault(module, index), index)
            result = self.run_suite(body, shard=(index, 4))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"Ran {len(selected)} tests", result.stderr)
        self.assertEqual(executed, expected)
        self.assertEqual(len(expected), 34)
        for events in (self.root / "tests").glob("*.events"):
            self.assertEqual(events.read_text().splitlines(),
                             ["module start", "class start", "class end", "module end"])
        self.assertEqual(len(list((self.root / "tests").glob("*.events"))), 17)

    def test_largest_estimated_module_runs_apart_from_smaller_modules(self):
        # 느린 준비를 상속한 1건이 기본 비용의 6건보다 무겁다.
        body = (
            "import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    def test_first(self): pass\n"
            "    def test_second(self): pass\n"
        )
        directory = self.root / "tests"
        for name in ("a", "b", "c"):
            (directory / f"test_{name}.py").write_text(body, encoding="utf-8")
        expensive = (
            "import unittest\n"
            "class Slow:\n    estimated_test_ms = 10000\n"
            "class Example(Slow, unittest.TestCase):\n"
            "    def test_slow(self): pass\n"
        )
        result = self.run_suite(expensive, shard=(1, 2), list_only=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        listing = json.loads(result.stdout)
        self.assertEqual(listing["discovered"], 7)
        self.assertEqual(listing["tests"], ["tests.test_example.Example.test_slow"])

    def test_discovery_error_fails_every_partition(self):
        for index in range(1, 5):
            result = self.run_suite("raise ImportError('broken discovery')\n", shard=(index, 4))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("broken discovery", result.stderr)

    def test_duplicate_test_ids_fail(self):
        result = self.run_suite(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_pass(self): pass\n"
            "def load_tests(loader, tests, pattern):\n"
            "    return unittest.TestSuite([Example('test_pass'), Example('test_pass')])\n"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Duplicate test identifiers", result.stderr)

    def test_empty_partition_is_not_success(self):
        body = "import unittest\nclass Example(unittest.TestCase):\n    def test_pass(self): pass\n"
        results = [self.run_suite(body, shard=(index, 2)) for index in (1, 2)]
        self.assertEqual(sorted(result.returncode for result in results), [0, 1])
        self.assertIn("No tests were discovered", next(r.stderr for r in results if r.returncode))

    def test_invalid_shard_arguments_are_rejected(self):
        for value in ("0/4", "5/4", "1/0", "-1/4", "1", "1/2/3", "a/4"):
            with self.subTest(value=value):
                result = subprocess.run([
                    sys.executable, "-B", str(self.source / "tools/run_tests.py"),
                    f"--shard={value}",
                ], capture_output=True, text=True, encoding="utf-8", timeout=30)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("INDEX/COUNT", result.stderr)

    @unittest.skipUnless(sys.platform == "win32", "Windows 검사 환경 확인")
    def test_missing_required_tool_does_not_start_tests(self):
        environment = os.environ.copy()
        environment["PATH"] = ""
        result = subprocess.run([
            sys.executable, "-B", "-X", "utf8", "-W", "error::DeprecationWarning",
            str(self.source / "tools/run_tests.py"),
        ], cwd=self.root, env=environment, capture_output=True, text=True,
            encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Cannot verify the test environment", result.stderr)
        self.assertNotIn("Ran ", result.stderr)

    @unittest.skipUnless(sys.platform == "win32", "Windows 전체 검사 진입점")
    def test_entrypoint_uses_its_repository_instead_of_working_directory(self):
        (self.root / "tests/test_example.py").write_text(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_pass(self): pass\n", encoding="utf-8",
        )
        tools = self.root / "tools"
        tools.mkdir()
        script = tools / "run_tests.py"
        script.write_bytes((self.source / "tools/run_tests.py").read_bytes())
        result = subprocess.run([
            sys.executable, "-B", "-X", "utf8", "-W", "error::DeprecationWarning", str(script),
        ], cwd=tools, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Ran 1 test", result.stderr)


if __name__ == "__main__":
    unittest.main()
