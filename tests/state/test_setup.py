"""실제 Windows에서 최초 보존 위치, 남은 후보와 신규 생성 경계를 확인한다."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows.files import protected_directory
from oneploom.projects.planning import prepare_initial_connection
from oneploom.state.database import inspect_database
from oneploom.state.setup import find_setup_records, reserve_setup_record
from tests.platforms.windows.ownership_support import held_directory


SOURCE = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "nt", "실제 Windows 최초 보존 폴더")
class SetupRecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-setup-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "프로젝트 # 10%"
        self.data = self.base / "사용자 데이터"
        self.root.mkdir()
        self.data.mkdir()
        # OS 위치 조회만 합성 폴더로 대체한다. 생성/보호/탐색은 실제 제품 코드다.
        override = patch("oneploom.state.setup.local_app_data", return_value=self.data)
        override.start()
        self.addCleanup(override.stop)

    def files(self):
        return {p.relative_to(self.base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.base.rglob("*") if p.is_file()}

    def test_lookup_does_not_create_missing_product_folders(self):
        self.assertEqual(find_setup_records(self.root), ())
        self.assertEqual(list(self.data.iterdir()), [])

    def test_creation_and_discovery_share_the_project_location(self):
        with reserve_setup_record(self.root, "작업-01") as record:
            self.assertEqual(record.name, "작업-01")
            self.assertEqual(record.parent.parent, self.data / "OnepLoom/setup")
            self.assertRegex(record.parent.name, r"^[0-9a-f]{64}$")
            self.assertEqual(list(record.iterdir()), [])
            (record / "state.db").write_bytes(b"not a database")
        before = self.files()
        self.assertEqual(find_setup_records(self.root), (record,))
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".oneploom").exists())

    def test_case_variants_find_the_same_record(self):
        with reserve_setup_record(self.root, "work") as record:
            pass
        self.assertEqual(find_setup_records(Path(str(self.root).swapcase())), (record,))

    def test_other_project_records_are_not_opened(self):
        with reserve_setup_record(self.root, "a") as record:
            (record / "state.db").write_bytes(b"PRIVATE_VALUE invalid database")
        other = self.base / "other"
        other.mkdir()
        with patch("oneploom.state.setup.os.scandir", wraps=os.scandir) as scan:
            self.assertEqual(find_setup_records(other), ())
            self.assertNotIn(record.parent, [call.args[0] for call in scan.call_args_list])
        with reserve_setup_record(other, "b") as second:
            self.assertNotEqual(record.parent, second.parent)
        self.assertEqual(find_setup_records(self.root), (record,))
        self.assertEqual(find_setup_records(other), (second,))

    def test_empty_or_incomplete_record_blocks_duplicate_creation(self):
        with reserve_setup_record(self.root, "first") as record:
            pass
        for content in (None, b"", b"broken"):
            with self.subTest(content=content):
                if content is not None:
                    (record / "state.db").write_bytes(content)
                before = self.files()
                for name in ("first", "second"):
                    with self.assertRaises(Problem) as error:
                        with reserve_setup_record(self.root, name):
                            self.fail("must not reserve")
                    self.assertEqual(error.exception.reason, "setup_records_pending")
                self.assertEqual(self.files(), before)
                self.assertEqual(find_setup_records(self.root), (record,))

    def test_multiple_candidates_are_returned_without_selecting_the_latest(self):
        with reserve_setup_record(self.root, "z-last") as record:
            pass
        earlier = record.parent / "a-first"
        earlier.mkdir()
        self.assertEqual(find_setup_records(self.root), (earlier, record))
        self.assertEqual(list(earlier.iterdir()), [])

    def test_move_does_not_guess_or_relocate_old_records(self):
        with reserve_setup_record(self.root, "work") as record:
            pass
        moved = self.base / "moved"
        self.root.rename(moved)
        self.assertEqual(find_setup_records(moved), ())
        self.assertTrue(record.is_dir())
        self.assertEqual(list((self.data / "OnepLoom/setup").iterdir()), [record.parent])

    def test_replaced_project_at_same_path_does_not_authorize_record_reuse(self):
        with reserve_setup_record(self.root, "work") as record:
            pass
        self.root.rename(self.base / "original-project")
        self.root.mkdir()
        self.assertEqual(find_setup_records(self.root), (record,))
        with self.assertRaises(Problem) as error:
            with reserve_setup_record(self.root, "new"):
                self.fail("a location key is not an identity")
        self.assertEqual(error.exception.reason, "setup_records_pending")

    def test_invalid_task_names_do_not_create_product_data(self):
        for name in (None, "", " ", ".", "..", "../other", "a/b", "a\\b", "C:part", "NUL",
                     "work.", "work ", "a/.", "a\x00b", "\ud800"):
            with self.subTest(name=repr(name)), self.assertRaises(Problem):
                with reserve_setup_record(self.root, name):
                    self.fail("invalid name")
        self.assertEqual(list(self.data.iterdir()), [])

    def test_missing_or_non_path_project_is_not_an_empty_result(self):
        for root in (self.base / "missing", str(self.root)):
            with self.subTest(root=root), self.assertRaises(Problem):
                find_setup_records(root)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_missing_user_data_is_an_error_not_a_missing_record(self):
        with patch("oneploom.state.setup.local_app_data", return_value=self.base / "missing"):
            with self.assertRaises(Problem):
                find_setup_records(self.root)

    def test_external_storage_cannot_be_created_inside_project(self):
        data = self.root / "data"
        data.mkdir()
        with patch("oneploom.state.setup.local_app_data", return_value=data):
            with self.assertRaises(Problem) as error:
                with reserve_setup_record(self.root, "work"):
                    self.fail("not external")
        self.assertEqual(error.exception.reason, "unsupported_state_location")
        self.assertEqual(list(data.iterdir()), [])

    def test_unexpected_file_is_not_silently_skipped(self):
        with reserve_setup_record(self.root, "work") as record:
            pass
        (record.parent / "unknown").write_bytes(b"PRIVATE_VALUE")
        before = self.files()
        with self.assertRaises(Problem) as error:
            find_setup_records(self.root)
        self.assertNotIn("PRIVATE_VALUE", str(error.exception))
        self.assertEqual(self.files(), before)

    def test_enumeration_failure_is_not_an_empty_result(self):
        with reserve_setup_record(self.root, "work"):
            pass
        with patch("oneploom.state.setup.os.scandir", side_effect=PermissionError()):
            with self.assertRaises(Problem) as error:
                find_setup_records(self.root)
        self.assertEqual(error.exception.reason, "state_access_failed")

    def test_disappearing_candidate_is_not_skipped(self):
        with reserve_setup_record(self.root, "work") as record:
            pass
        @contextmanager
        def remove_then_open(path, **kwargs):
            if path == record:
                path.rmdir()
            with protected_directory(path, **kwargs) as handle:
                yield handle
        with patch("oneploom.state.setup.protected_directory", side_effect=remove_then_open):
            with self.assertRaises(Problem) as error:
                find_setup_records(self.root)
        self.assertEqual(error.exception.reason, "state_recovery_required")

    def test_product_parent_junction_is_not_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        link = self.data / "OnepLoom"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                       capture_output=True, check=True)
        with self.assertRaises(Problem):
            with reserve_setup_record(self.root, "work"):
                self.fail("junction")
        self.assertEqual(list(outside.iterdir()), [])

    def test_candidate_junction_is_not_followed(self):
        with reserve_setup_record(self.root, "work") as record:
            pass
        outside = self.base / "outside"
        outside.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(record.parent / "link"), str(outside)],
                       capture_output=True, check=True)
        with self.assertRaises(Problem):
            find_setup_records(self.root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_existing_product_parent_file_is_preserved(self):
        (self.data / "OnepLoom").write_bytes(b"keep")
        with self.assertRaises(Problem):
            with reserve_setup_record(self.root, "work"):
                self.fail("file parent")
        self.assertEqual((self.data / "OnepLoom").read_bytes(), b"keep")

    def test_existing_project_owner_blocks_creation(self):
        with held_directory(self.root):
            with self.assertRaises(Problem) as error:
                with reserve_setup_record(self.root, "work"):
                    self.fail("busy")
        self.assertEqual(error.exception.reason, "state_busy")
        self.assertEqual(list(self.data.iterdir()), [])

    def test_other_project_owner_does_not_block_creation(self):
        other = self.base / "other"
        other.mkdir()
        with held_directory(other):
            with reserve_setup_record(self.root, "work") as record:
                self.assertTrue(record.is_dir())

    def test_abandoned_owner_does_not_authorize_new_creation(self):
        @contextmanager
        def abandoned(root):
            yield True
        with patch("oneploom.state.setup.directory_ownership", side_effect=abandoned):
            with self.assertRaises(Problem) as error:
                with reserve_setup_record(self.root, "work"):
                    self.fail("recovery required")
        self.assertEqual(error.exception.reason, "state_recovery_required")
        self.assertEqual(list(self.data.iterdir()), [])

    def test_directory_creation_preserves_existing_folder_and_rejects_exclusive_reuse(self):
        path = self.data / "existing"
        path.mkdir()
        (path / "note.txt").write_bytes(b"keep")
        with protected_directory(path, create=True):
            self.assertEqual((path / "note.txt").read_bytes(), b"keep")
        with self.assertRaises(Problem) as error:
            with protected_directory(path, create=True, exclusive=True):
                self.fail("existing folder")
        self.assertEqual(error.exception.reason, "file_destination_exists")
        self.assertEqual((path / "note.txt").read_bytes(), b"keep")

    def test_invalid_directory_modes_do_not_create_files(self):
        for values in ({"create": 1}, {"exclusive": True}, {"create": True, "exclusive": "yes"}):
            with self.subTest(values=values), self.assertRaises(Problem):
                with protected_directory(self.data / "new", **values):
                    self.fail("invalid options")
        self.assertEqual(list(self.data.iterdir()), [])

    def test_exception_preserves_partial_record_and_releases_handles(self):
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with reserve_setup_record(self.root, "work") as record:
                (record / "state.db").write_bytes(b"partial")
                raise RuntimeError("interrupted")
        self.assertEqual(find_setup_records(self.root), (record,))
        self.assertEqual((record / "state.db").read_bytes(), b"partial")
        record.rename(record.with_name("retained"))

    def test_root_and_record_are_protected_during_preparation(self):
        with reserve_setup_record(self.root, "work") as record:
            for path in (self.root, record, record.parent):
                with self.subTest(path=path), self.assertRaises(OSError):
                    path.rename(path.with_name(path.name + "-moved"))

    def test_existing_initial_connection_generator_uses_reserved_location(self):
        subprocess.run(["git", "init", "--quiet", str(self.root)], capture_output=True, check=True)
        module = self.root / "oneploom"
        module.mkdir()
        (module / "project.json").write_text(
            '{"project_id":"project-a","wiki":{"path":null,"map":"map.json"}}', encoding="utf8")
        (module / "cli.py").write_text("# fixture", encoding="utf8")
        original = self.root / ".gitignore"
        original.write_bytes(b"# keep existing\r\n")
        wiki = self.base / "wiki"
        wiki.mkdir()
        (wiki / "map.json").write_text("{}", encoding="utf8")
        with reserve_setup_record(self.root, "connect-task") as record:
            review = prepare_initial_connection(record / "state.db", self.root, str(wiki),
                db_id="setup-db", task_id="connect-task", plan_id="connect-plan", verification_id="checks")
        with inspect_database(record / "state.db") as db:
            self.assertEqual(db.execute("SELECT db_id FROM metadata").fetchone(), ("setup-db",))
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchone(), ("connect-task",))
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions").fetchone(), (0,))
        self.assertIsNotNone(review)
        self.assertEqual(find_setup_records(self.root), (record,))
        self.assertEqual(original.read_bytes(), b"# keep existing\r\n")
        self.assertFalse((self.root / ".oneploom").exists())

    def test_terminated_process_leaves_discoverable_record(self):
        code = """
from pathlib import Path
import sys
from unittest.mock import patch
from oneploom.state.setup import reserve_setup_record
with patch('oneploom.state.setup.local_app_data', return_value=Path(sys.argv[2])):
    with reserve_setup_record(Path(sys.argv[1]), 'interrupted') as record:
        (record / 'state.db').write_bytes(b'partial')
        print('ready', flush=True)
        sys.stdin.readline()
"""
        child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-u", "-c", code,
                                  str(self.root), str(self.data)], cwd=SOURCE, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf8")
        messages = queue.Queue()
        reader = threading.Thread(target=lambda: messages.put(child.stdout.readline()), daemon=True)
        reader.start()
        try:
            self.assertEqual(messages.get(timeout=20).strip(), "ready")
            child.kill()  # 이번 시험에서 만든 자식 프로세스만 종료한다.
            child.communicate(timeout=20)
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=20)
            reader.join(timeout=20)
        records = find_setup_records(self.root)
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0] / "state.db").read_bytes(), b"partial")
        with self.assertRaises(Problem) as error:
            with reserve_setup_record(self.root, "new-work"):
                self.fail("interrupted record must be inspected")
        self.assertEqual(error.exception.reason, "setup_records_pending")


if __name__ == "__main__":
    unittest.main()
