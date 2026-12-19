"""허용한 본문과 변경안 안에서만 링크의 상대 위치를 대조한다."""

import unittest

from oneploom.wiki.links import unverified_links
from oneploom.wiki.sources import SourceEntry, SourceStatus


class LinkTests(unittest.TestCase):
    def test_relative_paths_and_duplicate_titles_in_the_proposed_documents(self):
        page = ("[상위](../index.md#%EA%B3%B5%ED%86%B5)\n"
                "- [첫 항목](<다른 문서.markdown#steps>)\n"
                "- [다음](./다른%20문서.markdown#steps-1 \"설명\")\n"
                "| [같은 문서](#상세-내용) | [누락](다른%20문서.markdown#steps-2) |\n"
                "## 상세 내용\n")
        edits = {"guide/item.md": [(0, "", page)], "index.md": [(0, "", "# 공통\n")],
                 "guide/다른 문서.markdown": [(0, "", "Steps\n-----\n\n## Steps\n")]}
        self.assertEqual(unverified_links([], edits, ()), [{"path": "guide/item.md", "line": 4, "reason": "heading"}])

    def test_existing_excerpts_use_their_final_lines_without_reading_other_paths(self):
        sources = [{"root": "wiki", "path": "a.md", "first": 4, "text": "[old](gone.md)\r\n"},
                   {"root": "wiki", "path": "a.md", "first": 9, "text": "[항목](b.md) [밖](../other.md)\r\n"},
                   {"root": "code", "path": "other.md", "first": 1, "text": "[참조](missing.md)"}]
        edits = {"a.md": [(3, sources[0]["text"], "설명\r\n[확인](#참고)\r\n## 참고\r\n")]}
        allowed = SourceEntry("wiki", "b.md", SourceStatus.AVAILABLE, None, 4)
        self.assertEqual(unverified_links(sources, edits, [allowed]), [{"path": "a.md", "line": 11, "reason": "path"}])

    def test_wrapped_labels_and_reference_links_point_to_their_use(self):
        text = ("- [긴 이름의\n  항목](group.md#main)\n"
                "  - [설명][Part]\n  - [상세][missing]\n"
                "  - [표기[]](group.md) [[기타](old.md)]\n\n"
                "[part]: group.md#more-info\n[missing]: #removed\n[unused]: skipped.md\n")
        changes = {"index.md": [(0, "", text)], "group.md": [(0, "", "# Main\n## More _info_\n")]}
        self.assertEqual(unverified_links((), changes, ()), [
            {"path": "index.md", "line": 4, "reason": "heading"},
            {"path": "index.md", "line": 5, "reason": "path"}])

    def test_examples_and_remote_urls_do_not_request_local_verification(self):
        text = """---
[예시](file.md)
---
    [예시](file.md)
~~~text
[예시](file.md)
~~~
<!-- [비활성](file.md) -->
`[예시](file.md)` [외부](https://example.invalid/file.md) ![이미지](file.md)
[참조](#없는-제목)
"""
        self.assertEqual(unverified_links([], {"a.md": [(0, "", text)]}, ()),
                         [{"path": "a.md", "line": 10, "reason": "heading"}])

    def test_definitions_follow_their_label_even_when_the_address_is_on_the_next_line(self):
        for line_break in ("\n", "\r\n", "\r"):
            with self.subTest(line_break=line_break):
                text = line_break.join((
                    "[OK][] [Go][details]", "[More Info]", "[Hidden][other]", "",
                    "[ok]:", "  ./a.md", '[details]:', '  <b space.md#gone> "Title"',
                    "[More", "   Info]:", "\tnowhere.md", "[other]:", "  https://example.invalid/help.md",
                    "[unused]:", "  not-linked.md", "[ok]: duplicate.md",
                ))
                changes = {"a.md": [(0, "", text)], "b space.md": [(0, "", "# Seen\n")]}
                self.assertEqual(unverified_links((), changes, ()), [
                    {"path": "a.md", "line": 1, "reason": "heading"},
                    {"path": "a.md", "line": 2, "reason": "path"}])

    def test_quoted_references_and_examples_have_their_own_boundaries(self):
        body = ("- > [See][ref]\n  >\n  > [ref]:\n  >   missing.md\n\n"
                "> > ~~~\n> > [Example](example.md)\n\n[Next](other.md)\n")
        self.assertEqual(unverified_links([], {"a.md": [(0, "", body)]}, ()), [
            {"path": "a.md", "line": 1, "reason": "path"},
            {"path": "a.md", "line": 9, "reason": "path"}])
