"""원문의 줄 번호를 기준으로 지정한 절과 제외할 절을 대조한다."""

import unittest

from oneploom.wiki.mapping import Role
from oneploom.wiki.screening import Finding
from oneploom.wiki.sections import check_sections
from oneploom.wiki.selection import DocumentChoice, Reference


def document(*titles, excluded=(), path="계약.md"):
    refs = tuple(Reference("payment", Role.CONTRACT, title) for title in titles)
    return DocumentChoice(path, refs, frozenset(excluded))


class SectionTests(unittest.TestCase):
    def test_file_entry_has_no_section_claim(self):
        self.assertIsNone(check_sections(document("", path="data.json"), b"{}"))
        result = check_sections(document("승인", path="data.json"), b"{}")
        self.assertEqual(result.finding, Finding.SECTION_FORMAT)

    def test_heading_subtree_and_exact_end_with_bom_and_crlf(self):
        body = "# 서문\r\n  ## 승인 ###\r\n본문\r\n### 하위\r\n금액\r\n## 다른 절\r\n".encode("utf-8-sig")
        result = check_sections(document("승인"), body)
        self.assertEqual(result.ranges, ((2, 5),))
        self.assertEqual(result.count, 1)

    def test_overlapping_roles_and_nested_exclusion(self):
        body = "# 승인\n## 금액\n## 취소\n### 환불\n환불 기준\n## 영수증\n끝".encode()
        result = check_sections(document("승인", "금액", "금액", excluded=("취소", "금액")), body)
        self.assertEqual(result.count, 2)
        self.assertEqual(result.ranges, ((1, 2), (6, 7)))

    def test_common_child_can_be_selected_inside_excluded_section(self):
        body = "# 취소\n## 금액\n### 단위\n## 반환\n# 승인\n결과\n".encode()
        result = check_sections(document("승인", "금액", excluded=("취소",)), body)
        self.assertEqual(result.ranges, ((2, 3), (5, 6)))

    def test_setext_paragraph_and_atx_use_original_lines(self):
        body = "서문\n\n승인\n대기\n===\n\n조건\n---\n본문\n# 다른 절".encode()
        result = check_sections(document("승인 대기", "조건", path="A.Markdown"), body)
        self.assertEqual(result.ranges, ((3, 9),))
        self.assertEqual(result.count, 2)

        single = check_sections(document("조건"), "조건\n-\n본문\n# 끝".encode())
        self.assertEqual(single.ranges, ((1, 3),))

    def test_heading_like_examples_are_never_selected(self):
        for example in ("    # 승인", "\t# 승인", "> # 승인", "#승인", "####### 승인", "## 승인#", "## 승인 중",
                        "---\n# 승인\n---", "<!--\n# 승인\n-->", "<PRE>\n# 승인\n</pre>",
                        "````md\n```\n# 승인\n````", "  ~~~\n```\n# 승인\n~~~~"):
            with self.subTest(example=example):
                body = (example + "\n\n# 승인").encode()
                result = check_sections(document("승인"), body)
                self.assertEqual(result.ranges, ((body.count(b"\n") + 1,) * 2,))

    def test_list_examples_are_not_top_level_and_unclosed_front_rule_does_not_hide_title(self):
        target = document("승인")
        body = "---\n- 예시\n  ## 승인\n\n  다른 줄\n# 승인\n".encode()
        self.assertEqual(check_sections(target, body).ranges, ((6, 6),))

    def test_missing_or_ambiguous_title_returns_no_partial_ranges(self):
        target = document("단위", "승인")
        for body in ("# 단위\n# 보류", "# 단위\n# 승인\n승인\n---", "# 단위\n# 승인\n## 승인\n# 승인"):
            with self.subTest(body=body):
                result = check_sections(target, body.encode())
                self.assertEqual(result.count, 0)
                self.assertEqual(result.ranges, ())
                if "보류" in body:
                    self.assertEqual(result.finding, Finding.SECTION_MISSING)
                else:
                    self.assertEqual(result.finding, Finding.SECTION_DUPLICATE)
                    self.assertEqual(result.candidates, (2, 3))

    def test_missing_exclusion_does_not_expand_selected_parent(self):
        result = check_sections(document("승인", excluded=("취소",)), "# 승인\n## 철회".encode())
        self.assertEqual(result.finding, Finding.SECTION_MISSING)
        self.assertEqual(result.ranges, ())

    def test_file_reference_respects_other_features_even_without_a_named_inclusion(self):
        doc = document("", excluded=("환불",))
        body = "공통\r\n# 환불\r\n금액\r\n## 조건\r\n내용\r\n# 결제\r\n원".encode()
        self.assertEqual(check_sections(doc, body).ranges, ((1, 1), (6, 7)))
        self.assertEqual(check_sections(doc, b"# Other").finding, Finding.SECTION_MISSING)
        self.assertEqual(check_sections(doc, "# 환불\n# 환불".encode()).finding, Finding.SECTION_DUPLICATE)
        for raw in ("# 환불\n제외", "   \n# 환불\n본문"):
            self.assertEqual(check_sections(doc, raw.encode()).finding, Finding.SECTION_EMPTY)

    def test_selecting_another_feature_keeps_the_shared_file_and_unrelated_exclusions(self):
        body = "공통\n# 결제\n승인\n# 환불\n취소\n# 배송\n운임".encode()
        one = document("", "결제", excluded=("환불", "배송"))
        two = document("", "결제", "환불", excluded=("배송",))
        self.assertEqual(check_sections(one, body).ranges, ((1, 3),))
        self.assertEqual(check_sections(two, body).ranges, ((1, 5),))
        self.assertEqual(check_sections(document("", "이동"), body).finding, Finding.SECTION_MISSING)
