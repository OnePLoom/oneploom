"""실제 Windows 커널 객체의 경합, 수명과 폴더 식별을 확인한다."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from oneploom.errors import Problem
from oneploom.platforms.windows import constants as win32
from oneploom.platforms.windows import ownership
from oneploom.platforms.windows.files import check_handle, close_handle, open_existing
from oneploom.platforms.windows.ownership import directory_ownership
from tests.platforms.windows.ownership_support import held_directory, probe_directory
from tests.test_file_rename import set_junction


@unittest.skipUnless(os.name == "nt", "실제 Windows 실행 소유")
class OwnershipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-ownership-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "Project # 10% 한글"
        self.root.mkdir()
        self.api = ownership._ownership_api()

    def name(self, path=None):
        path = self.root if path is None else path
        handle = open_existing(self.api, path, directory=True)
        try:
            check_handle(self.api, handle, path, directory=True)
            return ownership._mutex_name(self.api, handle)
        finally:
            close_handle(self.api, handle)

    def spare_mutex(self):
        handle = self.api.CreateMutexExW(None, self.name(), 0,
                                        win32.SYNCHRONIZE | win32.MUTEX_MODIFY_STATE)
        self.assertTrue(handle)
        self.addCleanup(self.api.CloseHandle, handle)
        return handle

    def test_owner_creates_no_files_and_releases_for_next_process(self):
        with directory_ownership(self.root) as abandoned:
            self.assertFalse(abandoned)
            self.assertEqual(list(self.root.iterdir()), [])
            self.assertEqual(probe_directory(self.root), "state_busy")
        self.assertEqual(probe_directory(self.root), "acquired:False")

    def test_one_analysis_per_source_does_not_block_another_scope_or_directory(self):
        probe = """
import sys
from oneploom.errors import Problem
from oneploom.platforms.windows.ownership import analysis_ownership
try:
    with analysis_ownership(sys.argv[1]):
        print('acquired')
except Problem as error:
    print(error.reason)
