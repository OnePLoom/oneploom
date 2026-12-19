"""대규모 자료를 자르거나 문서 연결을 잃지 않고 원문 단위로 나눈다."""

import json
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki import batches, manuscript


def source(n, text, *, shared=False):
    refs = [{"scope": "common", "role": "requirements", "section": "약관"}] if shared else []
    return {"root": "wiki" if shared else "code", "path": f"folder/{n}.txt", "source": n,
            "text": text, "first": 10, "references": refs}


class BatchTests(unittest.TestCase):
    def test_only_numbered_sources_actually_shared_with_the_next_role_are_available(self):
        groups = [[source(1, "first\nsecond\nthird\n")], [source(2, "note\n", shared=True)]]
        evidence = {"source": 1, "line": 11}
        selected = manuscript.references(groups, [{"evidence": [evidence]}, {"evidence": []}])
        self.assertEqual([(s["source"], s["text"], s["first"]) for s in selected],
                         [(1, "second\n", 11), (2, "note\n", 10)])
        manuscript.validate(evidence, manuscript.LOCATION, selected)
        with self.assertRaises(Problem):
            manuscript.validate(dict(evidence, line=10), manuscript.LOCATION, selected)

    def test_long_utf8_file_keeps_line_boundaries_and_common_documents(self):
        original = source(1, "실행 시간 100밀리초\r\n" * 1000)
        common = source(2, "기본 정책", shared=True)
        with patch.object(batches, "SOURCE_BYTES", 1024):
            groups = batches.partition([original, common])
        parts = [s for group in groups for s in group if s["root"] == "code"]
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(s["text"] for s in parts), original["text"])
        self.assertEqual(parts[-1]["first"] + len(parts[-1]["text"].splitlines()), 1010)
        for group in groups:
            prompt = next(manuscript.requests([group], {})).prompt().decode()
            sent = json.loads(prompt[prompt.index('{"sources":'):])["sources"]
            self.assertLessEqual(len(json.dumps(sent, ensure_ascii=False, separators=(",", ":")).encode()), 1024)
            for part in sent:
                self.assertTrue(part["text"].startswith(f"{part['first']}|"))
        self.assertIn(common, [s for group in groups for s in group])
        with self.assertRaises(Problem):
            manuscript.validate({"source": 1, "line": 10}, manuscript.LOCATION, [parts[-1]])

    def test_large_aggregate_is_not_one_request_or_silent_truncation(self):
        sources = [source(n, "period = 100\n" * 245000) for n in range(1, 4)]
        groups = batches.partition(sources)
        self.assertGreater(len(groups), 3)
        self.assertTrue(all(len(next(manuscript.requests([g], {})).prompt()) <= batches.PROMPT_BYTES for g in groups))
        self.assertEqual("".join(s["text"] for group in groups for s in group), sources[0]["text"] * 3)
        with self.assertRaises(Problem):
            batches.partition([source(1, "a" * batches.SOURCE_BYTES)])

    def test_optional_shared_text_must_not_force_a_valid_long_line_to_fail(self):
        code = source(1, "a" * 845)
        common = source(2, "기본 정책", shared=True)
        with patch.object(batches, "SOURCE_BYTES", 1024):
            groups = batches.partition([code, common])
        self.assertEqual(groups, [[code], [common]])
