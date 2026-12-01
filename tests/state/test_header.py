"""공식 SQLite 머리말의 최소 지원 판단. 전체 DB 무결성 판정은 아니다."""

import io
import struct
import unittest
from unittest.mock import Mock

from oneploom.errors import Problem
from oneploom.state.header import _check_header


class HeaderTests(unittest.TestCase):
    def header(self, write=1, read=1, signature=b"SQLite format 3\0"):
        return struct.pack(">16sHBB", signature, 4096, write, read)

    def test_rollback_prefix_is_accepted_without_reading_the_document_body(self):
        stream = io.BytesIO(self.header() + b"body")
        _check_header(stream)
        self.assertEqual(stream.read(), b"body")

    def test_wal_mixed_and_unknown_versions_are_rejected(self):
        for write, read in ((2, 2), (1, 2), (2, 1), (3, 1), (1, 3), (0, 0)):
            with self.subTest(write=write, read=read), self.assertRaises(Problem) as caught:
                _check_header(io.BytesIO(self.header(write, read)))
            self.assertEqual(caught.exception.reason, "unsupported_state_settings")

    def test_truncated_empty_and_wrong_signature_are_not_new_databases(self):
        for content in (b"", self.header()[:-1], self.header(signature=b"PRIVATE_VALUE")):
            with self.subTest(length=len(content)), self.assertRaises(Problem) as caught:
                _check_header(io.BytesIO(content))
            self.assertEqual(caught.exception.reason, "state_database_failed")
            self.assertNotIn("PRIVATE_VALUE", str(caught.exception))

    def test_access_error_is_not_empty_header_or_echoed_input(self):
        stream = Mock()
        stream.read.side_effect = PermissionError("PRIVATE_VALUE")
        with self.assertRaises(Problem) as caught:
            _check_header(stream)
        self.assertEqual(caught.exception.reason, "state_access_failed")
        self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
