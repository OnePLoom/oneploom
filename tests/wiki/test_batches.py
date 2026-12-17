"""대규모 자료를 자르거나 문서 연결을 잃지 않고 원문 단위로 나눈다."""

import json
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki import batches, features, requirements


def source(n, text, *, shared=False):
    refs = [{"scope": "common", "role": "requirements", "section": "약관"}] if shared else []
    return {"root": "wiki" if shared else "code", "path": f"folder/{n}.txt", "source": n,
            "text": text, "first": 10, "references": refs}


class BatchTests(unittest.TestCase):
    def test_line_labels_are_visible_in_the_prompt_but_cannot_be_quoted(self):
        original = source(1, "first\r\n\n \rleft|right")
        prompt = batches.prompt([original]).decode()
        sent, = json.loads(prompt[prompt.index('{"sources":'):])["sources"]
        self.assertEqual(sent["text"], "10|first\r\n\n \r13|left|right")
        ref = {"source": 1, "line": 13, "quote": "left|right"}
        item = {"basis": "observed", "statement": "두 항목은 구분자로 나뉩니다.", "evidence": [ref]}
        candidate = {"items": [item], "source_checks": []}
        result = batches.check(candidate, [original])
        self.assertEqual(result["items"][0]["evidence"], [{"source": 1, "line": 13}])
        for invalid in (dict(ref, quote="13|left"), dict(ref, line=10), dict(ref, line=12)):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                batches.check(dict(candidate, items=[dict(item, evidence=[invalid])]), [original])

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
            prompt = batches.prompt(group).decode()
            sent = json.loads(prompt[prompt.index('{"sources":'):])["sources"]
            self.assertLessEqual(len(json.dumps(sent, ensure_ascii=False, separators=(",", ":")).encode()), 1024)
            for part in sent:
                self.assertTrue(part["text"].startswith(f"{part['first']}|"))
        self.assertIn(common, [s for group in groups for s in group])
        with self.assertRaises(Problem):
            batches.check({"source_checks": [], "items": [{
                "basis": "observed", "statement": "시간은 100밀리초입니다.",
                "evidence": [{"source": 1, "line": 10, "quote": "100밀리초"}]}]}, [parts[-1]])

    def test_one_citation_cannot_cover_a_later_segment_of_the_same_file(self):
        original = source(1, "limit = 100\r\nsecond = 50\r")
        first = source(1, "limit = 100\r\n")
        last = dict(source(1, "second = 50\r"), first=11)
        common = source(2, "public rule", shared=True)
        saved = {"items": [{"basis": "observed", "evidence": [{"source": 1, "line": 10}]}],
                 "source_checks": [{"evidence": {"source": 2, "line": 10}}]}
        groups = [[first, common], [last, common]]
        result = requirements.Materials([original, common]).review_summary(saved, [], groups=groups)
        self.assertEqual(result["source_count"], 3)
        self.assertEqual(result["uncited_sources"], [{"root": "code", "path": original["path"], "first": 11, "last": 11}])
        self.assertIn("미인용 자료 번호: 1", batches.prompt(groups[1], prior=saved).decode())
        self.assertEqual(batches._visible(saved, groups[0]), [1])
        self.assertEqual(batches._visible(saved, groups[1]), [])

    def test_large_aggregate_is_not_one_request_or_silent_truncation(self):
        sources = [source(n, "period = 100\n" * 245000) for n in range(1, 4)]
        groups = batches.partition(sources)
        self.assertGreater(len(groups), 3)
        self.assertTrue(all(len(batches.prompt(g)) <= batches.PROMPT_BYTES for g in groups))
        self.assertEqual("".join(s["text"] for group in groups for s in group), sources[0]["text"] * 3)
        with self.assertRaises(Problem):
            batches.partition([source(1, "a" * batches.SOURCE_BYTES)])

    def test_optional_shared_text_must_not_force_a_valid_long_line_to_fail(self):
        code = source(1, "a" * 845)
        common = source(2, "기본 정책", shared=True)
        with patch.object(batches, "SOURCE_BYTES", 1024):
            groups = batches.partition([code, common])
        self.assertEqual(groups, [[code], [common]])

    def test_one_blocked_target_does_not_disappear_or_stop_an_independent_target(self):
        goals = [{"target": n, "existing": []} for n in (1, 2)]
        parts = [{"routes": [dict(target=n, owner=0, standalone=False,
                                  status="blocked" if n == 1 and i == 2 else "needed",
                                  sources=[i], related=[n], reason="충돌" if i == 2 else "보강")
                             for n in (1, 2)]} for i in (1, 2)]
        for rows in (parts, parts[::-1]):
            first, second = batches.combine_routes(rows, goals, [source(1, "a"), source(2, "b")])["routes"]
            self.assertEqual((first["status"], first["reason"]), ("blocked", "충돌"))
            self.assertEqual(second["status"], "needed")
            self.assertEqual(second["sources"], [1, 2])

    def test_feature_parent_needs_consistent_evidence_and_never_creates_recursive_routes(self):
        flow = dict(name="flow", parent="group", related=[1])
        for bad in ("flow", "../group", "aux", "templates", "common", [], None):
            with self.subTest(parent=bad), self.assertRaises(Problem):
                features.check([dict(flow, parent=bad)], {1})
        for other in ("flow", "higher"):
            groups = [flow, dict(name="group", parent=other, related=[2])]
            self.assertEqual(features.layout(features.combine([{"features": groups}])), {})
        second = dict(name="other", parent="group", related=[2])
        siblings = features.combine([{"features": [flow, second]}])
        self.assertEqual(features.layout(siblings), {"flow": "group", "other": "group"})
        parts = [{"features": [flow, second]}, {"features": [dict(flow, parent="another", related=[3])]}]
        for order in (parts, parts[::-1]):
            combined = features.combine(order)
            self.assertEqual([group["name"] for group in combined], ["other"])
            self.assertEqual(features.layout(combined), {})
        jobs = [{"targets": [{"role": "contract"}], "items": [{"related": [1, 2]}, {"related": [1]}]}]
        routed = features.distribute(jobs, [flow, second])
        self.assertEqual(set(routed), {"group", "flow"})
        self.assertEqual(routed["group"][0]["items"], [{"related": [1, 2]}])

    def test_feature_groups_follow_visible_numbers_not_paths_or_batch_order(self):
        group = {"name": "first-flow", "related": [1, 2]}
        features.check([group], {1, 2})
        for invalid in ("../code", "NUL", "com1", "common", "first.md", "x" * 49):
            with self.subTest(name=invalid), self.assertRaises(Problem):
                features.check([dict(group, name=invalid)], {1, 2})
        for numbers in ([], [1, 1], [3], [True]):
            with self.subTest(numbers=numbers), self.assertRaises(Problem):
                features.check([dict(group, related=numbers)], {1, 2})
        second = {"name": "other", "related": [2, 3]}
        with self.assertRaises(Problem):
            features.check([group, second], {1, 2, 3})
        parts = [{"routes": [], "features": [g]} for g in (group, second)]
        for rows in (parts, parts[::-1]):
            groups = batches.combine_routes(rows, [], [])["features"]
            self.assertEqual(groups, [dict(group, related=[1]), dict(second, related=[3])])
            items = [{"related": ids} for ids in ([1], [3], [1, 3], [2], [])]
            jobs = features.distribute([{"targets": [{"scope": "common"}], "items": items}], groups)
            self.assertEqual(jobs["common"][0]["items"], items[2:])
            self.assertEqual(jobs["first-flow"][0]["items"], items[:1])
            self.assertEqual(jobs["other"][0]["items"], items[1:2])

    def test_multiple_document_owners_are_held_instead_of_overwritten(self):
        goals = [{"target": 1, "existing": []}]
        rows = [{"routes": [dict(target=1, owner=n, standalone=False, status="needed", sources=[n],
                                 related=[n], reason="기존 글 보강")]} for n in (1, 2)]
        merged, = batches.combine_routes(rows, goals, [source(1, "a"), source(2, "b")])["routes"]
        self.assertEqual((merged["owner"], merged["status"]), (0, "blocked"))
        self.assertEqual(merged["related"], [1, 2])

    def test_repeated_coordinates_merge_but_distinct_claims_survive(self):
        item = dict(statement="거부합니다.", basis="observed", evidence=[{"source": 2, "line": 1}])
        check = dict(role="context", evidence={"source": 3, "line": 10}, related=[1], reason="단위")
        result = batches.combine_items([{"items": [item], "source_checks": [check]},
                                        {"items": [dict(item, statement="허용합니다."), item],
                                         "source_checks": [check]}])
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual([r["related"] for r in result["source_checks"]], [[1], [2]])
