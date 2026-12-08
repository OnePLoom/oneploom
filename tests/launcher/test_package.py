import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from tools.build_project import build_project


class ProjectPackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-package-input-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        files = {"oneploom/_version.py": '__version__ = "1.0.0.dev0"',
                 "oneploom/__init__.py": "", "oneploom/cli.py": "# runtime",
                 "oneploom/state/sql/schema.sql": "-- schema", "assets/project/cli.py": "# entry",
                 "LICENSE": "test license"}
        for name, text in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def test_package_has_no_local_data_tests_or_launcher_and_keeps_exact_bytes(self):
        for name in (".harness/active.md", ".oneploom/state/state.db", ".agents/skills/x/SKILL.md",
                     "oneploom/.private/secret.py", "oneploom/__pycache__/secret.pyc",
                     "oneploom/state/sample.db", "oneploom/launcher/cli.py", "tests/test_private.py"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("PRIVATE_VALUE", encoding="utf-8")
        archive = build_project(self.source, self.root / "out")
        with zipfile.ZipFile(archive) as package:
            self.assertEqual(set(package.namelist()), {"cli.py", "LICENSE", "install.json", "lib/oneploom/__init__.py",
                                                       "lib/oneploom/_version.py", "lib/oneploom/cli.py", "lib/oneploom/state/sql/schema.sql"})
            manifest = json.loads(package.read("install.json"))
            for name, digest in manifest["files"].items():
                self.assertEqual(hashlib.sha256(package.read(name)).hexdigest(), digest)
            self.assertFalse(any(b"PRIVATE_VALUE" in package.read(name) for name in package.namelist()))

    def test_build_is_reproducible_and_does_not_overwrite_previous_output(self):
        first = build_project(self.source, self.root / "one")
        second = build_project(self.source, self.root / "two")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        before = first.read_bytes()
        with self.assertRaises(FileExistsError):
            build_project(self.source, self.root / "one")
        self.assertEqual(first.read_bytes(), before)

    def test_version_cannot_escape_output_directory(self):
        (self.source / "oneploom/_version.py").write_text('__version__ = "../outside"')
        with self.assertRaises(ValueError):
            build_project(self.source, self.root / "out")
        self.assertFalse((self.root / "out").exists())
