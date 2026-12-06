"""파일 관측과 같은 후보만 기존 대상을 덮지 않고 배치한다."""

from dataclasses import replace
import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from tests import test_file_copy as fixture
from tests.state.test_handoff_file import change_creation_time


@unittest.skipUnless(os.name == "nt", "실제 Windows 후보 배치")
class FilePlacementTests(unittest.TestCase):
    setUp = fixture.FileCopyTests.setUp

    def place(self):
        return files.place_verified_file(self.source, self.destination, expected=self.expected)

    def test_expected_file_moves_and_preserves_identity_and_body(self):
        placed = self.place()
        self.assertEqual(placed, self.expected)
        self.assertFalse(self.source.exists())
        self.assertEqual(files.observe_file(self.destination), self.expected)

    def test_deleted_destination_name_can_receive_the_verified_replacement(self):
        self.destination.write_bytes(b"old backup")
        change_creation_time(self.destination)
        self.destination.unlink()
        before = self.source.stat()
        try:
            placed = self.place()
        except Problem as error:
            after = self.destination.stat() if self.destination.exists() else self.source.stat()
            self.fail(f"{error.reason}: {error}; same_file_id={before.st_ino == after.st_ino}; "
                      f"same_creation_time={before.st_birthtime_ns == after.st_birthtime_ns}")
        self.assertFalse(self.source.exists())
        self.assertTrue(self.expected.matches_after_rename(placed))
        self.assertEqual(files.observe_file(self.destination), placed)

    def test_creation_time_changed_by_rename_keeps_the_same_file_and_body(self):
        rename = files.rename_file
        def moved(*args, **kwargs):
            rename(*args, **kwargs)
            # 로컬 파일시스템의 캐시 설정과 무관하게 시각 변화만 주입한다.
            change_creation_time(self.destination)
        with patch.object(files, "rename_file", side_effect=moved):
            placed = self.place()
        self.assertNotEqual(placed.identity, self.expected.identity)
        self.assertEqual(placed.file_id, self.expected.file_id)
        self.assertEqual((placed.sha256, placed.size), (self.expected.sha256, self.expected.size))
        self.assertEqual(files.observe_file(self.destination), placed)

    def test_existing_target_is_not_overwritten_or_rolled_back(self):
        for content in (b"", b"user"):
            with self.subTest(content=content):
                self.destination.write_bytes(content)
                with self.assertRaises(Problem):
                    self.place()
                self.assertEqual(self.destination.read_bytes(), content)
                self.assertEqual(files.observe_file(self.source), self.expected)

    def test_stale_identity_even_with_same_body_is_rejected(self):
        change_creation_time(self.source)
        with self.assertRaises(Problem) as caught:
            self.place()
        self.assertEqual(caught.exception.reason, "file_changed")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())

    def test_expected_size_or_content_mismatch_is_rejected(self):
        for expected in (replace(self.expected, size=123), replace(self.expected, sha256="0" * 64)):
            with self.subTest(expected=expected), self.assertRaises(Problem):
                files.place_verified_file(self.source, self.destination, expected=expected)
            self.assertTrue(self.source.exists())
            self.assertFalse(self.destination.exists())

    def test_changed_target_after_rename_is_not_restored_over_user_data(self):
        observe = files.observe_file

        def changed(path):
            self.destination.write_bytes(b"user change")
            return observe(path)

        with patch.object(files, "observe_file", side_effect=changed), self.assertRaises(Problem):
            self.place()
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), b"user change")

    def test_os_error_preserves_files_and_is_reported(self):
        with patch.object(files, "rename_file", side_effect=OSError("injected")), self.assertRaises(Problem) as caught:
            self.place()
        self.assertEqual(caught.exception.reason, "file_place_failed")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())

    def test_same_path_is_not_reported_as_new_placement(self):
        self.destination = self.source
        with self.assertRaises(Problem) as caught:
            self.place()
        self.assertEqual(caught.exception.reason, "invalid_file_request")
        self.assertEqual(files.observe_file(self.source), self.expected)

    def test_verified_context_reports_read_error_without_entering_body(self):
        with patch.object(files, "_observe_stream", side_effect=OSError("injected read")):
            with self.assertRaises(Problem) as caught:
                with files.verified_file(self.source, expected=self.expected):
                    self.fail("failed observation must not enter")
        self.assertEqual(caught.exception.reason, "file_verification_failed")
        self.assertEqual(files.observe_file(self.source), self.expected)

    def test_verified_context_checks_after_body_and_keeps_original(self):
        observe = files._observe_stream
        calls = 0

        def fail_after(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected final check")
            return observe(*args)

        entered = False
        with patch.object(files, "_observe_stream", side_effect=fail_after):
            with self.assertRaises(Problem) as caught:
                with files.verified_file(self.source, expected=self.expected):
                    entered = True
        self.assertTrue(entered)
        self.assertEqual(caught.exception.reason, "file_verification_failed")
        self.assertEqual(files.observe_file(self.source), self.expected)


if __name__ == "__main__":
    unittest.main()
