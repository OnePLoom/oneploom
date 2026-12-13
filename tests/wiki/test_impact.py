"""승인된 항목과 연결된 원문 번호만 다시 살펴본다."""

import unittest

from oneploom.wiki.impact import followup


class ImpactTests(unittest.TestCase):
    def test_separate_sections_in_one_file_do_not_share_an_unrelated_reference(self):
        required = {"role": "requirements", "scope": "rules", "section": "기준"}
        contract = {"role": "contract", "scope": "rules", "section": "계약"}
        sources = [{"root": "wiki", "path": "rules.md", "first": n, "references": [ref]}
                   for n, ref in ((1, required), (10, contract))]
        refs = [{"root": "wiki", "path": "rules.md", "line": n} for n in (2, 12)]
        result = {"items": [{"evidence": refs}, {"evidence": refs[1:]}],
                  "review": {"source_checks": [{"role": "context", "related": [3], "evidence": refs[1]}]}}
        links = followup(result, {1, 2}, sources, "rules.md", required)
        self.assertEqual(links["documents"], [{"path": "rules.md", "line": 12,
                                              "items": [1, 2], "references": [contract]}])
        self.assertEqual(links["verification"], [])

    def test_optional_dependency_does_not_become_a_document_to_revise(self):
        ref = {"root": "wiki", "path": "contract.md", "line": 4}
        source = {"root": "wiki", "path": "contract.md", "first": 1, "references": [{"role": "contract"}]}
        check = {"role": "outside_scope", "related": [1], "evidence": ref}
        result = {"items": [{"evidence": []}], "review": {"source_checks": [check]}}
        self.assertFalse(followup(result, {1}, [source], "rules.md", {})["documents"])

    def test_no_map_role_or_check_is_inferred_from_a_filename(self):
        source = {"root": "wiki", "path": "contract.md", "first": 1, "references": []}
        original = {"root": "wiki", "path": "contract.md", "line": 4}
        result = {"items": [{"evidence": [original]}], "review": {"source_checks": []}}
        links = followup(result, {1}, [source], "rules.md", {})
        self.assertEqual(links["documents"], [{"path": "contract.md", "line": 4, "items": [1], "references": []}])
        self.assertEqual(links["verification"], [])

    def test_shared_verification_gap_keeps_its_reason_without_including_the_held_item(self):
        gap = {"role": "verification_gap", "reason": "경계의 실행 근거가 없다.", "related": [1, 2],
               "evidence": {"root": "code", "path": "test_lag.py", "line": 2}}
        result = {"items": [{"evidence": []}, {"evidence": []}], "review": {"source_checks": [gap]}}
        links = followup(result, {2}, [], "rules.md", {})
        self.assertEqual(links["verification"], [{**gap, "related": [2]}])
        self.assertEqual(gap["related"], [1, 2])
