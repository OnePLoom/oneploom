"""문서 수는 서로 다른 문서 기준이다. 근거 번호와 출력이 분석 범위를 넓히지 못하게 한다."""

import copy
import unittest

from oneploom.errors import Problem
from oneploom.wiki import details


class DetailsTests(unittest.TestCase):
    def setUp(self):
        self.sources = [{"source": 1, "root": "code", "path": "src/item.py", "text": "price = 10\n",
                         "first": 1, "references": []},
                        {"source": 2, "root": "code", "path": "src/retry.py", "text": "delay = 5\n",
                         "first": 1, "references": []},
                        {"source": 3, "root": "wiki", "path": "guide.md", "text": "unit: KRW\n", "first": 4,
                         "references": [{"role": "contract", "scope": "pay", "section": "Money"},
                                        {"role": "architecture", "scope": "pay", "section": "Money"}]}]
        self.goals = details.targets(self.sources, ["pay"], True)
        self.saved = {"items": [{"basis": "observed", "statement": "LOCAL_ONLY",
                                 "evidence": [{"source": 1, "line": 1}]}]}
        self.candidate = {"routes": [
            {"target": n, "reason": "기존 단위와 입력 대조", "status": "needed", "related": [1],
             "sources": [3], "owner": 3, "standalone": False}
            for n in (1, 2)]}
        self.item = {"basis": "documented", "statement": "결제 단위는 원입니다.", "related": [1],
                     "evidence": [{"source": 3, "line": 4, "quote": "KRW"}]}

    def test_same_owner_uses_one_context_and_only_required_sources(self):
        self.assertEqual(len(self.goals), 2)
        coverage, jobs = details.plan(self.candidate, self.goals, self.sources, self.saved)
        self.assertEqual(len(coverage), 2)
        job, = jobs
        self.assertEqual(job.path, "guide.md")
        self.assertEqual([s["source"] for s in job.sources], [1, 3])
        prompt = job.prompt(self.saved)
        self.assertNotIn(b"delay", prompt)
        self.assertNotIn(b"LOCAL_ONLY", prompt)
        result = details.check_document({"items": [self.item]}, job)
        self.assertNotIn("KRW", str(result))
        expanded, = details.check_document(result, job, stored=True)
        self.assertEqual(expanded["evidence"], [{"root": "wiki", "path": "guide.md", "line": 4}])

    def test_document_cannot_add_another_task_or_reference_an_omitted_source(self):
        _, (job,) = details.plan(self.candidate, self.goals, self.sources, self.saved)
        for modified in ({"target": "other.md"}, {"related": [9]}, {"related": [True]},
                         {"statement": "wrong\nline"}, {"basis": "observed"},
                         {"evidence": [{"source": 2, "line": 1, "quote": "delay"}]},
                         {"evidence": [{"source": 3, "line": 4, "quote": "USD"}]}):
            with self.subTest(modified=modified), self.assertRaises(Problem):
                details.check_document({"items": [{**self.item, **modified}]}, job)

    def test_roles_without_evidence_or_already_covered_do_not_start_work(self):
        for a, b in (("insufficient", "covered"), ("blocked", "insufficient")):
            for row, status in zip(self.candidate["routes"], (a, b)):
                row.update(status=status, sources=[], related=[])
            coverage, jobs = details.plan(self.candidate, self.goals, self.sources, self.saved)
            self.assertEqual([entry["status"] for entry in coverage], [a, b])
            self.assertEqual(jobs, [])

    def test_invalid_owner_source_or_missing_role_cannot_create_work(self):
        for invalid in ({"owner": 1}, {"owner": 0}, {"owner": True}, {"owner": 7},
                        {"sources": [4]}, {"sources": []}, {"sources": [True]}, {"sources": [3, 3]},
                        {"related": [2]}, {"target": 2}, {"target": 9}, {"status": "done"},
                        {"path": "new.md"}, {"reason": "bad\ntext"}):
            response = copy.deepcopy(self.candidate)
            response["routes"][0].update(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                details.plan(response, self.goals, self.sources, self.saved)
