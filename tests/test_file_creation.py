"""후보의 신규 생성, 기존 대상 보존과 실제 Windows 경합/중단 검사."""

import ctypes
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import oneploom.platforms.windows.files as files
from oneploom.platforms.windows import constants as win32
from oneploom.platforms.windows.files import candidate_file, file_api, file_state, protected_file
from oneploom.errors import Problem
from tests.test_file_rename import set_junction


@unittest.skipUnless(os.name == "nt", "실제 Windows 후보 생성 검사")
class CreationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-create-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.folder = self.root / "준비 ' # % &"
        self.folder.mkdir()
        self.path = self.folder / "새 설정 😀 𠀋.json"

    def run_child(self, source, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", source, *map(str, args)],
                              capture_output=True, text=True, timeout=10)

    def test_new_file_read_write_truncate_flush_identity_and_noninheritance(self):
        body = b'\xef\xbb\xbf{"wiki":"new"}\r\n'
        with candidate_file(self.path) as stream:
            self.assertEqual(stream.read(), b"")
            self.assertFalse(os.get_inheritable(stream.fileno()))
            self.assertEqual(stream.write(body + b"extra"), len(body) + 5)
            stream.truncate(len(body))
            os.fsync(stream.fileno())
            stream.seek(0)
            self.assertEqual(stream.read(), body)
            state = file_state(stream)
            self.assertEqual(state.sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(self.path.read_bytes(), body)
        with protected_file(self.path) as stream:
            self.assertEqual(file_state(stream), state)

    def test_existing_file_content_and_identity_are_unchanged(self):
        for body in (b"", b"user change"):
            self.path.write_bytes(body)
            identity = self.path.stat().st_ino
            with self.assertRaises(Problem) as caught, candidate_file(self.path):
                self.fail("opened an existing file")
            self.assertEqual(caught.exception.reason, "file_destination_exists")
            self.assertEqual(self.path.read_bytes(), body)
            self.assertEqual(self.path.stat().st_ino, identity)

    def test_existing_directory_and_child_are_preserved(self):
        self.path.mkdir()
        child = self.path / "keep"
        child.write_bytes(b"user")
        with self.assertRaises(Problem), candidate_file(self.path):
            self.fail("opened a directory")
        self.assertEqual(child.read_bytes(), b"user")

    def test_readonly_existing_file_is_preserved(self):
        self.path.write_bytes(b"readonly")
        self.path.chmod(stat.S_IREAD)
        self.addCleanup(self.path.chmod, stat.S_IWRITE)
        before = self.path.stat()
        with self.assertRaises(Problem), candidate_file(self.path):
            self.fail("opened a readonly file")
        after = self.path.stat()
        self.assertEqual(after.st_file_attributes, before.st_file_attributes)
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(self.path.read_bytes(), b"readonly")

    def test_existing_hard_link_is_preserved(self):
        original = self.root / "user"
        original.write_bytes(b"user")
        os.link(original, self.path)
        with self.assertRaises(Problem), candidate_file(self.path):
            self.fail("opened a linked file")
        self.assertEqual(original.read_bytes(), b"user")
        self.assertEqual(self.path.stat().st_ino, original.stat().st_ino)

    def test_missing_parent_is_not_created(self):
        path = self.root / "missing" / "candidate"
        with self.assertRaises(Problem) as caught, candidate_file(path):
            self.fail("made a missing parent")
        self.assertEqual(caught.exception.reason, "file_not_found")
        self.assertFalse(path.parent.exists())

    def test_invalid_paths_do_not_reach_creation(self):
        values = (Path("relative"), self.folder / ".." / "wrong", Path(self.root.anchor),
                  Path(r"\\server\share\file"), Path(r"\\?\C:\file"),
                  self.folder / "file:stream")
        for value in values:
            with self.subTest(value=value), patch("oneploom.platforms.windows.files.create_handle") as create:
                with self.assertRaises(Problem), candidate_file(value):
                    self.fail("invalid location accepted")
                create.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_existing_junction_parent_is_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        set_junction(self.folder, outside)
        try:
            with self.assertRaises(Problem), candidate_file(self.path):
                self.fail("junction accepted")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            set_junction(self.folder)

    def test_late_other_process_creation_is_preserved(self):
        create = files.create_handle

        def race(*args, **kwargs):
            p = self.run_child("from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'late')", self.path)
            self.assertEqual(p.returncode, 0, p.stderr)
            return create(*args, **kwargs)

        with patch("oneploom.platforms.windows.files.create_handle", side_effect=race):
            with self.assertRaises(Problem) as caught, candidate_file(self.path):
                self.fail("late file overwritten")
        self.assertEqual(caught.exception.reason, "file_destination_exists")
        self.assertEqual(self.path.read_bytes(), b"late")

    def test_late_parent_junction_creates_nothing_outside(self):
        outside = self.root / "outside"
        outside.mkdir()
        create = files.create_handle

        def race(*args, **kwargs):
            set_junction(self.folder, outside)
            return create(*args, **kwargs)

        try:
            with patch("oneploom.platforms.windows.files.create_handle", side_effect=race):
                with self.assertRaises(Problem) as caught, candidate_file(self.path):
                    self.fail("late junction followed")
            self.assertEqual(caught.exception.reason, "file_create_failed")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            set_junction(self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_handle_blocks_other_process_access_until_context_ends(self):
        source = """
from pathlib import Path
import os,sys
p=Path(sys.argv[1]); action=sys.argv[2]
try:
    if action=='read': p.read_bytes()
    elif action=='write': p.write_bytes(b'bad')
    elif action=='delete': p.unlink()
    elif action=='replace': os.replace(sys.argv[3], p)
    elif action=='parent': os.rename(p.parent, sys.argv[3])
except OSError:
    raise SystemExit(12)
"""
        other = self.root / "other"
        other.write_bytes(b"other")
        with candidate_file(self.path) as stream:
            stream.write(b"prepared")
            for action in ("read", "write", "delete", "replace", "parent"):
                target = self.root / "moved" if action == "parent" else other
                p = self.run_child(source, self.path, action, target)
                self.assertEqual(p.returncode, 12, (action, p.stderr))
            self.assertEqual(other.read_bytes(), b"other")
        self.assertEqual(self.path.read_bytes(), b"prepared")
        self.folder.rename(self.root / "released")

    def test_exception_and_keyboard_interrupt_retain_partial_file(self):
        for index, error in enumerate((RuntimeError("injected"), KeyboardInterrupt())):
            path = self.folder / str(index)
            with self.assertRaises(type(error)), candidate_file(path) as stream:
                stream.write(b"partial")
                raise error
            self.assertEqual(path.read_bytes(), b"partial")
        self.folder.rename(self.root / "released")

    def test_process_exit_retains_partial_file_and_releases_handles(self):
        source = """
from pathlib import Path
import os,sys
from oneploom.platforms.windows.files import candidate_file
with candidate_file(Path(sys.argv[1])) as stream:
    stream.write(b'partial')
    os.fsync(stream.fileno())
    os._exit(17)
"""
        p = self.run_child(source, self.path)
        self.assertEqual(p.returncode, 17, p.stderr)
        self.assertEqual(self.path.read_bytes(), b"partial")
        self.folder.rename(self.root / "released")

    def test_path_check_failure_retains_created_file_and_releases_it(self):
        check = files.check_handle

        def fail_file(*args, **kwargs):
            if not kwargs["directory"]:
                raise Problem("file_path_changed", "injected")
            return check(*args, **kwargs)

        with patch("oneploom.platforms.windows.files.check_handle", side_effect=fail_file):
            with self.assertRaises(Problem), candidate_file(self.path):
                self.fail("unchecked file used")
        self.assertEqual(self.path.read_bytes(), b"")
        self.folder.rename(self.root / "released")

    def test_conversion_failure_retains_file_and_closes_handle(self):
        for index, target in enumerate(("msvcrt.open_osfhandle", "oneploom.platforms.windows.files.os.fdopen")):
            path = self.folder / str(index)
            with patch(target, side_effect=OSError("injected")):
                with self.assertRaises(OSError), candidate_file(path):
                    self.fail("failed conversion ignored")
            self.assertEqual(path.read_bytes(), b"")
        self.folder.rename(self.root / "released")

    def test_native_failure_does_not_fall_back_to_path_creation(self):
        load = ctypes.WinDLL
        for status, reason in ((win32.STATUS_ACCESS_DENIED, "file_access_denied"),
                               (win32.STATUS_SHARING_VIOLATION, "file_busy"),
                               (win32.STATUS_INVALID_PARAMETER, "file_create_failed")):
            native = Mock(wraps=load("ntdll"))
            native.NtCreateFile.return_value = status

            def api(name, **kwargs):
                return native if name == "ntdll" else load(name, **kwargs)

            with self.subTest(status=status), patch("oneploom.platforms.windows.files.ctypes.WinDLL", side_effect=api):
                with self.assertRaises(Problem) as caught, candidate_file(self.path):
                    self.fail("creation error ignored")
                self.assertEqual(caught.exception.reason, reason)
            self.assertFalse(self.path.exists())
        self.folder.rename(self.root / "released")

    def test_unconfirmed_created_status_releases_handle_without_deleting(self):
        load = ctypes.WinDLL
        native = Mock(wraps=load("ntdll"))
        create = native.NtCreateFile._mock_wraps

        def wrong_status(*args):
            result = create(*args)
            self.assertEqual(result, 0)
            ctypes.cast(args[3], ctypes.POINTER(files.IoStatus)).contents.information = win32.FILE_OPENED
            return result

        native.NtCreateFile.side_effect = wrong_status

        def api(name, **kwargs):
            return native if name == "ntdll" else load(name, **kwargs)

        with patch("oneploom.platforms.windows.files.ctypes.WinDLL", side_effect=api):
            with self.assertRaises(Problem) as caught, candidate_file(self.path):
                self.fail("unconfirmed create accepted")
        self.assertEqual(caught.exception.reason, "file_create_failed")
        self.assertEqual(self.path.read_bytes(), b"")
        self.folder.rename(self.root / "released")

    def test_late_hard_link_is_visible_and_is_not_promised_to_be_blocked(self):
        alias = self.root / "alias"
        with candidate_file(self.path) as stream:
            stream.write(b"before")
            p = self.run_child("import os,sys; os.link(sys.argv[1],sys.argv[2])", self.path, alias)
            self.assertEqual(p.returncode, 0, p.stderr)
            stream.seek(0)
            stream.write(b"after!")
        self.assertEqual(alias.read_bytes(), b"after!")
        self.assertEqual(self.path.read_bytes(), b"after!")

    def test_unrepresentable_unicode_name_creates_nothing(self):
        path = self.folder / "broken-\ud800"
        with self.assertRaises(Problem) as caught, candidate_file(path):
            self.fail("invalid Unicode name accepted")
        self.assertEqual(caught.exception.reason, "invalid_file_request")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_oversized_name_is_not_truncated_to_another_name(self):
        path = self.folder / ("a" * 33000)
        with self.assertRaises(Problem) as caught, candidate_file(path):
            self.fail("oversized name accepted")
        self.assertEqual(caught.exception.reason, "invalid_file_request")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_stream_close_failure_preserves_written_file(self):
        open_stream = os.fdopen

        def failing_stream(*args, **kwargs):
            stream = open_stream(*args, **kwargs)
            wrapper = Mock(wraps=stream)

            def fail_close():
                stream.close()
                raise OSError("injected after actual close")

            wrapper.close.side_effect = fail_close
            return wrapper

        with patch("oneploom.platforms.windows.files.os.fdopen", side_effect=failing_stream):
            with self.assertRaises(Problem) as caught, candidate_file(self.path) as stream:
                stream.write(b"prepared")
        self.assertEqual(caught.exception.reason, "file_close_failed")
        self.assertEqual(self.path.read_bytes(), b"prepared")
        self.folder.rename(self.root / "released")


if __name__ == "__main__":
    unittest.main()
