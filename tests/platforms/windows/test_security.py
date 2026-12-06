"""실제 Windows의 새 폴더/자식/DB 권한과 실패 시 보존을 확인한다."""

from contextlib import closing
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from oneploom.errors import Problem
from oneploom.platforms.windows import constants as win32, security
from oneploom.platforms.windows.security import private_directory
from oneploom.state.setup import reserve_setup_record
from tests.test_file_rename import set_junction


SOURCE = Path(__file__).resolve().parents[3]


def access_text(path):
    """제품의 열린 핸들 검증과 별도로 경로의 보안 설명자를 Win32로 읽는다."""
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    api.GetFileSecurityW.restype = wintypes.BOOL
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD)]
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    flags = win32.OWNER_SECURITY_INFORMATION | win32.DACL_SECURITY_INFORMATION
    size = wintypes.DWORD()
    api.GetFileSecurityW(str(path), flags, None, 0, ctypes.byref(size))
    if ctypes.get_last_error() != win32.ERROR_INSUFFICIENT_BUFFER:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_string_buffer(size.value)
    if not api.GetFileSecurityW(str(path), flags, buffer, len(buffer), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    text = ctypes.c_void_p()
    if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            buffer, win32.SDDL_REVISION_1, flags, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(text)
    finally:
        if kernel.LocalFree(text):
            raise ctypes.WinError(ctypes.get_last_error())


@unittest.skipUnless(os.name == "nt", "실제 Windows 접근 권한 검사")
class PrivateDirectoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-access-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "상태 # 10%"

    def acl(self, path, *arguments):
        result = subprocess.run(["icacls.exe", str(path), *arguments], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_parent_read_write_grants_do_not_reach_new_state(self):
        self.acl(self.root, "/grant", "*S-1-1-0:(OI)(CI)F")
        parent_before = access_text(self.root)
        self.assertIn(";;;WD)", parent_before)
        with private_directory(self.path):
            before = access_text(self.path)
            self.assertIn("D:P", before)
            self.assertNotIn(";;;WD)", before)
            self.assertNotIn(";;;BU)", before)
            self.assertIn(";;;SY)", before)
            self.assertIn(";;;BA)", before)
            (self.path / "note.txt").write_text("private content", encoding="utf8")
        self.assertEqual(access_text(self.path), before)
        self.assertEqual(access_text(self.root), parent_before)
        self.assertNotIn(";;;WD)", access_text(self.path / "note.txt"))
        self.assertEqual((self.path / "note.txt").read_text(), "private content")

    def test_nested_files_database_and_journal_inherit_protection(self):
        self.acl(self.root, "/grant", "*S-1-1-0:(OI)(CI)R")
        with private_directory(self.path):
            state = self.path / "state"
            state.mkdir()
            with closing(sqlite3.connect(state / "state.db")) as db, db:
                db.execute("CREATE TABLE notes (body TEXT)")
                db.execute("INSERT INTO notes VALUES ('kept')")
                for path in (state, state / "state.db", state / "state.db-journal"):
                    self.assertNotIn(";;;WD)", access_text(path))
                    self.assertIn(";;;SY)", access_text(path))
            with closing(sqlite3.connect(state / "state.db")) as db:
                self.assertEqual(db.execute("SELECT body FROM notes").fetchall(), [("kept",)])

    def test_new_child_can_be_verified_under_the_current_process_owner(self):
        with private_directory(self.path):
            child = self.path / "note.txt"
            child.write_bytes(b"private content")
            owner = access_text(child).partition("D:")[0]
            try:
                security.check_private_child(child)
            except Problem as error:
                self.fail(f"{error.reason}: {error}; "
                          f"child_owner_is_administrators={owner == 'O:BA'}; "
                          f"same_owner_as_parent={owner == access_text(self.path).partition('D:')[0]}")
            self.assertEqual(child.read_bytes(), b"private content")

    def test_existing_empty_or_populated_directory_is_preserved(self):
        self.path.mkdir()
        for populated in (False, True):
            with self.subTest(populated=populated):
                if populated:
                    (self.path / "user.txt").write_text("keep")
                before = access_text(self.path)
                with self.assertRaises(Problem) as error, private_directory(self.path):
                    self.fail("existing directory was reused")
                self.assertEqual(error.exception.reason, "file_destination_exists")
                self.assertEqual(access_text(self.path), before)
                if populated:
                    self.assertEqual((self.path / "user.txt").read_text(), "keep")

    def test_existing_file_is_not_replaced(self):
        self.path.write_bytes(b"keep")
        before = access_text(self.path)
        with self.assertRaises(Problem), private_directory(self.path):
            self.fail("existing file was replaced")
        self.assertEqual(self.path.read_bytes(), b"keep")
        self.assertEqual(access_text(self.path), before)

    def test_parent_junction_is_rejected_without_target_write(self):
        target = self.root / "target"
        target.mkdir()
        link = self.root / "link"
        link.mkdir()
        set_junction(link, target)
        with self.assertRaises(Problem), private_directory(link / "new"):
            self.fail("junction followed")
        self.assertEqual(list(target.iterdir()), [])

    def test_missing_parent_is_not_implicitly_created(self):
        with self.assertRaises(Problem), private_directory(self.root / "absent" / "new"):
            self.fail("parent created")
        self.assertFalse((self.root / "absent").exists())

    def test_failed_access_verification_leaves_empty_candidate(self):
        with patch.object(security, "_check_access", side_effect=Problem("state_protection_failed", "injected")):
            with self.assertRaises(Problem), private_directory(self.path):
                self.fail("contents must not be written before verification")
        self.assertEqual(list(self.path.iterdir()), [])
        with self.assertRaises(Problem), private_directory(self.path):
            self.fail("failed candidate reused")

    def test_changed_permissions_are_not_silently_repaired(self):
        with self.assertRaises(Problem) as error:
            with private_directory(self.path):
                (self.path / "note.txt").write_text("keep")
                self.acl(self.path, "/grant", "*S-1-1-0:R")
        self.assertEqual(error.exception.reason, "state_protection_changed")
        self.assertIn(";;;WD)", access_text(self.path))
        self.assertEqual((self.path / "note.txt").read_text(), "keep")

    def test_exception_preserves_protected_contents_and_releases_handles(self):
        with self.assertRaises(KeyboardInterrupt):
            with private_directory(self.path):
                (self.path / "note.txt").write_bytes(b"keep")
                raise KeyboardInterrupt()
        before = access_text(self.path)
        renamed = self.root / "kept"
        self.path.rename(renamed)
        self.assertEqual((renamed / "note.txt").read_bytes(), b"keep")
        self.assertEqual(access_text(renamed), before)

    def test_parent_cannot_be_moved_while_creating_state(self):
        with private_directory(self.path):
            with self.assertRaises(OSError):
                self.root.rename(self.root.with_name(self.root.name + "-moved"))

    def test_process_exit_leaves_access_policy_and_contents(self):
        command = [sys.executable, "-B", "-c", """
import os,sys
from pathlib import Path
from oneploom.platforms.windows.security import private_directory
with private_directory(Path(sys.argv[1])) as path:
    (path/'note.txt').write_text('saved')
    os._exit(23)
""", str(self.path)]
        result = subprocess.run(command, cwd=SOURCE, capture_output=True)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertIn("D:P", access_text(self.path))
        self.assertEqual((self.path / "note.txt").read_text(), "saved")
        self.assertNotIn(";;;WD)", access_text(self.path / "note.txt"))

    def test_lookup_failure_does_not_create_target(self):
        api = Mock(wraps=security.security_api())
        def denied(*args):
            ctypes.set_last_error(win32.ERROR_ACCESS_DENIED)
            return False
        api.OpenThreadToken.side_effect = denied
        with patch.object(security, "security_api", return_value=api):
            with self.assertRaises(Problem) as error, private_directory(self.path):
                self.fail("unknown caller accepted")
        self.assertEqual(error.exception.reason, "state_protection_failed")
        api.OpenProcessToken.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_unknown_default_owner_stops_before_creating_state(self):
        api = Mock(wraps=security.security_api())
        original = security.security_api().GetTokenInformation
        def denied(token, kind, *args):
            if kind == win32.TokenOwner:
                ctypes.set_last_error(win32.ERROR_ACCESS_DENIED)
                return False
            return original(token, kind, *args)
        api.GetTokenInformation.side_effect = denied
        with patch.object(security, "security_api", return_value=api):
            with self.assertRaises(Problem) as error, private_directory(self.path):
                self.fail("unverified default owner created state")
        self.assertEqual(error.exception.reason, "state_protection_failed")
        self.assertFalse(self.path.exists())

    def test_default_owner_outside_the_policy_stops_before_creating_state(self):
        native = security.security_api()
        native.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        native.ConvertStringSidToSidW.restype = wintypes.BOOL
        sid = ctypes.c_void_p()
        self.assertTrue(native.ConvertStringSidToSidW("WD", ctypes.byref(sid)))
        kernel = security.file_api()
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        self.addCleanup(kernel.LocalFree, sid)
        api = Mock(wraps=native)
        def supplied_owner(token, kind, buffer, length, size):
            if kind != win32.TokenOwner:
                return native.GetTokenInformation(token, kind, buffer, length, size)
            ctypes.cast(size, ctypes.POINTER(wintypes.DWORD))[0] = ctypes.sizeof(ctypes.c_void_p)
            if buffer is None:
                ctypes.set_last_error(win32.ERROR_INSUFFICIENT_BUFFER)
                return False
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0] = sid.value
            return True
        api.GetTokenInformation.side_effect = supplied_owner
        with patch.object(security, "security_api", return_value=api):
            with self.assertRaises(Problem) as error, private_directory(self.path):
                self.fail("untrusted owner created state")
        self.assertEqual(error.exception.reason, "unsupported_state_identity")
        self.assertFalse(self.path.exists())

    def test_trusted_child_owner_does_not_relax_its_access_list(self):
        with private_directory(self.path):
            child = self.path / "note.txt"
            child.write_bytes(b"keep")
            policy = access_text(child).replace("D:AI(", "D:(").replace(";ID;", ";;")
            _, _, dacl = policy.partition("D:")
            for owner, extra, accepted in (("BA", "", True), ("SY", "", True),
                                            ("WD", "", False), ("BA", "(A;;FA;;;WD)", False)):
                with self.subTest(owner=owner, extra=bool(extra)):
                    # 실제 파일은 보존하고 관측한 보안 설명자의 차이만 주입한다.
                    with patch.object(security, "_access_text", side_effect=[policy, f"O:{owner}D:{dacl}{extra}"]):
                        if accepted:
                            security.check_private_child(child)
                        else:
                            with self.assertRaises(Problem) as error:
                                security.check_private_child(child)
                            self.assertEqual(error.exception.reason, "state_protection_changed")
            self.assertEqual(child.read_bytes(), b"keep")

    def test_descriptor_failure_does_not_create_target(self):
        api = Mock(wraps=security.security_api())
        def denied(*args):
            ctypes.set_last_error(win32.ERROR_ACCESS_DENIED)
            return False
        api.ConvertStringSecurityDescriptorToSecurityDescriptorW.side_effect = denied
        with patch.object(security, "security_api", return_value=api):
            with self.assertRaises(Problem), private_directory(self.path):
                self.fail("missing protection accepted")
        self.assertFalse(self.path.exists())

    def test_security_query_failure_leaves_candidate_without_contents(self):
        api = Mock(wraps=security.security_api())
        api.GetSecurityInfo.return_value = win32.ERROR_ACCESS_DENIED
        with patch.object(security, "security_api", return_value=api):
            with self.assertRaises(Problem) as error, private_directory(self.path):
                self.fail("unverified directory exposed")
        self.assertEqual(error.exception.reason, "state_protection_failed")
        self.assertEqual(list(self.path.iterdir()), [])

    def test_initial_record_prepares_private_directory_before_content(self):
        project = self.root / "project"
        data = self.root / "data"
        project.mkdir()
        data.mkdir()
        self.acl(data, "/grant", "*S-1-1-0:(OI)(CI)R")
        before = access_text(data)
        with patch("oneploom.state.setup.local_app_data", return_value=data):
            with reserve_setup_record(project, "initial") as record:
                self.assertIn("D:P", access_text(record))
                self.assertNotIn(";;;WD)", access_text(record))
                (record / "state.db").write_bytes(b"fixture")
        self.assertNotIn(";;;WD)", access_text(record / "state.db"))
        self.assertEqual(access_text(data), before)

    def test_target_is_not_left_with_parent_policy_before_validation(self):
        self.acl(self.root, "/grant", "*S-1-1-0:(OI)(CI)F")
        observed = []
        original = security._check_access
        def inspect(api, kernel, handle, expected):
            observed.append(access_text(self.path))
            self.assertNotIn(";;;WD)", observed[-1])
            return original(api, kernel, handle, expected)
        with patch.object(security, "_check_access", side_effect=inspect), private_directory(self.path):
            self.assertEqual(len(observed), 1)
            self.assertEqual(list(self.path.iterdir()), [])
        self.assertEqual(len(observed), 2)
