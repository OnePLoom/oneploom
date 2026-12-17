"""문서 수는 서로 다른 문서 기준이다. 근거 번호와 출력이 분석 범위를 넓히지 못하게 한다."""

import copy
import unittest

from oneploom.errors import Problem
from oneploom.wiki import detail_changes, detail_review, details, requirements


class DetailsTests(unittest.TestCase):
    def test_deferred_condition_cannot_return_under_a_different_number(self):
        refs = [dict(root="code", path="rules.py", line=n) for n in (1, 2, 3)]
        requirements = [dict(basis="observed", evidence=[refs[0], line]) for line in refs[1:]]
        result = {"items": requirements, "review": {"unresolved_items": []},
                  "feedback": {"draft": {"deferred": [1], "from_user": []}}}
        items = [dict(basis="observed", related=[2], evidence=evidence)
                 for evidence in (refs, [refs[0], refs[2]])]
        document = {"unit": 1, "items": items, "targets": [], "path": None}
        detail_review.compare([document], [], result, pending=False)
        self.assertEqual(items[0]["held_for"], [1])
        self.assertFalse(items[1]["held"])
        result["feedback"]["draft"]["deferred"].clear()
        detail_review.compare([document], [], result, pending=False)
        self.assertFalse(items[0]["held"])

    def test_a_wrong_number_cannot_restore_the_held_branch_without_its_shared_guard(self):
        guard, test, first, second = [dict(root="code", path="flow.py", line=n) for n in range(1, 5)]
        rows = [dict(basis="observed", evidence=[guard, test, branch]) for branch in (first, second)]
        result = {"items": rows, "review": {"unresolved_items": []},
                  "feedback": {"draft": {"deferred": [2], "from_user": []}}}
        items = [dict(basis="observed", related=[1], evidence=evidence)
                 for evidence in ([test, second], [second], [guard, test], [test, first])]
        document = {"unit": 1, "items": items, "targets": [], "path": None}
        detail_review.compare([document], [], result, pending=False)
        self.assertEqual([item["held_for"] for item in items], [[2], [2], [], []])
        result["feedback"]["draft"]["deferred"].clear()
        detail_review.compare([document], [], result, pending=False)
        self.assertFalse(any(item["held"] for item in items))

    def setUp(self):
        self.sources = [{"source": 1, "root": "code", "path": "src/item.py", "text": "limit = 10\n",
                         "first": 1, "references": []},
                        {"source": 2, "root": "code", "path": "src/retry.py", "text": "delay = 5\n",
                         "first": 1, "references": []},
                        {"source": 3, "root": "wiki", "path": "guide.md", "text": "unit: milliseconds\n", "first": 4,
                         "references": [{"role": "contract", "scope": "api", "section": "Timing"},
                                        {"role": "architecture", "scope": "api", "section": "Timing"}]}]
        self.goals = details.targets(self.sources, ["api"], True)
        self.saved = {"items": [{"basis": "observed", "statement": "LOCAL_ONLY",
                                 "evidence": [{"source": 1, "line": 1}]}]}
        self.candidate = {"routes": [
            {"target": n, "reason": "기존 단위와 입력 대조", "status": "needed", "related": [1],
             "sources": [3], "owner": 3, "standalone": False}
            for n in (1, 2)]}
        self.item = {"basis": "documented", "statement": "실행 시간은 밀리초 단위입니다.", "related": [1],
                     "evidence": [{"source": 3, "line": 4, "quote": "milliseconds"}]}

    def test_only_sent_sources_can_support_a_document_or_code_claim(self):
        code, _, wiki = self.sources
        history = dict(code, root="history")
        for sources, excluded in (([code], "documented"), ([history], "documented"), ([wiki], "observed")):
            with self.subTest(root=sources[0]["root"]):
                schema = requirements.evidence_schema(details.DOCUMENT, sources)
                bases = schema["properties"]["items"]["items"]["properties"]["basis"]["enum"]
                self.assertEqual(set(bases), set(requirements.Basis) - {excluded})
        both = requirements.evidence_schema(details.DOCUMENT, [code, wiki])
        self.assertEqual(set(both["properties"]["items"]["items"]["properties"]["basis"]["enum"]),
                         set(requirements.Basis))
        job = details.Job(1, None, [], [code], [])
        item = {"basis": "documented", "statement": "제한은 10입니다.", "related": [],
                "evidence": [{"source": 1, "line": 1, "quote": "limit = 10"}]}
        with self.assertRaisesRegex(Problem, "WIKI 인용"):
            details.check_document({"items": [item]}, job)

    def test_explainer_is_only_a_target_for_an_explicit_document(self):
        self.sources[2]["references"] = [{"role": "explainer", "scope": "api"}]
        core = details.targets(self.sources, ["api"], False)
        self.assertNotIn("explainer", {g["role"] for g in core})
        chosen = details.targets(self.sources, ["api"], True)
        self.assertEqual(chosen, [{"target": 1, "role": "explainer", "scope": "api", "existing": [3]}])
        self.assertIn("독자의 질문", details.route_prompt(chosen, self.sources, self.saved).decode())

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
        self.assertNotIn("milliseconds", str(result))
        expanded, = details.check_document(result, job, stored=True)
        self.assertEqual(expanded["evidence"], [{"root": "wiki", "path": "guide.md", "line": 4}])

    def test_configuration_evidence_stays_with_its_consumer_across_profiles(self):
        self.sources[0].update(path="Api.java", text='@Value("${core.api.min:5000}") long min;')
        for path, text in [
            ("application.yml", "core:\n  api:\n    min: 10000\n  retry: 2"),
            ("application-prod.yml", "core.api.min: ${MINIMUM:15000}"),
            ("application-dev.properties", "core.api.min=1000"),
            ("Settings.java", '@ConfigurationProperties(prefix="core.api")'),
            ("unrelated.properties", "core.retry=8"),
        ]:
            self.sources.append(dict(self.sources[0], source=len(self.sources) + 1, path=path, text=text))
        _, (job,) = details.plan(self.candidate, self.goals, self.sources, self.saved)
        self.assertEqual([s["source"] for s in job.sources], [1, 3, 4, 5, 6, 7])
        self.assertIn("외부 주입", job.prompt(self.saved).decode())
        # 한 단계 대조 후에도 다른 키로 번지거나 선택에서 빠진 자료를 다시 찾지 않는다.
        _, (narrow,) = details.plan(self.candidate, self.goals, self.sources[:3], self.saved)
        self.assertEqual([s["source"] for s in narrow.sources], [1, 3])

    def test_document_cannot_add_another_task_or_reference_an_omitted_source(self):
        _, (job,) = details.plan(self.candidate, self.goals, self.sources, self.saved)
        for modified in ({"target": "other.md"}, {"related": [9]}, {"related": [True]},
                         {"statement": "wrong\nline"}, {"basis": "observed"},
                         {"evidence": [{"source": 2, "line": 1, "quote": "delay"}]},
                         {"evidence": [{"source": 3, "line": 4, "quote": "minutes"}]}):
            with self.subTest(modified=modified), self.assertRaises(Problem):
                details.check_document({"items": [{**self.item, **modified}]}, job)

    def test_roles_without_evidence_or_already_covered_do_not_start_work(self):
        for a, b in (("insufficient", "covered"), ("blocked", "insufficient")):
            for row, status in zip(self.candidate["routes"], (a, b)):
                row.update(status=status, sources=[], related=[])
            coverage, jobs = details.plan(self.candidate, self.goals, self.sources, self.saved)
            self.assertEqual([entry["status"] for entry in coverage], [a, b])
            self.assertEqual(jobs, [])

    def test_missing_observation_needs_an_unambiguous_new_owner_and_independent_code(self):
        rows = [{"basis": "observed", "statement": "음수 요청 시간은 거부한다.",
                 "evidence": [{"root": "code", "path": "rules.py", "line": 2}]}]
        routing = [{"related": [1]}]
        job = {"unit": 1, "path": None, "targets": [{"target": 1, "role": "contract"}], "items": []}
        for docs, held in (([job], {1}), ([job, dict(job, unit=2)], set()),
                           ([dict(job, path="policy.md")], set()),
                           ([dict(job, targets=[{"target": 1, "role": "decision"}])], set()),
                           ([dict(job, items=rows)], set())):
            missing = {1}
            detail_review.recover_observations(docs, routing, rows, missing, held)
            self.assertEqual(missing, {1})
            self.assertEqual(job["items"], [])
        missing = {1}
        detail_review.recover_observations([job], routing, rows, missing, set())
        self.assertFalse(missing)
        self.assertEqual(job["items"][0]["origin"], "requirement_observation")
        self.assertEqual(job["items"][0]["statement"], rows[0]["statement"])

    def test_only_roles_backed_by_the_saved_sentences_are_registered(self):
        routing = {1: {"sources": [1], "related": [1]}, 4: {"sources": [2], "related": [2]}}
        targets = [{"target": 1, "role": "contract"}, {"target": 4, "role": "evidence"}]
        job = {"path": None, "targets": targets, "items": [
            {"held": False, "related": [1], "evidence": [{"root": "code", "path": "src/item.py", "line": 1}]},
            {"held": True, "related": [2], "evidence": [{"root": "code", "path": "src/retry.py", "line": 1}]}]}
        self.assertEqual(detail_changes.supported_targets(job, routing, self.sources), targets[:1])
        job["items"][1]["held"] = False
        self.assertEqual(detail_changes.supported_targets(job, routing, self.sources), targets)

    def test_invalid_owner_source_or_missing_role_cannot_create_work(self):
        for invalid in ({"owner": 1}, {"owner": 0}, {"owner": True}, {"owner": 7},
                        {"sources": [4]}, {"sources": []}, {"sources": [True]}, {"sources": [3, 3]},
                        {"related": [2]}, {"target": 2}, {"target": 9}, {"status": "done"},
                        {"path": "new.md"}, {"reason": "bad\ntext"}):
            response = copy.deepcopy(self.candidate)
            response["routes"][0].update(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                details.plan(response, self.goals, self.sources, self.saved)
