"""저장된 연결이 같은 경로의 다른 물리 폴더로 넘어가지 않는지 확인한다."""

from contextlib import closing, nullcontext
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from oneploom.errors import Problem
from oneploom.platforms.windows import constants as win32
from oneploom.platforms.windows.files import directory_identity, file_api, FileInformation
from oneploom.platforms.windows.ownership import directory_ownership
from oneploom.projects.loading import load_connection
from oneploom.projects.planning import prepare_initial_connection
from oneploom.projects.store import read_settings
from oneploom.state.database import SCHEMA_VERSION, inspect_database
from tests.projects.fixtures import ConnectionFixture
from tests.platforms.windows.ownership_support import probe_directory


def change_creation_time(path):
    """합성 폴더의 생성 시각만 바꾼다. 실제 사용자 폴더에 사용하지 않는다."""
    api = file_api()
    handle = api.CreateFileW(str(path), win32.GENERIC_WRITE,
                            win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE, None,
                            win32.OPEN_EXISTING, win32.FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle == win32.INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = FileInformation()
        if not api.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        value = ((info.creation_time.dwHighDateTime << 32) | info.creation_time.dwLowDateTime) + 1
        changed = wintypes.FILETIME(value & 0xffffffff, value >> 32)
        api.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                   ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
        api.SetFileTime.restype = wintypes.BOOL
        if not api.SetFileTime(handle, ctypes.byref(changed), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        api.CloseHandle(handle)


@unittest.skipUnless(os.name == "nt", "실제 Windows 폴더와 DB 대상 대조")
class ProjectBindingTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?,revision=revision+1", (str(self.wiki),))

    def test_initial_preparation_persists_the_actual_directory(self):
        path = self.base / "first.db"
        prepare_initial_connection(path, self.root, str(self.wiki), db_id="first", task_id="first",
                                   plan_id="first-plan", verification_id="first-checks")
        with inspect_database(path) as db:
            self.assertEqual(db.execute("SELECT project_identity FROM current_connection").fetchone(),
                             (directory_identity(self.root),))
            self.assertEqual(read_settings(db, project_id="project-a", root=self.root).revision, 0)

    def test_same_path_replacement_with_copied_database_is_rejected(self):
        old = self.base / "old"
        self.root.rename(old)
        shutil.copytree(old, self.root)
        self.assertNotEqual(directory_identity(old), directory_identity(self.root))
        self.assert_rejected("state_mismatch", lambda: load_connection(self.root))

    def test_external_record_does_not_accept_new_folder_at_same_path(self):
        external = self.base / "external.db"
        shutil.copyfile(self.path, external)
        self.root.rename(self.base / "old")
        self.root.mkdir()
        before = self.files()
        with inspect_database(external) as db, self.assertRaises(Problem) as caught:
            read_settings(db, project_id="project-a", root=self.root)
        self.assertEqual(caught.exception.reason, "state_mismatch")
        self.assertEqual(before, self.files())

    def test_same_folder_new_children_do_not_change_binding(self):
        original = directory_identity(self.root)
        (self.root / "new-file.txt").write_text("new work", encoding="utf8")
        (self.root / "new-folder").mkdir()
        self.assertEqual(directory_identity(self.root), original)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_case_variants_preserve_binding(self):
        variant = Path(str(self.root).swapcase())
        self.assertEqual(directory_identity(variant), directory_identity(self.root))
        self.assertEqual(load_connection(variant).wiki_root, self.wiki)

    def test_reopen_in_another_process_observes_the_same_binding(self):
        code = "from pathlib import Path; import sys; from oneploom.platforms.windows.files import directory_identity; print(directory_identity(Path(sys.argv[1])))"
        done = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, str(self.root)],
                              cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.strip(), directory_identity(self.root))

    def test_rename_keeps_observation_but_does_not_rebind_old_path(self):
        identity = directory_identity(self.root)
        moved = self.base / "moved"
        self.root.rename(moved)
        self.assertEqual(directory_identity(moved), identity)
        self.path = moved / ".oneploom/state/state.db"
        with inspect_database(self.path) as db, self.assertRaises(Problem) as caught:
            read_settings(db, project_id="project-a", root=moved)
        self.assertEqual(caught.exception.reason, "state_mismatch")

    def test_creation_time_change_requires_reinspection(self):
        before = directory_identity(self.root)
        change_creation_time(self.root)
        self.assertNotEqual(directory_identity(self.root), before)
        self.assert_rejected("state_mismatch", lambda: load_connection(self.root))

    def test_identity_query_failure_does_not_fall_back_to_path(self):
        with patch("oneploom.platforms.windows.files.file_identity",
                   side_effect=Problem("state_identity_failed", "query failed", 3)):
            self.assert_rejected("state_identity_failed", lambda: load_connection(self.root))

    def test_unsupported_format_is_not_filled_with_current_folder_identity(self):
        self.path.rename(self.base / "current-format.db")
        # 미지원 번호 거부에 필요한 최소 식별 DB다. 배포된 구버전을 재현하는 것은 아니다.
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute("CREATE TABLE metadata(singleton INTEGER PRIMARY KEY,db_id TEXT,schema_version INTEGER)")
            db.execute("INSERT INTO metadata VALUES(1,'unsupported',?)", (SCHEMA_VERSION + 1,))
        self.assert_rejected("unsupported_state_version", lambda: load_connection(self.root))

    def test_creation_time_change_does_not_create_a_second_execution_owner(self):
        with directory_ownership(self.root):
            change_creation_time(self.root)
            self.assertEqual(probe_directory(self.root), "state_busy")

    def test_missing_or_failed_creation_time_is_not_an_identity(self):
        for success in (False, True):
            api = Mock()
            api.GetFileInformationByHandle.return_value = success
            with self.subTest(query_succeeded=success), \
                    patch("oneploom.platforms.windows.files.protected_directory", return_value=nullcontext(1)), \
                    patch("oneploom.platforms.windows.files.file_api", return_value=api), \
                    patch("oneploom.platforms.windows.files.file_identity", return_value=bytes(24)), \
                    self.assertRaises(Problem) as caught:
                directory_identity(self.root)
            self.assertEqual(caught.exception.reason, "state_identity_failed")

    def test_connection_planning_rejects_replaced_directory(self):
        old = self.base / "old"
        self.root.rename(old)
        shutil.copytree(old, self.root)
        self.assert_rejected("state_mismatch", self.prepare)


if __name__ == "__main__":
    unittest.main()
