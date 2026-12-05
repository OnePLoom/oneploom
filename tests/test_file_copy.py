"""Windows의 검증된 원문 복사와 실패/중단 뒤 원본 및 후보 보존."""

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from tests.state.test_handoff_file import change_creation_time
from tests.test_file_rename import set_junction


@unittest.skipUnless(os.name == "nt", "실제 Windows 파일 복사")
class FileCopyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-file-copy-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "원본 # 10%.bin"
        self.source.write_bytes(b"copy\x00\xff\r\n")
        self.destination = self.root / "새 사본.bin"
        self.expected = files.observe_file(self.source)

    def copy(self):
        return files.copy_verified_file(self.source, self.destination, expected=self.expected)

    def assert_original(self):
        self.assertEqual(files.observe_file(self.source), self.expected)

    def test_binary_empty_and_multiple_buffers_preserve_exact_content(self):
        for index, body in enumerate((b"", b"copy\x00\xff\r\n", bytes(range(256)) * 8193)):
            with self.subTest(size=len(body)):
                self.source.write_bytes(body)
                self.expected = files.observe_file(self.source)
                self.destination = self.root / f"copy-{index}.bin"
                copied = self.copy()
                self.assertEqual(self.destination.read_bytes(), body)
                self.assertEqual(copied.sha256, hashlib.sha256(body).hexdigest())
                self.assertEqual(copied.size, len(body))
                self.assertEqual(files.observe_file(self.destination), copied)
                self.assertNotEqual(copied.identity, self.expected.identity)
                self.assert_original()

    def test_existing_target_including_empty_file_is_never_overwritten(self):
        for body in (b"", b"user data"):
            with self.subTest(body=body):
                self.destination.write_bytes(body)
                with self.assertRaises(Problem):
                    self.copy()
                self.assertEqual(self.destination.read_bytes(), body)
                self.assert_original()

    def test_changed_source_content_does_not_create_candidate(self):
        self.source.write_bytes(b"later edit")
        with self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_changed")
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.source.read_bytes(), b"later edit")

    def test_same_content_with_changed_identity_does_not_create_candidate(self):
        change_creation_time(self.source)
        with self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_changed")
        self.assertFalse(self.destination.exists())

    def test_wrong_expected_hash_or_size_does_not_create_candidate(self):
        for expected in (replace(self.expected, sha256="0" * 64), replace(self.expected, size=123)):
            with self.subTest(expected=expected), self.assertRaises(Problem):
                files.copy_verified_file(self.source, self.destination, expected=expected)
            self.assertFalse(self.destination.exists())
        self.assert_original()

    def test_missing_source_and_parent_do_not_create_folders(self):
        self.destination = self.root / "missing" / "candidate"
        with self.assertRaises(Problem):
            self.copy()
        self.assertFalse(self.destination.parent.exists())
        self.assert_original()
        with self.assertRaises(Problem):
            files.copy_verified_file(self.root / "absent", self.root / "copy", expected=self.expected)
        self.assertFalse((self.root / "copy").exists())

    def test_same_source_and_destination_preserves_original(self):
        self.destination = self.source
        with self.assertRaises(Problem):
            self.copy()
        self.assert_original()

    def test_source_or_target_hard_link_is_not_followed(self):
        alias = self.root / "alias"
        os.link(self.source, alias)
        with self.assertRaises(Problem):
            self.copy()
        self.assertFalse(self.destination.exists())
        alias.unlink()
        os.link(self.source, self.destination)
        with self.assertRaises(Problem):
            self.copy()
        self.assertEqual(self.destination.read_bytes(), b"copy\x00\xff\r\n")

    def test_target_junction_parent_does_not_write_outside(self):
        other = self.root / "other"
        other.mkdir()
        link = self.root / "link"
        link.mkdir()
        set_junction(link, other)
        self.destination = link / "candidate"
        with self.assertRaises(Problem):
            self.copy()
        self.assertFalse((other / "candidate").exists())
        self.assert_original()

    def test_source_busy_does_not_create_candidate(self):
        with files.protected_file(self.source), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_busy")
        self.assertFalse(self.destination.exists())

    def test_flush_failure_preserves_original_and_candidate_for_inspection(self):
        with patch.object(files.os, "fsync", side_effect=OSError("injected flush failure")):
            with self.assertRaises(Problem) as caught:
                self.copy()
        self.assertEqual(caught.exception.reason, "file_copy_failed")
        self.assert_original()
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())
        with self.assertRaises(Problem):
            self.copy()

    def test_interruption_preserves_candidate_without_reporting_success(self):
        with patch.object(files.os, "fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.copy()
        self.assert_original()
        self.assertTrue(self.destination.is_file())
        # 보호 자원이 해제돼 후속 확인이 가능해야 한다.
        files.observe_file(self.destination)

    def test_short_write_is_not_a_successful_copy(self):
        create = files.candidate_file

        @contextmanager
        def short_writer(path):
            with create(path) as stream:
                write = stream.write
                stream.write = lambda block: write(block[:1])
                yield stream

        with patch.object(files, "candidate_file", short_writer), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_copy_failed")
        self.assert_original()
        self.assertEqual(self.destination.read_bytes(), b"c")

    def test_copy_error_preserves_partial_candidate(self):
        create = files.candidate_file

        @contextmanager
        def failed_writer(path):
            with create(path) as stream:
                stream.write(b"partial")
                stream.write = lambda _: (_ for _ in ()).throw(OSError("injected disk failure"))
                yield stream

        with patch.object(files, "candidate_file", failed_writer), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_copy_failed")
        self.assert_original()
        self.assertEqual(self.destination.read_bytes(), b"partial")

    def test_changed_candidate_after_close_is_rejected(self):
        observe = files.observe_file

        def changed(path):
            self.destination.write_bytes(b"external change")
            return observe(path)

        with patch.object(files, "observe_file", side_effect=changed), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_changed")
        self.assert_original()
        self.assertEqual(self.destination.read_bytes(), b"external change")

    def test_close_error_is_not_suppressed(self):
        create = files.candidate_file

        @contextmanager
        def failed_close(path):
            with create(path) as stream:
                yield stream
            raise Problem("file_close_failed", "injected close failure")

        with patch.object(files, "candidate_file", failed_close), self.assertRaises(Problem) as caught:
            self.copy()
        self.assertEqual(caught.exception.reason, "file_close_failed")
        self.assert_original()
        self.assertTrue(self.destination.is_file())

    def test_invalid_expected_is_rejected_before_open(self):
        with patch.object(files, "protected_file", side_effect=AssertionError("must not open")):
            with self.assertRaises(Problem) as caught:
                files.copy_verified_file(self.source, self.destination, expected=None)
        self.assertEqual(caught.exception.reason, "invalid_file_request")

    def test_created_callback_observes_empty_candidate_before_body_write(self):
        observations = []
        copied = files.copy_verified_file(self.source, self.destination, expected=self.expected,
                                           on_created=observations.append)
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0].size, 0)
        self.assertEqual(observations[0].sha256, hashlib.sha256(b"").hexdigest())
        self.assertEqual(observations[0].identity, copied.identity)
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())

    def test_created_callback_failure_does_not_write_body(self):
        def record(_):
            raise Problem("record_failed", "injected record failure")
        with self.assertRaises(Problem) as caught:
            files.copy_verified_file(self.source, self.destination, expected=self.expected, on_created=record)
        self.assertEqual(caught.exception.reason, "record_failed")
        self.assertEqual(self.destination.read_bytes(), b"")
        self.assert_original()

    def test_invalid_created_callback_is_rejected_before_open(self):
        with patch.object(files, "protected_file", side_effect=AssertionError("must not open")):
            with self.assertRaises(Problem):
                files.copy_verified_file(self.source, self.destination, expected=self.expected, on_created="record")


if __name__ == "__main__":
    unittest.main()
