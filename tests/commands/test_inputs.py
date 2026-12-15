"""자동화 입력의 문자 계약은 Windows 터미널의 기본 코드 페이지와 별개다."""

from argparse import Namespace
import io
import json
from pathlib import Path
import tempfile
import unittest

from oneploom.commands import connect, initialize, management
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem


class JsonInputTests(unittest.TestCase):
    def cases(self, source):
        evidence = {"channel": "agent", "response": "확인했습니다. 연결 적용을 허용합니다."}
        return (
            (initialize.read_request, Namespace(input=source), {"plan_ref": {}, "evidence": evidence}),
            (connect.read_request, parse_args(["connect", "--input", str(source)]), {"wiki_root": "C:/문서/위키"}),
            (management.read_confirmation, Namespace(input=source),
             {"plan_ref": {}, "decision": "approved", "evidence": evidence}),
        )

    def test_utf8_pipe_preserves_korean_when_text_stream_uses_windows_encoding(self):
        for read, args, expected in self.cases("-"):
            raw = json.dumps(expected, ensure_ascii=False).encode("utf-8")
            with self.subTest(reader=read.__module__), io.TextIOWrapper(
                io.BytesIO(raw), encoding="cp949", errors="surrogateescape"
            ) as stream:
                self.assertEqual(read(args, stream), expected)
                self.assertEqual(stream.encoding, "cp949")

    def test_decoded_text_input_still_accepts_korean(self):
        for read, args, expected in self.cases("-"):
            with self.subTest(reader=read.__module__):
                self.assertEqual(read(args, io.StringIO(json.dumps(expected, ensure_ascii=False))), expected)

    def test_utf8_file_does_not_consume_standard_input(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "confirmation.json"
            for read, args, expected in self.cases(str(file)):
                file.write_text(json.dumps(expected, ensure_ascii=False), encoding="utf-8")
                stream = io.StringIO("unrelated input")
                with self.subTest(reader=read.__module__):
                    self.assertEqual(read(args, stream), expected)
                    self.assertEqual(stream.tell(), 0)

    def test_invalid_utf8_is_reported_without_echoing_the_input(self):
        for read, args, expected in self.cases("-"):
            raw = json.dumps(expected, ensure_ascii=False).encode("utf-8").replace(b'": "', b'": "\xff', 1)
            with self.subTest(reader=read.__module__), io.TextIOWrapper(
                io.BytesIO(raw), encoding="latin-1"
            ) as stream:
                with self.assertRaises(Problem) as caught:
                    read(args, stream)
                self.assertNotIn("private", str(caught.exception))

    def test_duplicate_keys_remain_invalid(self):
        for read, args, _ in self.cases("-"):
            with self.subTest(reader=read.__module__), self.assertRaises(Problem):
                read(args, io.StringIO('{"evidence":{},"evidence":{}}'))


if __name__ == "__main__":
    unittest.main()
