"""Windows 합성 파일의 접근/교체 보호. 제품의 변경 기록과 복구 시험은 아니다."""

import ctypes
import errno
import mmap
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
from oneploom.platforms.windows.files import file_api, protected_file
from oneploom.errors import Problem


@unittest.skipUnless(os.name == "nt", "실제 Windows 파일 보호 검사")
class FileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-files-")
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

    def test_linked_write_does_not_overwrite_an_unrecognized_body(self):
        alias = self.folder / "other.json"
        with protected_file(self.path, write=True) as stream:
            def changed_after_write(fd):
                os.link(self.path, alias)
                stream.seek(0)
                stream.write(b"other")
                stream.flush()

            with patch.object(os, "fsync", changed_after_write), self.assertRaises(Problem) as caught:
                files.write_verified(stream, self.path, b"saved")
        self.assertEqual(caught.exception.reason, "file_link_unverified")
        self.assertEqual(self.path.read_bytes(), b"other")
        self.assertEqual(alias.read_bytes(), b"other")

    def test_linked_restore_sync_failure_is_not_a_confirmed_restore(self):
        alias = self.folder / "other.json"
        sync = os.fsync

        def fail_on_restore(fd):
            if alias.exists():
                raise OSError("sync")
            sync(fd)
            os.link(self.path, alias)

        with protected_file(self.path, write=True) as stream:
            with patch.object(os, "fsync", fail_on_restore), self.assertRaises(Problem) as caught:
                files.write_verified(stream, self.path, b"new")
        self.assertEqual(caught.exception.reason, "file_link_unverified")
        self.assertTrue(alias.samefile(self.path))

    def test_removal_keeps_file_when_final_stream_check_fails(self):
        from oneploom.platforms.windows import metadata

        expected = files.observe_file(self.path)
        unavailable = Problem("state_metadata_unavailable", "stream query failed")
        with patch.object(metadata, "check_data_streams", side_effect=[None, unavailable]):
            with files.prepared_file_removal(self.path, expected=expected) as remove:
                with self.assertRaises(Problem) as caught:
                    remove()
        self.assertIs(caught.exception, unavailable)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_operating_root_reads_writes_without_opening_ancestors(self):
        original_open = files.open_existing
        def limited(api, path, **kwargs):
            if not path.is_relative_to(self.folder):
                raise Problem("file_access_denied", "synthetic denied ancestor")
            return original_open(api, path, **kwargs)
        with patch.object(files, "open_existing", side_effect=limited):
            with files.protected_root(self.folder):
                with protected_file(self.path, write=True) as stream:
                    self.assertEqual(stream.read(), self.original)
                    stream.seek(0)
                    stream.write(b"changed")
                    stream.truncate(7)
                with files.candidate_file(self.folder / "marker.json") as stream:
                    stream.write(b"marker")
                with protected_file(self.path) as stream:
                    self.assertEqual(stream.read(), b"changed")
            with self.assertRaises(Problem):
                with protected_file(self.path):
                    self.fail("operating boundary leaked to ordinary file protection")
        self.assertEqual((self.folder / "marker.json").read_bytes(), b"marker")

    def test_operating_root_blocks_root_and_ancestor_move_then_releases(self):
        with self.assertRaisesRegex(RuntimeError, "interrupt"):
            with files.protected_root(self.folder):
                for path in (self.folder, self.root):
                    child = self.run_child("from pathlib import Path;import sys;p=Path(sys.argv[1]);p.rename(p.with_name(p.name+'-moved'))", path)
                    self.assertNotEqual(child.returncode, 0, child.stdout)
                    self.assertTrue(path.is_dir())
                raise RuntimeError("interrupt")
        moved = self.folder.with_name("released")
        self.folder.rename(moved)
        moved.rename(self.folder)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_operating_root_rejects_junction_and_hard_link(self):
        link = self.folder / "junction"
        destination = self.root / "outside"
        destination.mkdir()
        sentinel = destination / "sentinel.txt"
        sentinel.write_bytes(b"keep")
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(destination)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        try:
            with self.assertRaises(Problem):
                with files.protected_root(link):
                    self.fail("junction accepted as root")
            with files.protected_root(self.folder):
                with self.assertRaises(Problem):
                    with protected_file(link / sentinel.name, write=True):
                        self.fail("junction followed")
                alias = self.folder / "alias.json"
                os.link(self.path, alias)
                with self.assertRaises(Problem):
                    with protected_file(alias, write=True):
                        self.fail("hard link accepted")
            self.assertEqual(sentinel.read_bytes(), b"keep")
            self.assertEqual(self.path.read_bytes(), self.original)
        finally:
            link.rmdir()

    def test_operating_root_cannot_be_created_or_used_as_candidate_parent(self):
        before = set(self.folder.iterdir())
        with files.protected_root(self.folder):
            with files.protected_directory(self.folder, create=True):
                pass
            with self.assertRaises(Problem):
                with files.protected_directory(self.folder, create=True, exclusive=True):
                    self.fail("existing root accepted as new")
            with self.assertRaises(Problem):
                with files.candidate_file(self.folder):
                    self.fail("root accepted as file")
        self.assertEqual(set(self.folder.iterdir()), before)

    def test_nested_operating_roots_preserve_outer_context_after_failure(self):
        outer = self.root / "outer.txt"
        outer.write_bytes(b"outer")
        original_open = files.open_existing
        def bounded(api, path, **kwargs):
            if not path.is_relative_to(self.root):
                raise Problem("file_access_denied", "synthetic denied ancestor")
            return original_open(api, path, **kwargs)
        with patch.object(files, "open_existing", side_effect=bounded), files.protected_root(self.root):
            with self.assertRaisesRegex(RuntimeError, "interrupt"):
                with files.protected_root(self.folder):
                    with protected_file(self.path) as stream:
                        self.assertEqual(stream.read(), self.original)
                    raise RuntimeError("interrupt")
            with protected_file(outer) as stream:
                self.assertEqual(stream.read(), b"outer")

    def test_bytes_identity_noninheritance_and_close(self):
        expected = self.path.stat()
        with protected_file(self.path) as stream:
            self.assertEqual(stream.read(), self.original)
            current = os.fstat(stream.fileno())
            self.assertEqual((current.st_dev, current.st_ino), (expected.st_dev, expected.st_ino))
            self.assertFalse(os.get_inheritable(stream.fileno()))
            stream.seek(0)
            self.assertEqual(stream.read(), self.original)
        self.assertTrue(stream.closed)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_default_stream_cannot_write(self):
        with protected_file(self.path) as stream:
            with self.assertRaises((OSError, ValueError)):
                stream.write(b"bad")

    def test_shared_read_allows_readers_but_blocks_write_and_replace(self):
        with protected_file(self.path, read_shared=True) as stream:
            self.assertEqual(stream.read(), self.original)
            reader = self.run_child("from pathlib import Path;import sys;assert Path(sys.argv[1]).read_bytes()", self.path)
            self.assertEqual(reader.returncode, 0, reader.stderr)
            for source in (
                "from pathlib import Path;import sys;Path(sys.argv[1]).write_bytes(b'changed')",
                "from pathlib import Path;import sys;p=Path(sys.argv[1]);p.rename(p.with_name('moved.json'))",
            ):
                result = self.run_child(source, self.path)
                self.assertNotEqual(result.returncode, 0)
            with self.assertRaises((OSError, ValueError)):
                stream.write(b"changed")
        self.assertEqual(self.path.read_bytes(), self.original)
        # 보호가 끝난 뒤 원래 정상 쓰기 가능 여부도 확인한다.
        self.path.write_bytes(self.original)

    def test_shared_read_flag_must_be_boolean(self):
        for value in (1, None, "yes"):
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                with protected_file(self.path, read_shared=value):
                    self.fail("invalid sharing accepted")
            self.assertEqual(caught.exception.reason, "invalid_file_request")

    def test_existing_writable_mapping_also_blocks_shared_read_guard(self):
        with self.path.open("r+b") as source:
            mapped = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_WRITE)
        try:
            with self.assertRaises(Problem) as caught:
                with protected_file(self.path, read_shared=True):
                    self.fail("writable mapping was ignored")
            self.assertEqual(caught.exception.reason, "file_busy")
        finally:
            mapped.close()
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_descriptor_does_not_grant_write_access_either(self):
        with protected_file(self.path) as stream:
            with self.assertRaises(OSError):
                os.write(stream.fileno(), b"bad")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_missing_file_or_parent_is_never_created(self):
        for path in (self.folder / "missing.json", self.root / "missing/config.json"):
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                with protected_file(path):
                    self.fail("missing target accepted")
            self.assertEqual(caught.exception.reason, "file_not_found")
            self.assertFalse(path.exists())
        self.assertFalse((self.root / "missing").exists())

    def test_relative_parent_traversal_network_device_and_stream_are_rejected(self):
        paths = [Path("config.json"), self.folder / ".." / "config.json", Path("C:config.json"),
                 Path("\\\\server\\share\\config.json"), Path("\\\\?\\C:\\config.json"),
                 Path(str(self.path) + ":other"), Path(self.path.anchor)]
        for path in paths:
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                with protected_file(path):
                    self.fail("unsupported path accepted")
            self.assertEqual(caught.exception.reason, "unsupported_file_location")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_directory_and_hard_links_are_not_normal_files(self):
        with self.assertRaises(Problem) as caught:
            with protected_file(self.folder):
                self.fail("directory accepted as file")
        self.assertEqual(caught.exception.reason, "unsupported_file")
        alias = self.folder / "alias.json"
        os.link(self.path, alias)
        for path in (self.path, alias):
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                with protected_file(path):
                    self.fail("hard link accepted")
            self.assertEqual(caught.exception.reason, "unsupported_file")
        self.assertEqual(alias.read_bytes(), self.original)

    def test_junction_parent_is_rejected_and_released(self):
        link = self.root / "junction"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(self.folder)],
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.assertRaises(Problem) as caught:
            with protected_file(link / self.path.name):
                self.fail("junction followed")
        self.assertEqual(caught.exception.reason, "unsupported_file")
        link.rmdir()
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_existing_reader_prevents_exclusive_access_then_retry_works(self):
        with self.path.open("rb"):
            with self.assertRaises(Problem) as caught:
                with protected_file(self.path):
                    self.fail("existing reader ignored")
            self.assertEqual(caught.exception.reason, "file_busy")
        with protected_file(self.path) as stream:
            self.assertEqual(stream.read(), self.original)

    def test_held_file_blocks_read_write_delete_and_replace(self):
        replacement = self.folder / "candidate.json"
        replacement.write_bytes(b"different")
        with protected_file(self.path) as stream:
            for mode in ("rb", "wb", "ab"):
                with self.subTest(mode=mode), self.assertRaises(OSError):
                    with self.path.open(mode):
                        self.fail("conflicting open accepted")
            with self.assertRaises(OSError):
                self.path.unlink()
            with self.assertRaises(OSError):
                os.replace(replacement, self.path)
            self.assertEqual(stream.read(), self.original)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(replacement.read_bytes(), b"different")

    def test_parent_rename_is_blocked_but_unrelated_file_can_change(self):
        sibling = self.folder / "unrelated.txt"
        with protected_file(self.path):
            with self.assertRaises(OSError):
                self.folder.rename(self.root / "moved")
            with self.assertRaises(OSError):
                self.root.rename(self.root.with_name(self.root.name + "-moved"))
            sibling.write_bytes(b"allowed")
            self.assertEqual(sibling.read_bytes(), b"allowed")
        moved = self.root / "moved"
        self.folder.rename(moved)
        self.assertEqual((moved / self.path.name).read_bytes(), self.original)
        moved.rename(self.folder)

    def test_readonly_file_can_be_read_without_changing_attributes(self):
        self.path.chmod(stat.S_IREAD)
        try:
            with protected_file(self.path) as stream:
                self.assertEqual(stream.read(), self.original)
            self.assertTrue(self.path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
        finally:
            self.path.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_new_hard_link_is_possible_but_alias_cannot_write_while_held(self):
        alias = self.folder / "added.json"
        source = "import os,sys; os.link(sys.argv[1],sys.argv[2])"
        with protected_file(self.path) as stream:
            result = self.run_child(source, self.path, alias)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.fstat(stream.fileno()).st_nlink, 2)
            with self.assertRaises(OSError):
                alias.write_bytes(b"bad")
            self.assertEqual(stream.read(), self.original)
        self.assertEqual(alias.read_bytes(), self.original)
        # 보호가 끝나면 두 이름은 같은 내용을 가리킨다. 이를 파일 쓰기 보호로 확대하지 않는다.
        alias.write_bytes(b"after close")
        self.assertEqual(self.path.read_bytes(), b"after close")

    def test_existing_writable_mapping_prevents_exclusive_access(self):
        with self.path.open("r+b") as source:
            mapped = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_WRITE)
        try:
            with self.assertRaises(Problem) as caught:
                with protected_file(self.path):
                    self.fail("existing writable mapping ignored")
            self.assertEqual(caught.exception.reason, "file_busy")
        finally:
            mapped.close()
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_exceptions_and_keyboard_interrupt_release_all_handles(self):
        for error in (RuntimeError("test"), KeyboardInterrupt(), SystemExit(9)):
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)):
                with protected_file(self.path):
                    raise error
            self.assertEqual(self.path.read_bytes(), self.original)
            moved = self.root / "moved"
            self.folder.rename(moved)
            moved.rename(self.folder)

    def test_other_process_is_blocked_until_context_exits(self):
        source = """
import sys
from pathlib import Path
try:
    Path(sys.argv[1]).write_bytes(b'changed')
except OSError as error:
    print(type(error).__name__, error.errno)
    raise SystemExit(12)
"""
        with protected_file(self.path):
            blocked = self.run_child(source, self.path)
        self.assertEqual(blocked.returncode, 12, blocked.stderr)
        self.assertEqual(blocked.stdout.strip(), f"PermissionError {errno.EACCES}")
        self.assertEqual(self.path.read_bytes(), self.original)
        result = self.run_child(source, self.path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.path.read_bytes(), b"changed")

    def test_process_exit_releases_handle_without_modifying_file(self):
        source = """
import os, sys
from pathlib import Path
from oneploom.platforms.windows.files import protected_file
with protected_file(Path(sys.argv[1])) as stream:
    assert stream.read()
    os._exit(17)
"""
        result = self.run_child(source, self.path)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.folder.rename(self.root / "moved")

    def test_actual_path_mismatch_rejects_and_releases(self):
        original = files.open_existing

        def changed(api, path, **options):
            if not options["directory"]:
                path = self.other
            return original(api, path, **options)

        self.other = self.folder / "other.json"
        self.other.write_bytes(b"other")
        with patch("oneploom.platforms.windows.files.open_existing", side_effect=changed), self.assertRaises(Problem) as caught:
            with protected_file(self.path):
                self.fail("wrong actual file accepted")
        self.assertEqual(caught.exception.reason, "file_path_changed")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.other.read_bytes(), b"other")

    def test_information_failure_or_incomplete_path_does_not_continue(self):
        for method, value in (("GetFileInformationByHandle", 0), ("GetFinalPathNameByHandleW", 0)):
            api = Mock(wraps=file_api())
            getattr(api, method).return_value = value
            with self.subTest(method=method), patch("oneploom.platforms.windows.files.file_api", return_value=api):
                with self.assertRaises(Problem) as caught:
                    with protected_file(self.path):
                        self.fail("failed information ignored")
                self.assertEqual(caught.exception.reason, "file_information_failed")
            self.assertEqual(self.path.read_bytes(), self.original)
        api = Mock(wraps=file_api())
        api.GetFinalPathNameByHandleW.side_effect = [4, 4]
        with patch("oneploom.platforms.windows.files.file_api", return_value=api), self.assertRaises(Problem) as caught:
            with protected_file(self.path):
                self.fail("incomplete path accepted")
        self.assertEqual(caught.exception.reason, "file_information_failed")

    def test_failed_descriptor_or_stream_conversion_releases_owner_once(self):
        for target in ("msvcrt.open_osfhandle", "oneploom.platforms.windows.files.os.fdopen"):
            with self.subTest(target=target), patch(target, side_effect=OSError("injected")):
                with self.assertRaises(OSError):
                    with protected_file(self.path):
                        self.fail("failed conversion ignored")
            self.assertEqual(self.path.read_bytes(), self.original)
            moved = self.root / "moved"
            self.folder.rename(moved)
            moved.rename(self.folder)

    def test_open_errors_release_previously_held_parents(self):
        for code, reason in ((win32.ERROR_FILE_NOT_FOUND, "file_not_found"),
                             (win32.ERROR_ACCESS_DENIED, "file_access_denied"),
                             (win32.ERROR_SHARING_VIOLATION, "file_busy"),
                             (win32.ERROR_INVALID_NAME, "file_open_failed")):
            api = Mock(wraps=file_api())
            create = api.CreateFileW._mock_wraps

            def fail_target(path, *args):
                if Path(path) == self.path:
                    ctypes.set_last_error(code)
                    return win32.INVALID_HANDLE_VALUE
                return create(path, *args)

            api.CreateFileW.side_effect = fail_target
            with self.subTest(code=code), patch("oneploom.platforms.windows.files.file_api", return_value=api):
                with self.assertRaises(Problem) as caught:
                    with protected_file(self.path):
                        self.fail("open error ignored")
                self.assertEqual(caught.exception.reason, reason)
            self.assertEqual(self.path.read_bytes(), self.original)
            moved = self.root / "moved"
            self.folder.rename(moved)
            moved.rename(self.folder)

    def test_close_failure_is_not_success_and_other_handles_are_closed(self):
        api = Mock(wraps=file_api())
        close = api.CloseHandle._mock_wraps

        def fail_after_close(handle):
            self.assertTrue(close(handle))
            return 0

        api.CloseHandle.side_effect = fail_after_close
        with patch("oneploom.platforms.windows.files.file_api", return_value=api), self.assertRaises(Problem) as caught:
            with protected_file(self.path):
                pass
        self.assertEqual(caught.exception.reason, "file_close_failed")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.folder.rename(self.root / "moved")


if __name__ == "__main__":
    unittest.main()
