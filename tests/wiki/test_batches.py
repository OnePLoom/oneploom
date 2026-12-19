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
    def test_shared_configuration_keys_only_group_direct_uses_once(self):
        files = [
            dict(source(1, "a.timeout=20\na.mode=fast"), path="base.properties"),
            source(2, "unrelated"),
            dict(source(3, "a:\n  timeout: 30\n  mode: full\nb: yes"), path="profile.yml"),
            source(4, '@ConfigurationProperties(prefix="a")'),
            source(5, 'getProperty("b")'),
            source(6, 'getProperty("a.mode")'),
        ]
        with patch.object(batches, "SOURCE_COUNT", 4):
            groups = batches.partition(files)
        self.assertEqual([[s["source"] for s in group] for group in groups], [[1, 3, 4, 6], [2, 5]])

    def test_sparse_lines_preserve_numbers_without_making_the_gap_citable(self):
        groups = [[source(1, "aa\r\nomitted\r\nbb")], [source(2, "cc\n")]]
        request = manuscript.requests(groups, {})
        next(request)
        request.send({"findings": "a", "evidence": [{"source": 1, "line": i} for i in (12, 10, 12)]})
        writer = request.send({"findings": "b", "evidence": []})
        body = writer.prompt()
        record, = json.loads(body[body.index(b'{"reports":'):])["sources"]
        self.assertEqual(record["text"], "10|aa\r\n12|bb")
        self.assertNotIn(b"omitted", body)
        with self.assertRaises(Problem):
            manuscript.validate({"source": 1, "line": 11}, manuscript.LOCATION, writer.sources)

    def test_large_draft_only_splits_review_and_retains_each_previously_used_line(self):
        groups = [[source(i, "row")] for i in range(1, 4)]
        exchange = manuscript.requests(groups, {})
        next(exchange)
        for i in (1, 2, 3):
            writer = exchange.send({"findings": str(i) * 43000, "evidence": [{"source": i, "line": 10}]})
        self.assertEqual(len(writer.context["reports"]), 3)
        self.assertNotIn("window", writer.context)
        draft = {"review": "X" * 48000, "review_evidence": [{"source": 3, "line": 10}],
                 "questions": ["시점 확인"], "pages": [{"evidence": [{"source": 1, "line": 10}]}]}
        first = exchange.send(draft)
        self.assertEqual(first.context["window"], {"first": 1, "last": 2, "total": 3})
        self.assertEqual({s["source"] for s in first.sources}, {1, 2, 3})
        updated = dict(draft, remaining=["next"])
        last = exchange.send(updated)
        self.assertEqual(last.context["draft"], updated)
        self.assertEqual([s["source"] for s in last.sources], [1, 3])
        self.assertEqual(last.context["window"]["first"], 3)
        with self.assertRaises(StopIteration) as final:
            exchange.send(updated)
        self.assertEqual(final.exception.value, updated)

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
