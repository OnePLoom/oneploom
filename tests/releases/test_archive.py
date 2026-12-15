"""실행 전에 파일과 묶음을 검증하고 한 번의 사용이 끝나면 정리한다."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from oneploom.errors import Problem
from oneploom.releases import archive, catalog
from tools.build_release import build_installer, _write_zip


def package(root, extra=None, *, wrong_hash=False):
    files = {"LICENSE": b"license", "oneploom.py": b"", "oneploom-1.0.0-py3-none-any.whl": b"test",
             "lib/oneploom/_version.py": b""}
    files.update(extra or {})
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if wrong_hash:
        hashes["oneploom.py"] = "0" * 64
    files["release.json"] = json.dumps({"version": "1.0.0", "format": 1, "files": hashes,
                                        "wheel": "oneploom-1.0.0-py3-none-any.whl"}).encode()
    path = root / "release.zip"
    _write_zip(path, files)
    data = path.read_bytes()
    return catalog.Asset("1.0.0", 17, len(data), hashlib.sha256(data).hexdigest(), False), data


class ArchiveTests(unittest.TestCase):
    def test_bad_archive_never_runs(self):
        for name in ("../file.py", "lib/oneploom/../test.py", "lib/oneploom/aux.py", "lib/oneploom/_VERSION.py",
                     "lib/oneploom/file:stream.py", "extra.exe", "wrong hash", "changed bytes"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                extra = {name: b""} if " " not in name else None
                asset, data = package(Path(directory), extra, wrong_hash=name == "wrong hash")
                if name == "changed bytes":
                    data = b"x" + data[1:]
                with patch.object(archive, "download", return_value=data), patch.object(archive.subprocess, "run") as run:
                    with self.assertRaises(Problem) as error, archive.open_manager(asset) as manager:
                        manager("command", "install")
                    self.assertEqual(error.exception.reason, "invalid_release")
                    run.assert_not_called()

    def test_verified_zip_uses_isolated_manager_and_cleans_up_on_cancel(self):
        with tempfile.TemporaryDirectory() as directory:
            asset, data = package(Path(directory))
        with patch.object(archive, "download", return_value=data), patch.object(archive.subprocess, "run") as run:
            run.return_value.returncode = 4
            with archive.open_manager(asset) as manager:
                self.assertEqual(manager("command", "install"), 4)
                args, = run.call_args.args
                root = run.call_args.kwargs["cwd"]
                self.assertEqual(args[1:], ["-I", "-B", "-X", "utf8", str(root / "oneploom.py"), "command", "install"])
                self.assertTrue((root / "release.json").is_file())
            self.assertFalse(root.exists())

    def test_installer_pins_the_exact_small_tool(self):
        source = Path(__file__).resolve().parents[2]
        modules = {f"lib/{path.relative_to(source).as_posix()}": path.read_bytes()
                   for path in (source / "oneploom/releases").glob("*.py")}
        modules.update({"lib/oneploom/errors.py": b"", "lib/oneploom/__init__.py": b""})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package(root, modules)
            installer, block = build_installer(root / "release.zip")
            command = block.read_text(encoding="ascii")
            self.assertIn("/releases/download/v1.0.0/oneploom-install.pyz", command)
            self.assertIn(hashlib.sha256(installer.read_bytes()).hexdigest(), command)
            self.assertLess(command.index("Get-FileHash"), command.index("py -3 -I"))
            with zipfile.ZipFile(installer) as application:
                self.assertIn("__main__.py", application.namelist())
                self.assertNotIn("oneploom.py", application.namelist())
                self.assertFalse(any(name.endswith(".whl") for name in application.namelist()))
