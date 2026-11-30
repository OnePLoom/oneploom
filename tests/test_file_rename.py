"""실제 Windows 파일의 식별 대조, 이름 변경과 충돌/중단 보존."""

import ctypes
import hashlib
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import oneploom.platforms.windows.files as files
from oneploom.platforms.windows import constants as win32
from oneploom.platforms.windows.files import file_api, file_state, protected_file, rename_file
from oneploom.errors import Problem


def set_junction(path, target=None):
    """시험에서 만든 디렉토리에만 재분석 지점을 설정/해제한다. 대상 디렉토리는 지우지 않는다."""
    from ctypes import wintypes
    api = file_api()
    api.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    api.DeviceIoControl.restype = wintypes.BOOL
    share = win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE | win32.FILE_SHARE_DELETE
    flags = win32.FILE_FLAG_OPEN_REPARSE_POINT | win32.FILE_FLAG_BACKUP_SEMANTICS
    handle = api.CreateFileW(str(path), win32.GENERIC_WRITE, share, None, win32.OPEN_EXISTING, flags, None)
    if handle == win32.INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if target is None:
            value = struct.pack("<IHH", stat.IO_REPARSE_TAG_MOUNT_POINT, 0, 0)
            control = win32.FSCTL_DELETE_REPARSE_POINT  # 폴더 삭제가 아니라 연결 정보 해제
        else:
            substitute = ("\\??\\" + str(target)).encode("utf-16-le")
            display = str(target).encode("utf-16-le")
            paths = substitute + b"\0\0" + display + b"\0\0"
            value = struct.pack("<IHHHHHH", stat.IO_REPARSE_TAG_MOUNT_POINT, 8 + len(paths), 0,
                                0, len(substitute), len(substitute) + 2, len(display)) + paths
            control = win32.FSCTL_SET_REPARSE_POINT
        buffer = ctypes.create_string_buffer(value)
        returned = wintypes.DWORD()
        if not api.DeviceIoControl(handle, control, buffer, len(value), None, 0,
                                   ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        files.close_handle(api, handle)


@unittest.skipUnless(os.name == "nt", "실제 Windows 파일 이름 변경 검사")
class RenameTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-rename-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.folder = self.root / "한글 ' # 10% & 자료"
        self.folder.mkdir()
        self.path = self.folder / "config.json"
        self.original = b'\xef\xbb\xbf{"key":"value"}\r\n'
        self.path.write_bytes(self.original)

    def run_child(self, source, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", source, *map(str, args)],
                              capture_output=True, text=True, timeout=10)

    def test_state_hashes_whole_file_and_preserves_position(self):
        for body in (b"", self.original, b"x" * 270000 + b"tail"):
            self.path.write_bytes(body)
            with protected_file(self.path) as stream:
                stream.seek(7)
                state = file_state(stream)
                self.assertEqual(stream.tell(), 7)
                self.assertEqual(state.sha256, hashlib.sha256(body).hexdigest())
                info = os.fstat(stream.fileno())
                self.assertEqual((state.device, state.inode), (info.st_dev, info.st_ino))

    def test_rename_preserves_file_and_open_stream(self):
        destination = self.folder / "보존 😀 𠀋 # %.json"
        with protected_file(self.path, rename=True) as stream:
            state = file_state(stream)
            stream.seek(4)
            rename_file(stream, destination, expected=state)
            self.assertEqual(stream.tell(), 4)
            self.assertEqual(file_state(stream), state)
            stream.seek(0)
            self.assertEqual(stream.read(), self.original)
            with self.assertRaises(OSError):
                destination.write_bytes(b"bad")
        self.assertFalse(self.path.exists())
        self.assertEqual(destination.read_bytes(), self.original)
        with protected_file(destination) as stream:
            self.assertEqual(file_state(stream), state)

    def test_same_volume_other_folder_rename_and_return(self):
        folder = self.root / "보존"
        folder.mkdir()
        destination = folder / "old.json"
        with protected_file(self.path, rename=True) as stream:
            state = file_state(stream)
            rename_file(stream, destination, expected=state)
            rename_file(stream, self.path, expected=state)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(destination.exists())
        folder.rename(self.root / "released")

    def test_destination_file_is_never_overwritten_even_with_same_bytes(self):
        destination = self.folder / "saved.json"
        for body in (b"user edit", self.original):
            destination.write_bytes(body)
            identity = destination.stat().st_ino
            with protected_file(self.path, rename=True) as stream:
                with self.assertRaises(Problem) as caught:
                    rename_file(stream, destination, expected=file_state(stream))
                self.assertEqual(caught.exception.reason, "file_destination_exists")
            self.assertEqual(self.path.read_bytes(), self.original)
            self.assertEqual(destination.read_bytes(), body)
            self.assertEqual(destination.stat().st_ino, identity)

    def test_destination_directory_is_preserved(self):
        destination = self.folder / "occupied"
        destination.mkdir()
        child = destination / "keep.txt"
        child.write_bytes(b"keep")
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem):
                rename_file(stream, destination, expected=file_state(stream))
        self.assertEqual(child.read_bytes(), b"keep")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_missing_destination_parent_is_not_created(self):
        destination = self.root / "absent/saved.json"
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "file_not_found")
        self.assertFalse(destination.parent.exists())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_invalid_destination_paths_do_not_change_source(self):
        destinations = [Path("saved.json"), self.folder / ".." / "saved.json",
                        Path("C:saved.json"), Path("\\\\server\\share\\saved.json"),
                        Path("\\\\?\\C:\\saved.json"), Path(str(self.path) + ":stream"),
                        Path(self.path.anchor)]
        with protected_file(self.path, rename=True) as stream:
            state = file_state(stream)
            for destination in destinations:
                with self.subTest(destination=destination), self.assertRaises(Problem) as caught:
                    rename_file(stream, destination, expected=state)
                self.assertEqual(caught.exception.reason, "unsupported_file_location")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_source_and_destination_must_differ(self):
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, self.path, expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "invalid_file_request")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_changed_body_rejects_old_state(self):
        with protected_file(self.path) as stream:
            state = file_state(stream)
        self.path.write_bytes(b"later user edit")
        destination = self.folder / "saved.json"
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=state)
            self.assertEqual(caught.exception.reason, "file_changed")
        self.assertEqual(self.path.read_bytes(), b"later user edit")
        self.assertFalse(destination.exists())

    def test_replaced_file_with_same_body_rejects_old_identity(self):
        with protected_file(self.path) as stream:
            state = file_state(stream)
        replacement = self.folder / "replacement.json"
        replacement.write_bytes(self.original)
        os.replace(replacement, self.path)
        self.assertNotEqual(self.path.stat().st_ino, state.inode)
        destination = self.folder / "saved.json"
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=state)
            self.assertEqual(caught.exception.reason, "file_changed")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(destination.exists())

    def test_rename_access_does_not_grant_data_write(self):
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(OSError):
                os.write(stream.fileno(), b"bad")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_normal_read_handle_cannot_rename(self):
        destination = self.folder / "saved.json"
        with protected_file(self.path) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "file_access_denied")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(destination.exists())

    def test_invalid_rename_flag_and_missing_state_have_no_effect(self):
        with self.assertRaises(Problem) as caught:
            with protected_file(self.path, rename="yes"):
                self.fail("invalid option accepted")
        self.assertEqual(caught.exception.reason, "invalid_file_request")
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, self.folder / "saved.json", expected=None)
            self.assertEqual(caught.exception.reason, "invalid_file_request")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_destination_junction_parent_is_rejected(self):
        folder = self.root / "destination"
        folder.mkdir()
        link = self.root / "junction"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(folder)],
                                capture_output=True)
        self.assertEqual(result.returncode, 0)
        with protected_file(self.path, rename=True) as stream:
            with self.assertRaises(Problem) as caught:
                rename_file(stream, link / "saved.json", expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "unsupported_file")
        link.rmdir()
        self.assertFalse((folder / "saved.json").exists())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_late_destination_creation_by_other_process_is_preserved(self):
        destination = self.folder / "saved.json"
        rename = files.rename_handle

        def race(*args):
            result = self.run_child("from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'user')",
                                    destination)
            self.assertEqual(result.returncode, 0, result.stderr)
            return rename(*args)

        with protected_file(self.path, rename=True) as stream:
            with patch("oneploom.platforms.windows.files.rename_handle", side_effect=race), self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "file_destination_exists")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(destination.read_bytes(), b"user")

    def test_late_hard_link_retains_original_bytes_after_rename_and_new_file(self):
        destination = self.folder / "saved.json"
        alias = self.folder / "alias.json"
        rename = files.rename_handle

        def race(*args):
            result = self.run_child("import os,sys; os.link(sys.argv[1],sys.argv[2])", self.path, alias)
            self.assertEqual(result.returncode, 0, result.stderr)
            return rename(*args)

        with protected_file(self.path, rename=True) as stream:
            state = file_state(stream)
            with patch("oneploom.platforms.windows.files.rename_handle", side_effect=race):
                rename_file(stream, destination, expected=state)
            self.path.write_bytes(b"new independent file")
            self.assertEqual(file_state(stream), state)
        self.assertEqual(destination.read_bytes(), self.original)
        self.assertEqual(alias.read_bytes(), self.original)
        self.assertEqual(self.path.read_bytes(), b"new independent file")

    def test_existing_alias_as_destination_is_not_overwritten(self):
        alias = self.folder / "alias.json"
        with protected_file(self.path, rename=True) as stream:
            state = file_state(stream)
            os.link(self.path, alias)
            with self.assertRaises(Problem) as caught:
                rename_file(stream, alias, expected=state)
            self.assertEqual(caught.exception.reason, "file_destination_exists")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(alias.read_bytes(), self.original)

    def test_late_destination_alias_keeps_same_file_identity_and_data(self):
        destination = self.folder / "late-alias.json"
        rename = files.rename_handle

        def race(*args):
            result = self.run_child("import os,sys; os.link(sys.argv[1],sys.argv[2])", self.path, destination)
            self.assertEqual(result.returncode, 0, result.stderr)
            return rename(*args)

        with protected_file(self.path, rename=True) as stream:
            state = file_state(stream)
            with patch("oneploom.platforms.windows.files.rename_handle", side_effect=race):
                rename_file(stream, destination, expected=state)
        self.assertFalse(self.path.exists())
        with protected_file(destination) as stream:
            self.assertEqual(file_state(stream), state)
            self.assertEqual(stream.read(), self.original)

    def test_empty_parent_is_protected_without_child_file_handle(self):
        from oneploom.platforms.windows.files import protected_parents
        folder = self.root / "empty"
        folder.mkdir()
        source = "import os,sys; os.rename(sys.argv[1],sys.argv[2])"
        with protected_parents(file_api(), folder / "absent.json"):
            result = self.run_child(source, folder, self.root / "moved")
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(folder.is_dir())
        folder.rename(self.root / "moved")

    def test_both_parent_paths_are_protected_during_rename(self):
        folder = self.root / "destination"
        folder.mkdir()
        destination = folder / "saved.json"
        rename = files.rename_handle
        child = """
import os,sys
try:
    os.rename(sys.argv[1],sys.argv[2])
except OSError:
    raise SystemExit(12)
"""

        def attempt(*args):
            for parent in (self.folder, folder):
                result = self.run_child(child, parent, self.root / "moved")
                self.assertEqual(result.returncode, 12, result.stderr)
            return rename(*args)

        with protected_file(self.path, rename=True) as stream:
            with patch("oneploom.platforms.windows.files.rename_handle", side_effect=attempt):
                rename_file(stream, destination, expected=file_state(stream))
        folder.rename(self.root / "released")

    def test_rename_preserves_attributes_stream_and_security(self):
        from ctypes import wintypes
        destination = self.folder / "saved.json"
        Path(str(self.path) + ":oneploom-test").write_bytes(b"additional data")
        security_api = ctypes.WinDLL("advapi32", use_last_error=True)
        security_api.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                                                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        security_api.GetFileSecurityW.restype = wintypes.BOOL

        def security(path):
            size = wintypes.DWORD()
            security_api.GetFileSecurityW(str(path), win32.DACL_SECURITY_INFORMATION, None, 0, ctypes.byref(size))
            self.assertEqual(ctypes.get_last_error(), win32.ERROR_INSUFFICIENT_BUFFER)
            buffer = ctypes.create_string_buffer(size.value)
            self.assertTrue(security_api.GetFileSecurityW(str(path), win32.DACL_SECURITY_INFORMATION,
                                                        buffer, len(buffer), ctypes.byref(size)))
            return buffer.raw[:size.value]

        result = subprocess.run(["icacls.exe", str(self.path), "/inheritance:d"], capture_output=True)
        self.assertEqual(result.returncode, 0)
        before_security = security(self.path)
        api = file_api()
        api.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        api.SetFileAttributesW.restype = wintypes.BOOL
        attributes = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_ARCHIVE
        self.assertTrue(api.SetFileAttributesW(str(self.path), attributes))
        before = self.path.stat()
        try:
            with protected_file(self.path, rename=True) as stream:
                rename_file(stream, destination, expected=file_state(stream))
            after = destination.stat()
            self.assertEqual(after.st_file_attributes, before.st_file_attributes)
            self.assertEqual(after.st_birthtime_ns, before.st_birthtime_ns)
            self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(security(destination), before_security)
            self.assertEqual(Path(str(destination) + ":oneploom-test").read_bytes(), b"additional data")
            self.assertEqual(destination.read_bytes(), self.original)
        finally:
            for path in (self.path, destination):
                if path.exists():
                    self.assertTrue(api.SetFileAttributesW(str(path), stat.FILE_ATTRIBUTE_NORMAL))

    def test_rename_api_failure_preserves_files_and_releases_parents(self):
        destination = self.folder / "saved.json"
        for code, reason in ((183, "file_destination_exists"), (5, "file_access_denied"),
                             (32, "file_busy"), (17, "unsupported_file_location"),
                             (87, "file_rename_failed")):
            with protected_file(self.path, rename=True) as stream:
                with self.subTest(code=code), patch("oneploom.platforms.windows.files.rename_handle", return_value=code):
                    with self.assertRaises(Problem) as caught:
                        rename_file(stream, destination, expected=file_state(stream))
                self.assertEqual(caught.exception.reason, reason)
            self.assertEqual(self.path.read_bytes(), self.original)
            self.assertFalse(destination.exists())
            self.folder.rename(self.root / "released")
            (self.root / "released").rename(self.folder)

    def test_postcheck_failure_keeps_moved_file_without_automatic_rollback(self):
        destination = self.folder / "saved.json"
        check = files.check_handle

        def failed(api, handle, path, **options):
            if path == destination:
                raise Problem("file_information_failed", "injected after rename")
            return check(api, handle, path, **options)

        with protected_file(self.path, rename=True) as stream:
            with patch("oneploom.platforms.windows.files.check_handle", side_effect=failed), self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "file_information_failed")
        self.assertFalse(self.path.exists())
        self.assertEqual(destination.read_bytes(), self.original)
        self.folder.rename(self.root / "released")

    def test_late_destination_junction_does_not_redirect_rename(self):
        parent = self.root / "destination"
        parent.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        destination = parent / "saved.json"
        rename = files.rename_handle
        changed = False

        def redirect(*args):
            nonlocal changed
            result = self.run_child("""
import sys
from pathlib import Path
from tests.test_file_rename import set_junction
set_junction(Path(sys.argv[1]), Path(sys.argv[2]))
""", parent, outside)
            self.assertEqual(result.returncode, 0, result.stderr)
            changed = True
            return rename(*args)

        try:
            with protected_file(self.path, rename=True) as stream:
                with patch("oneploom.platforms.windows.files.rename_handle", side_effect=redirect):
                    with self.assertRaises(Problem) as caught:
                        rename_file(stream, destination, expected=file_state(stream))
                self.assertEqual(caught.exception.reason, "file_rename_failed")
            self.assertEqual(self.path.read_bytes(), self.original)
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            if changed:
                set_junction(parent)
        self.assertEqual(list(parent.iterdir()), [])

    def test_close_failure_after_rename_keeps_actual_file(self):
        destination = self.folder / "saved.json"
        api = Mock(wraps=file_api())
        close = api.CloseHandle._mock_wraps

        def fail_after_close(handle):
            self.assertTrue(close(handle))
            return 0

        with protected_file(self.path, rename=True) as stream:
            api.CloseHandle.side_effect = fail_after_close
            with patch("oneploom.platforms.windows.files.file_api", return_value=api), self.assertRaises(Problem) as caught:
                rename_file(stream, destination, expected=file_state(stream))
            self.assertEqual(caught.exception.reason, "file_close_failed")
        self.assertFalse(self.path.exists())
        self.assertEqual(destination.read_bytes(), self.original)
        self.folder.rename(self.root / "released")

    def test_interruption_before_and_after_native_rename_preserves_actual_result(self):
        destination = self.folder / "saved.json"
        for after in (False, True):
            rename = files.rename_handle

            def interrupt(*args):
                if after:
                    self.assertEqual(rename(*args), 0)
                raise KeyboardInterrupt()

            with protected_file(self.path, rename=True) as stream:
                with patch("oneploom.platforms.windows.files.rename_handle", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                    rename_file(stream, destination, expected=file_state(stream))
            current = destination if after else self.path
            self.assertEqual(current.read_bytes(), self.original)
            self.assertFalse((self.path if after else destination).exists())
        self.folder.rename(self.root / "released")

    def test_actual_process_exit_before_and_after_rename(self):
        destination = self.folder / "saved.json"
        source = """
import os,sys
from pathlib import Path
from oneploom.platforms.windows.files import protected_file, file_state, rename_file
with protected_file(Path(sys.argv[1]), rename=True) as stream:
    state = file_state(stream)
    if sys.argv[3] == 'after':
        rename_file(stream,Path(sys.argv[2]),expected=state)
    os._exit(17)
"""
        with protected_file(self.path) as stream:
            state = file_state(stream)
        for phase in ("before", "after"):
            result = self.run_child(source, self.path, destination, phase)
            self.assertEqual(result.returncode, 17, result.stderr)
            current = self.path if phase == "before" else destination
            with protected_file(current) as stream:
                self.assertEqual(file_state(stream), state)
            self.assertFalse((destination if phase == "before" else self.path).exists())
        self.folder.rename(self.root / "released")


if __name__ == "__main__":
    unittest.main()
