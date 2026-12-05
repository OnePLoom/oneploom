"""실제 Windows의 상태 루트와 명시된 파일 한 개를 읽기 전용으로 대조한다."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import FrozenInstanceError
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import constants as win32
from oneploom.platforms.windows import files
from oneploom.state import handoff
from tests.test_file_rename import set_junction


def change_creation_time(path):
    """시험 대상의 실제 생성 시각을 바꾼다. 속성 접근은 본문 공유 잠금과 별개다."""
    api = files.file_api()
    handle = api.CreateFileW(str(path), win32.FILE_WRITE_ATTRIBUTES,
                            win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE | win32.FILE_SHARE_DELETE,
                            None, win32.OPEN_EXISTING, win32.FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle == win32.INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = files.FileInformation()
        if not api.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        info.creation_time.dwHighDateTime -= 1
        api.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                   ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
        api.SetFileTime.restype = wintypes.BOOL
        if not api.SetFileTime(handle, ctypes.byref(info.creation_time), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        files.close_handle(api, handle)


@unittest.skipUnless(os.name == "nt", "실제 Windows 인계 파일 관측")
class HandoffFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-handoff-file-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "상태 # 10%"
        self.folder = self.state / "runs"
        self.folder.mkdir(parents=True)
        self.path = self.folder / "검사 & '문서'.log"
        self.body = b"\xef\xbb\xbf" + "검증\r\n".encode() + b"\x00\xfftail"
        self.path.write_bytes(self.body)
        self.relative = self.path.relative_to(self.state).as_posix()

    def read(self, path=None, root=None):
        return handoff.observe_handoff_file(root or self.state, path or self.relative)

    def child(self, source, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", source, *map(str, args)],
                              capture_output=True, text=True, timeout=10)

    def test_entire_bytes_empty_and_multiple_buffers_without_decoding(self):
        for body in (b"", self.body, self.body * (files.READ_BUFFER_SIZE // len(self.body) * 3) + b"last"):
            with self.subTest(size=len(body)):
                self.path.write_bytes(body)
                result = self.read()
                self.assertEqual(result.path, self.relative)
                self.assertEqual(result.file.sha256, hashlib.sha256(body).hexdigest())
                self.assertEqual(result.file.size, len(body))
                self.assertEqual(len(result.file.identity), 64)
                self.assertEqual(result.root_identity, files.directory_identity(self.state))
                self.assertEqual(self.path.read_bytes(), body)

    def test_separator_and_case_are_preserved_in_request(self):
        for value in (self.relative, self.relative.replace("/", "\\"), self.relative.replace("runs", "RUNS")):
            with self.subTest(value=value):
                self.assertEqual(self.read(value).path, value)

    def test_invalid_relative_paths_fail_before_file_access(self):
        values = (None, False, b"runs/file", "", " ", ".", "..", "../outside", "runs/../file",
                  "./runs/file", "runs/./file", "runs//file", "runs/", "/runs/file", "C:relative",
                  "C:/absolute", "\\\\server\\share\\file", "\\\\?\\C:\\file", "runs/file:ads",
                  "NUL", "runs/COM1.txt", "runs/a.", "runs/a ", "runs/a?", "runs/a\x00b")
        for value in values:
            with self.subTest(value=repr(value)), patch.object(handoff, "protected_directory") as protect:
                with self.assertRaises(Problem) as caught:
                    handoff.observe_handoff_file(self.state, value)
                self.assertEqual(caught.exception.reason, "invalid_handoff_file")
                protect.assert_not_called()

    def test_live_database_and_sidecars_are_not_general_files(self):
        for name in ("state.db", "STATE.DB", "state.db-journal", "State.Db-Wal", "state.db-shm"):
            with self.subTest(name=name), patch.object(handoff, "protected_directory") as protect:
                with self.assertRaises(Problem) as caught:
                    self.read(name)
                self.assertEqual(caught.exception.reason, "invalid_handoff_file")
                protect.assert_not_called()

    def test_named_backup_file_can_be_observed_without_claiming_sqlite_validation(self):
        backup = self.state / "backups/a/state.db"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"closed candidate bytes; not proof of a valid database")
        result = self.read("backups/a/state.db")
        self.assertEqual(result.file.sha256, hashlib.sha256(backup.read_bytes()).hexdigest())

    def test_missing_file_and_parent_are_errors_not_authorized_absence(self):
        for value in ("runs/missing.txt", "missing/file.txt"):
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                self.read(value)
            self.assertEqual(caught.exception.reason, "file_not_found")
        self.assertFalse((self.state / "missing").exists())
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_invalid_missing_or_file_root_and_directory_target_are_rejected(self):
        for root, path in ((str(self.state), self.relative), (Path("relative"), self.relative),
                           (self.root / "absent", self.relative), (self.path, "child"), (self.state, "runs")):
            with self.subTest(root=root, path=path), self.assertRaises(Problem):
                handoff.observe_handoff_file(root, path)
        self.assertFalse((self.root / "absent").exists())

    def test_hard_link_is_rejected_without_affecting_either_name(self):
        alias = self.root / "alias"
        os.link(self.path, alias)
        with self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "unsupported_file")
        self.assertEqual(self.path.read_bytes(), self.body)
        self.assertEqual(alias.read_bytes(), self.body)

    def test_junction_root_and_parent_are_rejected(self):
        link = self.root / "junction"
        link.mkdir()
        set_junction(link, self.state)
        try:
            with self.assertRaises(Problem):
                self.read(root=link)
        finally:
            set_junction(link)
        nested = self.state / "linked"
        nested.mkdir()
        set_junction(nested, self.folder)
        try:
            with self.assertRaises(Problem):
                self.read("linked/" + self.path.name)
        finally:
            set_junction(nested)
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_late_junction_attempt_never_returns_success(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / self.path.name).write_bytes(b"other")
        original = files._hash_content
        changed = False
        def change_parent(stream):
            nonlocal changed
            value = original(stream)
            set_junction(self.folder, outside)
            changed = True
            return value
        try:
            with patch.object(files, "_hash_content", side_effect=change_parent), self.assertRaises(Problem) as caught:
                self.read()
            if changed:
                self.assertEqual(caught.exception.reason, "unsupported_file")
            else:
                # 파일이 들어 있는 부모에는 OS가 재분석 지점 설정부터 거부할 수 있다.
                # 그 실제 오류를 제품의 정상 관측이나 뒤의 정리 오류로 가리지 않는다.
                self.assertEqual(caught.exception.reason, "file_read_failed")
                self.assertIsInstance(caught.exception.__cause__, OSError)
        finally:
            if changed:
                set_junction(self.folder)
        self.assertEqual(self.path.read_bytes(), self.body)
        self.assertEqual((outside / self.path.name).read_bytes(), b"other")

    def test_late_hard_link_is_rejected_after_read(self):
        alias = self.root / "late-link"
        original = files._hash_content
        def link_after(stream):
            value = original(stream)
            os.link(self.path, alias)
            return value
        with patch.object(files, "_hash_content", side_effect=link_after), self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "unsupported_file")

    def test_creation_time_change_of_file_is_rejected(self):
        original = files._hash_content
        def change(stream):
            value = original(stream)
            change_creation_time(self.path)
            return value
        with patch.object(files, "_hash_content", side_effect=change), self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "file_changed")

    def test_creation_time_change_of_state_root_is_rejected(self):
        original = files._hash_content
        def change(stream):
            value = original(stream)
            change_creation_time(self.state)
            return value
        with patch.object(files, "_hash_content", side_effect=change), self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "state_identity_changed")

    def test_write_time_change_is_rejected_even_when_bytes_are_same(self):
        original = files._hash_content
        def change(stream):
            value = original(stream)
            before = self.path.stat()
            os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
            return value
        with patch.object(files, "_hash_content", side_effect=change), self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "file_changed")
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_wrong_observed_byte_count_is_not_a_success(self):
        with patch.object(files, "_hash_content", return_value=(hashlib.sha256(b"part").hexdigest(), 4)):
            with self.assertRaises(Problem) as caught:
                self.read()
        self.assertEqual(caught.exception.reason, "file_changed")

    def test_file_read_failure_and_interrupt_preserve_original_and_release_handles(self):
        for error in (OSError("PRIVATE_VALUE"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with patch.object(files, "_hash_content", side_effect=error):
                    with self.assertRaises(Problem if isinstance(error, OSError) else KeyboardInterrupt) as caught:
                        self.read()
                self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
                self.assertEqual(self.path.read_bytes(), self.body)
                moved = self.state.with_name("moved")
                self.state.rename(moved)
                moved.rename(self.state)
                self.assertEqual(self.read().file.size, len(self.body))

    def test_close_error_is_not_returned_as_success(self):
        original = files.checked_stream
        @contextmanager
        def failing_close(*args, **kwargs):
            with original(*args, **kwargs) as stream:
                yield stream
            raise Problem("file_close_failed", "fixture")
        with patch.object(files, "checked_stream", failing_close), self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "file_close_failed")
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_existing_writer_is_busy_without_retry_or_new_files(self):
        with self.path.open("r+b"), self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, "file_busy")
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_other_process_cannot_write_while_observing(self):
        source = "import pathlib,sys\np=pathlib.Path(sys.argv[1])\ntry: p.write_bytes(b'changed')\nexcept PermissionError: sys.exit(12)"
        original = files._hash_content
        def attempt_write(stream):
            result = self.child(source, self.path)
            self.assertEqual(result.returncode, 12, result.stderr)
            return original(stream)
        with patch.object(files, "_hash_content", side_effect=attempt_write):
            self.assertEqual(self.read().file.sha256, hashlib.sha256(self.body).hexdigest())
        self.assertEqual(self.child(source, self.path).returncode, 0)

    def test_process_exit_during_read_preserves_file_and_allows_new_observation(self):
        source = (
            "import os,sys\nfrom pathlib import Path\n"
            "from oneploom.platforms.windows import files\n"
            "from oneploom.state.handoff import observe_handoff_file\n"
            "files._hash_content=lambda stream: os._exit(23)\n"
            "observe_handoff_file(Path(sys.argv[1]),sys.argv[2])\n"
        )
        result = self.child(source, self.state, self.relative)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(self.path.read_bytes(), self.body)
        self.assertEqual(self.read().file.size, len(self.body))

    def test_same_bytes_in_different_root_keep_distinct_physical_identity(self):
        other = self.root / "other"
        (other / "runs").mkdir(parents=True)
        (other / self.relative).write_bytes(self.body)
        a, b = self.read(), self.read(root=other)
        self.assertEqual(a.file.sha256, b.file.sha256)
        self.assertNotEqual(a.file.identity, b.file.identity)
        self.assertNotEqual(a.root_identity, b.root_identity)

    def test_later_file_edit_does_not_mutate_old_observation(self):
        first = self.read()
        self.path.write_bytes(b"later")
        second = self.read()
        self.assertNotEqual(first.file.sha256, second.file.sha256)
        self.assertEqual(first.file.size, len(self.body))
        with self.assertRaises(FrozenInstanceError):
            first.file.size = 0

    def test_neighbor_live_database_is_not_opened_or_changed(self):
        live = self.state / "state.db"
        live.write_bytes(b"not a database")
        self.assertEqual(self.read().file.size, len(self.body))
        self.assertEqual(live.read_bytes(), b"not a database")
        self.assertEqual({p.name for p in self.state.iterdir()}, {"runs", "state.db"})
