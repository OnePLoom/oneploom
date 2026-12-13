import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki.requirements import Materials, record, review
from oneploom.wiki.sections import Excerpt
from oneploom.wiki.selection import Reference
from oneploom.wiki.sources import SourceEntry, SourceStatus


class RequirementsTests(unittest.TestCase):
    def setUp(self):
        self.materials = Materials()
        self.add("code", "primary/rules.py", 1, "period = 100\n")
        self.add("wiki", "limit.md", 12, "# 시간\r\n계약상 90밀리초\r\n")
        self.code = {"source": 1, "line": 1, "quote": "period = 100"}
        self.document = {"source": 2, "line": 13, "quote": "계약상 90밀리초"}

    def add(self, root, path, first, text):
        entry = SourceEntry(root, path, SourceStatus.AVAILABLE, None, len(text.encode()))
        self.materials.add(entry, Excerpt(first, (), text))

    def test_per_user_rules_and_templates_are_not_sources(self):
        for path in ("AGENTS.md", "sub/AGENTS.override.md", ".agents/skills/format/SKILL.md",
                     ".codex/config.toml", "templates/limit.md", ".github/ISSUE_TEMPLATE/bug.yml"):
            self.add("code", path, 1, "PERSONAL_TEMPLATE")
        self.add("wiki", "map.json", 1, "PERSONAL_TEMPLATE")
        self.assertEqual(len(self.materials.sources), 2)
        self.assertNotIn(b"PERSONAL_TEMPLATE", self.materials.prompt())
        self.assertNotIn("period = 100", repr(self.materials))
        self.assertEqual(self.materials.size, len("period = 100\n# 시간\r\n계약상 90밀리초\r\n".encode()))

    def test_source_templates_and_workflow_are_still_application_evidence(self):
        for path in ("templates/limit.html", ".github/workflows/test.yml", "map.json"):
            self.add("code", path, 1, "application")
        self.assertEqual(len(self.materials.sources), 5)

    def test_review_resolves_each_original_line_and_stores_no_quote(self):
        items = [{"basis": "conflict", "statement": "실제 시간과 약속한 시간이 다릅니다.",
                  "evidence": [self.code, self.document]}]
        proposal = {"items": items, "source_checks": []}
        checked = review(proposal, self.materials.sources)
        items, checks = checked
        self.assertEqual(items[0]["evidence"][1], {"root": "wiki", "path": "limit.md", "line": 13})
        self.assertEqual(checks, [])
        saved = record(proposal, None)
        for secret in ("quote", "period = 100", "계약상 90밀리초"):
            self.assertNotIn(secret, str(saved))
        self.assertEqual(review({"items": saved["items"], "source_checks": []},
                                self.materials.sources, stored=True), checked)

    def test_invalid_grounding_is_never_a_requirement(self):
        valid = {"basis": "observed", "statement": "현재 시간은 100입니다.", "evidence": [self.code]}
        for override in ({"basis": "documented"}, {"basis": "chosen"}, {"basis": "conflict"},
                         {"evidence": [self.document]}, {"evidence": []}, {"extra": "unknown field"},
                         {"evidence": [dict(self.code, source=True)]}, {"evidence": [dict(self.code, line=0)]},
                         {"evidence": [dict(self.code, quote="분 단위")]}, {"evidence": [dict(self.code, quote=" ")]},
                         {"evidence": [dict(self.code, source=3)]}, {"statement": "token = test_fixture"},
                         {"statement": "erase\x1b[2J"}, {"statement": "C:\\Example\\path"},
                         {"basis": "conflict", "evidence": [self.code, self.code]}):
            with self.subTest(override=override), self.assertRaises(Problem):
                review({"items": [dict(valid, **override)], "source_checks": []}, self.materials.sources)

    def test_blank_part_has_no_line_to_review_or_send(self):
        self.add("code", "primary/empty.py", 1, " \r\n\t\n")
        self.assertEqual(len(self.materials.sources), 2)
        self.assertNotIn(b"empty.py", self.materials.prompt())

    def test_support_needs_a_real_line_reason_and_link_to_the_original_item(self):
        item = {"basis": "observed", "statement": "기본 시간은 100밀리초입니다.", "evidence": [self.code]}
        note = {"role": "context", "related": [1], "reason": "표시 시간의 단위를 설명합니다.",
                "evidence": self.document}
        for bad in (None, "ok", [None], [note, note], [dict(note, role="unimportant")],
                    [dict(note, related=[])], [dict(note, related=[0])], [dict(note, related=[True])],
                    [dict(note, related=[1, 1])], [dict(note, related=[2])], [dict(note, role="verification")],
                    [dict(note, reason=" ")], [dict(note, reason="secret = test_fixture")],
                    [dict(note, reason="C:\\Example\\path")], [dict(note, extra="skip")],
                    [dict(note, evidence=self.code)], [dict(note, evidence=dict(self.document, line=11))],
                    [dict(note, evidence=dict(self.document, source=3))],
                    [dict(note, evidence=dict(self.document, quote="다른 문장"))]):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                review({"items": [item], "source_checks": bad}, self.materials.sources)
        with self.assertRaises(Problem):
            review({"items": [item]}, self.materials.sources)

    def test_outside_reference_cannot_answer_a_missing_condition_or_invent_a_source(self):
        item = {"basis": "observed", "statement": "시간을 설정합니다.", "evidence": [self.code]}
        note = {"role": "outside_scope", "related": [1], "reason": "저장 방식은 범위 밖입니다.",
                "evidence": self.code}
        missing = dict(note, role="unresolved", reason="단위를 확인해야 합니다.")
        proposal = {"items": [item], "source_checks": [note, missing]}
        _, checks = review(proposal, self.materials.sources)
        self.assertEqual(self.materials.review_summary(proposal, checks)["unresolved_items"], [1])
        for invalid in (note, dict(note, related=[2]), dict(note, reason=" "),
                        dict(note, evidence=dict(self.code, source=3)), dict(note, evidence=dict(self.code, quote="wrong"))):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                review(dict(proposal, source_checks=[note, invalid]), self.materials.sources)

    def test_unresolved_check_can_identify_a_missing_condition_in_a_cited_source(self):
        item = {"basis": "documented", "statement": "기본 시간은 90밀리초입니다.", "evidence": [self.document]}
        note = {"role": "unresolved", "related": [1], "reason": "적용 시점이 불명확합니다.",
                "evidence": self.document}
        proposal = {"items": [item], "source_checks": [note]}
        checked = review(proposal, self.materials.sources)
        saved = record(proposal, None)
        self.assertNotIn("quote", str(saved))
        self.assertNotIn("계약상 90밀리초", str(saved))
        stored = {"items": saved["items"], "source_checks": saved["source_checks"]}
        self.assertEqual(review(stored, self.materials.sources, stored=True), checked)
        stored["source_checks"][0]["evidence"]["line"] = 99
        with self.assertRaises(Problem):
            review(stored, self.materials.sources, stored=True)

    def test_boundary_test_can_support_other_claims_and_expose_a_missing_case(self):
        self.add("code", "primary/test_lag.py", 3,
                 "def test_boundary():\n    assert lag(24999) == 2500\n    assert lag(25000) == 0\n")
        lower = {"source": 3, "line": 4, "quote": "lag(24999)"}
        upper = {"source": 3, "line": 5, "quote": "lag(25000)"}
        items = [{"basis": "observed", "statement": "시간 경계 검사입니다.", "evidence": [lower, upper]},
                 {"basis": "unknown", "statement": "예외 검사는 미확인입니다.", "evidence": [lower]}]
        support = {"role": "verification", "related": [1, 2], "reason": "경계값 검사입니다.",
                   "evidence": {"source": 3, "line": 3, "quote": "test_boundary"}}
        missing = {"role": "unresolved", "related": [2], "reason": "음수 검사는 확인할 수 없습니다.",
                   "evidence": upper}
        proposal = {"items": items, "source_checks": [support, missing]}
        checked = review(proposal, self.materials.sources)
        saved = record(proposal, None)
        stored = {key: saved[key] for key in proposal}
        self.assertEqual(review(stored, self.materials.sources, stored=True), checked)
        summary = self.materials.review_summary(saved, checked[1])
        self.assertEqual(summary["unresolved_items"], [2])
        self.assertEqual(len(summary["uncited_sources"]), 2)
        self.assertNotIn("quote", str(saved))

    def test_same_line_can_support_a_different_requirement_but_not_duplicate_a_link(self):
        items = [{"basis": "observed", "statement": "기본 시간입니다.", "evidence": [self.code]},
                 {"basis": "documented", "statement": "계약 시간입니다.", "evidence": [self.document]}]
        note = {"role": "context", "related": [1], "reason": "계약 시간을 함께 검토합니다.",
                "evidence": self.document}
        issue = dict(note, role="unresolved", reason="새 시간 적용일이 불명확합니다.")
        proposal = {"items": items, "source_checks": [note, issue]}
        _, checks = review(proposal, self.materials.sources)
        self.assertEqual(len(checks), 2)
        for extra in (dict(note, reason="같은 근거"), dict(note, related=[2]), dict(issue)):
            with self.subTest(extra=extra), self.assertRaises(Problem):
                review(dict(proposal, source_checks=[note, issue, extra]), self.materials.sources)

    def test_overlapping_unresolved_conditions_keep_each_reason_and_count_each_item_once(self):
        items = [{"basis": "documented", "statement": statement, "evidence": [self.document]}
                 for statement in ("계약 시간", "보정", "보존")]
        first = {"role": "unresolved", "related": [1, 2], "reason": "보정 적용 순서가 없습니다.",
                 "evidence": self.document}
        second = dict(first, related=[1, 3], reason="보존 기준이 없습니다.")
        proposal = {"items": items, "source_checks": [first, second]}
        _, checks = review(proposal, self.materials.sources)
        self.assertEqual([check["reason"] for check in checks], [first["reason"], second["reason"]])
        summary = self.materials.review_summary(record(proposal, None), checks)
        self.assertEqual(summary["unresolved_items"], [1, 2, 3])
        with self.assertRaises(Problem):
            review(dict(proposal, source_checks=[first, dict(first, related=[2, 1])]), self.materials.sources)

    def test_missing_test_needs_real_code_and_cannot_clear_a_missing_policy(self):
        item = {"basis": "observed", "statement": "기본 시간은 100밀리초입니다.", "evidence": [self.code]}
        gap = {"role": "verification_gap", "related": [1], "reason": "경계 검사 결과가 없습니다.",
               "evidence": self.code}
        issue = dict(gap, role="unresolved", reason="프로모션 적용 범위가 불명확합니다.")
        proposal = {"items": [item], "source_checks": [gap, issue]}
        _, checks = review(proposal, self.materials.sources)
        summary = self.materials.review_summary(record(proposal, None), checks)
        self.assertEqual(summary["unresolved_items"], [1])
        self.assertEqual(len(summary["uncited_sources"]), 1)
        for invalid in ([gap, gap], [dict(gap, evidence=self.document)], [dict(gap, related=[2])]):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                review(dict(proposal, source_checks=invalid), self.materials.sources)

    def test_never_truncate_or_send_suspect_reference(self):
        with patch("oneploom.wiki.requirements.MAX_INPUT_BYTES", self.materials.size), self.assertRaises(Problem):
            self.add("code", "next.py", 1, "x")
        entry = SourceEntry("wiki", "note.md", SourceStatus.AVAILABLE, None, 1)
        self.materials.add(entry, Excerpt(1, (Reference("feature", "contract", "secret = test_fixture"),), "x"))
        with self.assertRaises(Problem):
            self.materials.prompt()
