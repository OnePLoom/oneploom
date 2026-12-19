import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki import manuscript
from oneploom.wiki.requirements import Materials
from oneploom.wiki.sections import Excerpt
from oneploom.wiki.sources import SourceEntry, SourceStatus


class RequirementsTests(unittest.TestCase):
    def setUp(self):
        self.materials = Materials()
        self.add("code", "primary/rules.py", 1, "period = 100\n")
        self.add("wiki", "limit.md", 12, "# 시간\r\n계약상 90밀리초\r\n")

    def add(self, root, path, first, text):
        entry = SourceEntry(root, path, SourceStatus.AVAILABLE, None, len(text.encode()))
        self.materials.add(entry, Excerpt(first, (), text))

    def test_per_user_rules_and_templates_are_not_sources(self):
        for path in ("AGENTS.md", "sub/AGENTS.override.md", ".agents/skills/format/SKILL.md",
                     ".codex/config.toml", "templates/limit.md", ".github/ISSUE_TEMPLATE/bug.yml",
                     "OnepLoom/followup.py"):
            self.add("code", path, 1, "PERSONAL_TEMPLATE")
        self.add("wiki", "map.json", 1, "PERSONAL_TEMPLATE")
        self.assertEqual(len(self.materials.sources), 2)
        self.assertNotIn(b"PERSONAL_TEMPLATE", next(manuscript.requests([self.materials.sources], {})).prompt())
        self.assertNotIn("period = 100", repr(self.materials))
        self.assertEqual(self.materials.size, len("period = 100\n# 시간\r\n계약상 90밀리초\r\n".encode()))

    def test_source_templates_and_workflow_are_still_application_evidence(self):
        for path in ("templates/limit.html", ".github/workflows/test.yml", "map.json", "src/oneploom/followup.py"):
            self.add("code", path, 1, "application")
        self.assertEqual(len(self.materials.sources), 6)

    def test_blank_excerpt_never_leaves_the_selected_scope(self):
        self.add("code", "empty.py", 6, " \r\n")
        self.assertEqual(len(self.materials.sources), 2)
        self.assertEqual(list(self.materials.source_ranges())[1]["last"], 13)

    def test_no_truncation_to_fit_size_limits(self):
        with patch("oneploom.wiki.requirements.MAX_INPUT_BYTES", self.materials.size), self.assertRaises(Problem):
            self.add("code", "next.py", 1, "x")
        with patch("oneploom.wiki.batches.PROMPT_BYTES", 10), self.assertRaises(Problem):
            next(manuscript.requests([self.materials.sources], {})).prompt()

    def test_boundaries_are_checked_without_turning_sentences_into_rules(self):
        for source, line in ((0, 1), (1, 2), (True, 1), (2, 11), (2, 14)):
            with self.subTest(source=source, line=line), self.assertRaises(Problem):
                manuscript.validate({"source": source, "line": line}, manuscript.LOCATION, self.materials.sources)
        manuscript.validate({"source": 2, "line": 13}, manuscript.LOCATION, self.materials.sources)

    def test_rejects_unsupported_fields_invalid_bytes_and_sensitive_data(self):
        good = {"findings": "기존 정책을 참조했습니다.", "evidence": []}
        for bad in (dict(good, path="unknown"), dict(good, findings="x\x00x"),
                    dict(good, findings="contact@example.invalid"), dict(good, findings="/home/example/file"),
                    dict(good, findings="secret = test_fixture"), dict(good, findings=" ")):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                manuscript.validate(bad, manuscript.REPORT, self.materials.sources)
