"""관리 ZIP과 사용자 wheel의 소스 일치, 재현성과 비공개 파일 제외."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from tools.build_release import build_release


class ReleasePackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-package-input-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.files = {"oneploom/_version.py": '__version__ = "1.0.0.dev0"',
                      "oneploom/__init__.py": "", "oneploom/cli.py": "# runtime",
                      "oneploom/state/sql/schema.sql": "-- schema", "assets/manager/oneploom.py": "# manager",
                      "LICENSE": "test license"}
        for name, text in self.files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.wheel = self.root / "oneploom-1.0.0.dev0-py3-none-any.whl"
        self.make_wheel()

    def make_wheel(self, extra=None):
        files = {name: (self.source / name).read_bytes() for name in self.files if name.startswith("oneploom/")}
        info = "oneploom-1.0.0.dev0.dist-info"
        files[f"{info}/licenses/LICENSE"] = (self.source / "LICENSE").read_bytes()
        files[f"{info}/METADATA"] = b"Metadata-Version: 2.4\nName: oneploom\nVersion: 1.0.0.dev0\n\n"
        files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        files[f"{info}/entry_points.txt"] = b"[console_scripts]\noneploom = oneploom.cli:main\n"
        files[f"{info}/RECORD"] = b""
        files.update(extra or {})
        with zipfile.ZipFile(self.wheel, "w") as archive:
            for name, body in files.items():
                if body is not None:
                    archive.writestr(name, body)

    def test_release_contains_same_runtime_and_no_project_bundle_or_private_files(self):
        for name in (".harness/active.md", ".oneploom/state/state.db", ".agents/skills/x/SKILL.md",
                     "oneploom/.private/secret.py", "oneploom/__pycache__/secret.pyc",
                     "oneploom/state/sample.db", "tests/test_private.py"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("PRIVATE_VALUE", encoding="utf-8")
        archive = build_release(self.source, self.wheel, self.root / "out")
        with zipfile.ZipFile(archive) as package:
            self.assertEqual(set(package.namelist()), {"oneploom.py", "LICENSE", "release.json", self.wheel.name,
                "lib/oneploom/__init__.py", "lib/oneploom/_version.py", "lib/oneploom/cli.py", "lib/oneploom/state/sql/schema.sql"})
            manifest = json.loads(package.read("release.json"))
            self.assertEqual(set(manifest), {"format", "version", "wheel", "files"})
            for name, digest in manifest["files"].items():
                self.assertEqual(hashlib.sha256(package.read(name)).hexdigest(), digest)
            self.assertFalse(any(b"PRIVATE_VALUE" in package.read(name) for name in package.namelist()))
            self.assertEqual(package.read("lib/oneploom/cli.py"), (self.source / "oneploom/cli.py").read_bytes())

    def test_build_is_reproducible_and_does_not_overwrite_previous_output(self):
        first = build_release(self.source, self.wheel, self.root / "one")
        second = build_release(self.source, self.wheel, self.root / "two")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        before = first.read_bytes()
        with self.assertRaises(FileExistsError):
            build_release(self.source, self.wheel, self.root / "one")
        self.assertEqual(first.read_bytes(), before)

    def test_project_templates_are_packaged_but_unrelated_markdown_is_not(self):
        name = "oneploom/harness/templates/skills/verify.md"
        self.files[name] = "---\nname: oneploom-verify\ndescription: checks\n---\n"
        path = self.source / name
        path.parent.mkdir(parents=True)
        path.write_text(self.files[name], encoding="utf-8")
        (self.source / "oneploom/private-notes.md").write_bytes(b"PRIVATE_VALUE")
        self.make_wheel()
        with zipfile.ZipFile(build_release(self.source, self.wheel, self.root / "out")) as package:
            self.assertEqual(package.read("lib/" + name), path.read_bytes())
            self.assertNotIn("lib/oneploom/private-notes.md", package.namelist())

    def test_only_public_integration_schema_is_included_with_the_runtime(self):
        name = "oneploom/harness/templates/integration.schema.json"
        self.files[name] = '{"type":"object"}'
        path = self.source / name
        path.parent.mkdir(parents=True)
        path.write_text(self.files[name], encoding="utf-8")
        (path.parent / "private-result.json").write_bytes(b"PRIVATE_VALUE")
        self.make_wheel()
        with zipfile.ZipFile(build_release(self.source, self.wheel, self.root / "out")) as package:
            self.assertEqual(package.read("lib/" + name), path.read_bytes())
            self.assertNotIn("lib/oneploom/harness/templates/private-result.json", package.namelist())

    def test_version_cannot_escape_output_directory(self):
        (self.source / "oneploom/_version.py").write_text('__version__ = "../outside"')
        with self.assertRaises(ValueError):
            build_release(self.source, self.wheel, self.root / "out")
        self.assertFalse((self.root / "out").exists())

    def test_wheel_extra_files_or_different_runtime_cannot_enter_release(self):
        notice = "oneploom-1.0.0.dev0.dist-info/licenses/LICENSE"
        for extra in ({notice: None}, {notice: b"different license"},
                      {".private/data.txt": b"PRIVATE_VALUE"}, {"oneploom/cli.py": b"other runtime"},
                      {"oneploom-1.0.0.dev0.dist-info/METADATA": b"Name: other\nVersion: 1.0.0.dev0\n"}):
            with self.subTest(files=list(extra)):
                self.make_wheel(extra)
                with self.assertRaises(ValueError):
                    build_release(self.source, self.wheel, self.root / "out")
                self.assertFalse((self.root / "out").exists())

    def test_missing_runtime_is_not_replaced_by_manager_source(self):
        with zipfile.ZipFile(self.wheel, "w") as archive:
            archive.writestr("oneploom-1.0.0.dev0.dist-info/METADATA", b"Name: oneploom\nVersion: 1.0.0.dev0\n")
        with self.assertRaises(ValueError):
            build_release(self.source, self.wheel, self.root / "out")

    def test_installer_rejects_a_wheel_with_a_different_command_entry(self):
        from oneploom.errors import Problem
        from oneploom.installation.environment import inspect_wheel
        expected = hashlib.sha256(self.wheel.read_bytes()).hexdigest()
        observed = inspect_wheel(self.wheel, sha256=expected, version="1.0.0.dev0")
        self.assertEqual(observed.sha256, expected)
        for entry in (b"[console_scripts]\noneploom = other:main\n",
                      b"[console_scripts]\noneploom = oneploom.cli:main\nother = other:main\n",
                      b"not an entry point document"):
            with self.subTest(entry=entry):
                self.make_wheel({"oneploom-1.0.0.dev0.dist-info/entry_points.txt": entry})
                with self.assertRaises(Problem) as caught:
                    inspect_wheel(self.wheel, sha256=hashlib.sha256(self.wheel.read_bytes()).hexdigest(), version="1.0.0.dev0")
                self.assertEqual(caught.exception.reason, "invalid_release")
