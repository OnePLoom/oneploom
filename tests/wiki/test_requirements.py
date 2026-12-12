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
        self.add("code", "payment/order.py", 1, "amount = 100\n")
        self.add("wiki", "price.md", 12, "# 가격\r\n계약상 90원\r\n")
        self.code = {"source": 1, "line": 1, "quote": "amount = 100"}
        self.document = {"source": 2, "line": 13, "quote": "계약상 90원"}

    def add(self, root, path, first, text):
        entry = SourceEntry(root, path, SourceStatus.AVAILABLE, None, len(text.encode()))
        self.materials.add(entry, Excerpt(first, (), text))

    def test_per_user_rules_and_templates_are_not_sources(self):
        for path in ("AGENTS.md", "sub/AGENTS.override.md", ".agents/skills/format/SKILL.md",
                     ".codex/config.toml", "templates/price.md", ".github/ISSUE_TEMPLATE/bug.yml"):
            self.add("code", path, 1, "PERSONAL_TEMPLATE")
        self.add("wiki", "map.json", 1, "PERSONAL_TEMPLATE")
        self.assertEqual(len(self.materials.sources), 2)
        self.assertNotIn(b"PERSONAL_TEMPLATE", self.materials.prompt())
        self.assertNotIn("amount = 100", repr(self.materials))
        self.assertEqual(self.materials.size, len("amount = 100\n# 가격\r\n계약상 90원\r\n".encode()))

    def test_source_templates_and_workflow_are_still_application_evidence(self):
        for path in ("templates/price.html", ".github/workflows/test.yml", "map.json"):
            self.add("code", path, 1, "application")
        self.assertEqual(len(self.materials.sources), 5)

    def test_review_resolves_each_original_line_and_stores_no_quote(self):
        items = [{"basis": "conflict", "statement": "실제 금액과 약속한 금액이 다릅니다.",
                  "evidence": [self.code, self.document]}]
        proposal = {"items": items, "source_checks": []}
        checked = review(proposal, self.materials.sources)
        items, checks = checked
        self.assertEqual(items[0]["evidence"][1], {"root": "wiki", "path": "price.md", "line": 13})
        self.assertEqual(checks, [])
        saved = record(proposal, None)
        for secret in ("quote", "amount = 100", "계약상 90원"):
            self.assertNotIn(secret, str(saved))
        self.assertEqual(review({"items": saved["items"], "source_checks": []},
                                self.materials.sources, stored=True), checked)

    def test_invalid_grounding_is_never_a_requirement(self):
        valid = {"basis": "observed", "statement": "현재 가격은 100입니다.", "evidence": [self.code]}
        for override in ({"basis": "documented"}, {"basis": "chosen"}, {"basis": "conflict"},
                         {"evidence": [self.document]}, {"evidence": []}, {"extra": "unknown field"},
                         {"evidence": [dict(self.code, source=True)]}, {"evidence": [dict(self.code, line=0)]},
                         {"evidence": [dict(self.code, quote="원화")]}, {"evidence": [dict(self.code, quote=" ")]},
                         {"evidence": [dict(self.code, source=3)]}, {"statement": "token = test_fixture"},
                         {"statement": "erase\x1b[2J"}, {"statement": "C:\\Example\\path"},
                         {"basis": "conflict", "evidence": [self.code, self.code]}):
            with self.subTest(override=override), self.assertRaises(Problem):
                review({"items": [dict(valid, **override)], "source_checks": []}, self.materials.sources)

    def test_blank_part_has_no_line_to_review_or_send(self):
        self.add("code", "payment/empty.py", 1, " \r\n\t\n")
        self.assertEqual(len(self.materials.sources), 2)
        self.assertNotIn(b"empty.py", self.materials.prompt())

    def test_support_needs_a_real_line_reason_and_link_to_the_original_item(self):
        item = {"basis": "observed", "statement": "상품가는 100원입니다.", "evidence": [self.code]}
        note = {"role": "context", "related": [1], "reason": "표시 금액의 단위를 설명합니다.",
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

    def test_unresolved_check_can_identify_a_missing_condition_in_a_cited_source(self):
        item = {"basis": "documented", "statement": "판매가는 90원입니다.", "evidence": [self.document]}
        note = {"role": "unresolved", "related": [1], "reason": "적용 시점이 불명확합니다.",
                "evidence": self.document}
        proposal = {"items": [item], "source_checks": [note]}
        checked = review(proposal, self.materials.sources)
        saved = record(proposal, None)
        self.assertNotIn("quote", str(saved))
        self.assertNotIn("계약상 90원", str(saved))
        stored = {"items": saved["items"], "source_checks": saved["source_checks"]}
        self.assertEqual(review(stored, self.materials.sources, stored=True), checked)
        stored["source_checks"][0]["evidence"]["line"] = 99
        with self.assertRaises(Problem):
            review(stored, self.materials.sources, stored=True)

    def test_never_truncate_or_send_suspect_reference(self):
        with patch("oneploom.wiki.requirements.MAX_INPUT_BYTES", self.materials.size), self.assertRaises(Problem):
            self.add("code", "next.py", 1, "x")
        entry = SourceEntry("wiki", "note.md", SourceStatus.AVAILABLE, None, 1)
        self.materials.add(entry, Excerpt(1, (Reference("feature", "contract", "secret = test_fixture"),), "x"))
        with self.assertRaises(Problem):
            self.materials.prompt()
