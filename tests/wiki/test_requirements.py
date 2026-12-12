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
        proposal = {"items": items}
        checked = review(proposal, self.materials.sources)
        self.assertEqual(checked[0]["evidence"][1], {"root": "wiki", "path": "price.md", "line": 13})
        saved = record(proposal, None)
        for secret in ("quote", "amount = 100", "계약상 90원"):
            self.assertNotIn(secret, str(saved))
        self.assertEqual(review({"items": saved["items"]}, self.materials.sources, stored=True), checked)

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
                review({"items": [dict(valid, **override)]}, self.materials.sources)

    def test_never_truncate_or_send_suspect_reference(self):
        with patch("oneploom.wiki.requirements.MAX_INPUT_BYTES", self.materials.size), self.assertRaises(Problem):
            self.add("code", "next.py", 1, "x")
        entry = SourceEntry("wiki", "note.md", SourceStatus.AVAILABLE, None, 1)
        self.materials.add(entry, Excerpt(1, (Reference("feature", "contract", "secret = test_fixture"),), "x"))
        with self.assertRaises(Problem):
            self.materials.prompt()