"""
        def attempt(key):
            return subprocess.check_output([sys.executable, "-B", "-c", probe, key],
                                           cwd=Path(__file__).resolve().parents[3], text=True, timeout=20).strip()

        key = self.base.name
        with ownership.analysis_ownership(key):
            self.assertEqual(attempt(key), "analysis_busy")
            self.assertEqual(attempt(key + "-other"), "acquired")
            self.assertEqual(probe_directory(self.root), "acquired:False")
        self.assertEqual(attempt(key), "acquired")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_case_alias_uses_same_actual_directory_identity(self):
        alias = Path(str(self.root).swapcase())
        self.assertEqual(self.name(), self.name(alias))
        with held_directory(self.root):
            with self.assertRaises(Problem) as caught:
                with directory_ownership(alias):
                    self.fail("동일 폴더의 두 소유")
            self.assertEqual(caught.exception.reason, "state_busy")

    def test_other_directory_is_not_blocked_by_same_machine_owner(self):
        other = self.base / "다른 작업 사본"
        other.mkdir()
        with held_directory(self.root):
            with directory_ownership(other) as abandoned:
                self.assertFalse(abandoned)
            self.assertNotEqual(self.name(), self.name(other))

    def test_rename_keeps_identity_and_replacement_gets_its_own_identity(self):
        name = self.name()
        moved = self.root.with_name("Moved")
        self.root.rename(moved)
        self.root.mkdir()
        self.assertEqual(self.name(moved), name)
        self.assertNotEqual(self.name(), name)
        self.assertNotIn(str(self.root), name)

    def test_ownership_prevents_root_and_ancestor_rename_but_not_child_creation(self):
        with directory_ownership(self.root):
            with self.assertRaises(OSError):
                self.root.rename(self.root.with_name("moved"))
            with self.assertRaises(OSError):
                self.base.rename(self.base.with_name(self.base.name + "-moved"))
            note = self.root / "existing.txt"
            note.write_text("preserved", encoding="utf8")
        moved = self.root.with_name("after")
        self.root.rename(moved)
        self.assertEqual((moved / note.name).read_text(encoding="utf8"), "preserved")

    def test_exception_and_user_interruption_release_ownership(self):
        for error in (ValueError("test failure"), KeyboardInterrupt()):
            with self.subTest(error=type(error)), self.assertRaises(type(error)):
                with directory_ownership(self.root):
                    raise error
            self.assertEqual(probe_directory(self.root), "acquired:False")

    def test_nested_same_thread_releases_each_acquisition(self):
        with directory_ownership(self.root):
            with directory_ownership(self.root):
                self.assertEqual(probe_directory(self.root), "state_busy")
            self.assertEqual(probe_directory(self.root), "state_busy")
        self.assertEqual(probe_directory(self.root), "acquired:False")

    def test_other_thread_in_same_process_cannot_enter(self):
        results = []

        def enter():
            try:
                with directory_ownership(self.root):
                    results.append("entered")
            except Problem as error:
                results.append(error.reason)

        with directory_ownership(self.root):
            child = threading.Thread(target=enter)
            child.start()
            child.join(timeout=20)
            self.assertFalse(child.is_alive())
        self.assertEqual(results, ["state_busy"])

    def test_killed_owner_reports_abandonment_when_another_handle_survives(self):
        self.spare_mutex()
        with held_directory(self.root) as child:
            child.kill()
            child.wait(timeout=20)
        with directory_ownership(self.root) as abandoned:
            self.assertTrue(abandoned)
        with directory_ownership(self.root) as abandoned:
            self.assertFalse(abandoned)

    def test_killed_owner_without_surviving_handle_leaves_no_abandoned_signal(self):
        with held_directory(self.root) as child:
            child.kill()
            child.wait(timeout=20)
        # False는 깨끗한 종료의 증거가 아니다. 실행자는 기존 DB 기록을 별도로 대조한다.
        with directory_ownership(self.root) as abandoned:
            self.assertFalse(abandoned)

    def test_mutex_handle_is_not_inherited(self):
        api = Mock(wraps=self.api)
        self.api.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.api.GetHandleInformation.restype = wintypes.BOOL
        with patch.object(ownership, "_ownership_api", return_value=api):
            with directory_ownership(self.root):
                handle = api.WaitForSingleObject.call_args.args[0]
                flags = wintypes.DWORD()
                self.assertTrue(self.api.GetHandleInformation(handle, ctypes.byref(flags)))
                self.assertEqual(flags.value, 0)
                self.assertIsNone(api.CreateMutexExW.call_args.args[0])

    def test_existing_event_with_same_name_is_preserved_and_rejected(self):
        self.api.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        self.api.CreateEventW.restype = wintypes.HANDLE
        event = self.api.CreateEventW(None, True, True, self.name())
        self.assertTrue(event)
        try:
            with self.assertRaises(Problem) as caught:
                with directory_ownership(self.root):
                    self.fail("다른 객체로 우회")
            self.assertEqual(caught.exception.reason, "state_owner_conflict")
            self.assertEqual(self.api.WaitForSingleObject(event, 0), win32.WAIT_OBJECT_0)
        finally:
            self.api.CloseHandle(event)

    def test_junction_is_rejected_without_touching_target(self):
        alias = self.base / "junction"
        alias.mkdir()
        set_junction(alias, self.root)
        with self.assertRaises(Problem):
            with directory_ownership(alias):
                self.fail("재분석 경로 허용")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_relative_file_and_invalid_type_are_rejected(self):
        plain = self.base / "file"
        plain.write_bytes(b"original")
        for path in (self.base / "missing", Path("relative"), plain, str(self.root)):
            with self.subTest(path=path), self.assertRaises(Problem):
                with directory_ownership(path):
                    self.fail("잘못된 대상 허용")
        self.assertEqual(plain.read_bytes(), b"original")

    def test_failed_identity_does_not_fallback_to_path_based_name(self):
        api = Mock(wraps=self.api)
        api.GetFileInformationByHandleEx.return_value = False
        with patch.object(ownership, "_ownership_api", return_value=api), self.assertRaises(Problem) as caught:
            with directory_ownership(self.root):
                self.fail("식별 실패 허용")
        self.assertEqual(caught.exception.reason, "state_identity_failed")
        api.CreateMutexExW.assert_not_called()
        self.root.rename(self.root.with_name("released"))

    def test_create_access_denied_is_not_retried_under_another_name(self):
        api = Mock(wraps=self.api)

        def deny(*args):
            ctypes.set_last_error(win32.ERROR_ACCESS_DENIED)
            return None

        api.CreateMutexExW.side_effect = deny
        with patch.object(ownership, "_ownership_api", return_value=api), self.assertRaises(Problem) as caught:
            with directory_ownership(self.root):
                self.fail("접근 거부 우회")
        self.assertEqual(caught.exception.reason, "state_owner_access_denied")
        self.assertEqual(api.CreateMutexExW.call_count, 1)
        api.WaitForSingleObject.assert_not_called()

    def test_actual_object_access_denial_preserves_existing_object(self):
        class SecurityAttributes(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p),
                        ("inherit", wintypes.BOOL)]

        security = ctypes.WinDLL("advapi32", use_last_error=True)
        security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        security.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        self.api.LocalFree.argtypes = [ctypes.c_void_p]
        self.api.LocalFree.restype = ctypes.c_void_p
        descriptor = ctypes.c_void_p()
        # SDDL revision 1의 빈 DACL: 새 열기의 접근을 허가하지 않는다.
        # 합성 커널 객체에만 적용하며 폴더/파일/사용자 설정의 ACL은 바꾸지 않는다.
        self.assertTrue(security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:", 1, ctypes.byref(descriptor), None))
        try:
            attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
            handle = self.api.CreateMutexExW(ctypes.byref(attributes), self.name(), 0,
                                            win32.SYNCHRONIZE | win32.MUTEX_MODIFY_STATE)
            self.assertTrue(handle)
            try:
                with self.assertRaises(Problem) as caught:
                    with directory_ownership(self.root):
                        self.fail("실제 접근 거부 우회")
                self.assertEqual(caught.exception.reason, "state_owner_access_denied")
                self.assertEqual(self.api.WaitForSingleObject(handle, 0), win32.WAIT_OBJECT_0)
                self.assertTrue(self.api.ReleaseMutex(handle))
            finally:
                self.api.CloseHandle(handle)
        finally:
            self.api.LocalFree(descriptor)

    def test_wait_failure_closes_without_releasing_unowned_mutex(self):
        api = Mock(wraps=self.api)
        api.WaitForSingleObject.return_value = win32.WAIT_FAILED
        with patch.object(ownership, "_ownership_api", return_value=api), self.assertRaises(Problem) as caught:
            with directory_ownership(self.root):
                self.fail("획득 실패 허용")
        self.assertEqual(caught.exception.reason, "state_owner_failed")
        api.ReleaseMutex.assert_not_called()
        self.assertEqual(probe_directory(self.root), "acquired:False")

    def test_busy_path_does_not_release_the_other_owner(self):
        api = Mock(wraps=self.api)
        with held_directory(self.root):
            with patch.object(ownership, "_ownership_api", return_value=api), self.assertRaises(Problem):
                with directory_ownership(self.root):
                    self.fail("경합 허용")
            api.ReleaseMutex.assert_not_called()
            self.assertEqual(probe_directory(self.root), "state_busy")

    def test_release_failure_is_not_reported_as_success_and_handle_is_closed(self):
        api = Mock(wraps=self.api)

        def release_then_report_failure(handle):
            self.assertTrue(self.api.ReleaseMutex(handle))
            return False

        api.ReleaseMutex.side_effect = release_then_report_failure
        with patch.object(ownership, "_ownership_api", return_value=api), self.assertRaises(Problem) as caught:
            with directory_ownership(self.root):
                pass
        self.assertEqual(caught.exception.reason, "state_owner_release_failed")
        self.assertEqual(probe_directory(self.root), "acquired:False")

    def test_close_failure_is_not_reported_as_success(self):
        api = Mock(wraps=self.api)
        mutexes = []

        def create(*args):
            handle = self.api.CreateMutexExW(*args)
            mutexes.append(handle)
            return handle

        def close_then_report_failure(handle):
            result = self.api.CloseHandle(handle)
            return False if handle in mutexes else result

        api.CreateMutexExW.side_effect = create
        api.CloseHandle.side_effect = close_then_report_failure
        with patch.object(ownership, "_ownership_api", return_value=api), self.assertRaises(Problem) as caught:
            with directory_ownership(self.root):
                pass
        self.assertEqual(caught.exception.reason, "state_owner_close_failed")
        self.assertEqual(probe_directory(self.root), "acquired:False")
