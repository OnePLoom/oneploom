"""여러 근거를 넘겨 최종 원고를 받은 뒤 실제 저장과 다음 대화를 확인한다."""

from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.wiki import completion, manuscript
from oneploom.wiki.resumption import ReviewScope
from tests.commands.requirements_fixture import RequirementsFixture


def page(text):
    return {"source": 2, "role": "requirements", "scope": "primary", "parent": "", "markdown": text, "detail_roles": [],
            "evidence": [{"source": 1, "line": 1}]}


def edition(text):
    return {"pages": [page(text)], "questions": ["추가 조건의 적용 시점은 언제인가요?", "다른 조건도 적용하나요?"],
            "review": "기본 조건과 독립된 예외를 대조했습니다.", "outside": [], "remaining": [],
            "review_evidence": [], "limitations": []}


class ExchangeTests(unittest.TestCase):
    def test_only_numbered_lines_actually_supplied_can_be_cited(self):
        parts = [{"source": 8, "first": 4, "text": "start\r\n  \r\nend\r"},
                 {"source": 8, "first": 20, "text": "later"}]
        for line in (4, 6, 20, 3, 5, 7, 19, 21):
            with self.subTest(line=line):
                report = {"evidence": [{"source": 8, "line": line}], "findings": "내용을 확인했습니다."}
                if line in (4, 6, 20):
                    manuscript.validate(report, manuscript.REPORT, parts)
                else:
                    with self.assertRaises(Problem):
                        manuscript.validate(report, manuscript.REPORT, parts)

    def test_shared_requirements_cover_the_route_but_not_unresolved_conditions(self):
        sources = [{"source": 1, "root": "wiki", "references": [{"role": "contract", "scope": "primary"}]},
                   {"source": 2, "root": "wiki", "references": [{"role": "requirements", "scope": "common"}]}]
        # 최초 분석 때는 계약만 있었고, 공통 요구사항은 첫 저장에서 추가했다.
        originals = sources[:1]
        data = dict(edition("# Scope"), pages=[], review_evidence=[{"source": 1, "line": 1}])
        for features, absent in (((), ["common"]), (("primary",), ["primary"])):
            scope = ReviewScope("a" * 64, (".",), (), (), features, (), None)
            facts = completion.coverage(data, originals, sources, scope, True, None)
            self.assertEqual(facts["missing_requirements"], [])
            self.assertEqual(facts["uncited"], [])
            result = completion.outcome({"manuscript": data}, facts, phase="unchanged")
            self.assertEqual(result["status"], "needs_review")
            initial = completion.coverage(data, originals, originals, scope, True, None)
            self.assertEqual(initial["missing_requirements"], absent)

    def test_storage_cannot_overrule_incomplete_work_or_missing_requirements(self):
        scope = ReviewScope("a" * 64, (".",), (), (), (), (), None)
        data = dict(edition("# Scope"), questions=[], pages=[dict(page("# Scope"), source=0, scope="common")])
        facts = completion.coverage(data, [], [], scope, True, None)
        def status(**kw):
            return completion.outcome({"manuscript": data, **kw}, facts, phase="applied")["status"]

        self.assertEqual(status(), "complete")
        self.assertEqual(status(note_pending=True), "incomplete")
        self.assertEqual(status(decision_review=True), "needs_review")
        self.assertEqual(status(excluded_notes=[{}]), "limited")
        data["limitations"] = ["적용 시기를 확인할 수 없습니다."]
        self.assertEqual(status(), "limited")
        data["questions"] = ["적용 시기를 정할까요?"]
        self.assertEqual(status(), "needs_review")
        data["remaining"] = ["검토하지 않은 부분이 있습니다."]
        self.assertEqual(status(), "incomplete")
        data = dict(data, pages=[], limitations=[], questions=[], remaining=[],
                    review_evidence=[{"source": 1, "line": 2}])
        facts = completion.coverage(data, [], [], scope, True, None)
        self.assertEqual(facts["missing_requirements"], ["common"])
        self.assertEqual(status(), "needs_review")

    def test_late_group_that_cannot_fit_is_reported_before_first_request(self):
        groups = [[{"root": "code", "source": n, "text": "x" * size, "first": 1}]
                  for n, size in ((1, 10), (2, 95 * 1024))]
        limits = {"features": ["a" * (68 * 1024)]}
        with self.assertRaises(Problem) as error:
            next(manuscript.requests(groups, limits))
        self.assertEqual(error.exception.reason, "split_required")

    def test_wiki_alone_exceeds_the_limit_before_sending_any_source(self):
        groups = [[{"root": "wiki", "source": n, "text": "x" * (85 * 1024), "first": 1}] for n in (1, 2)]
        with self.assertRaises(Problem) as error:
            next(manuscript.requests(groups, {}))
        self.assertEqual(error.exception.reason, "split_required")
        self.assertIn("--document", str(error.exception))
        self.assertEqual(next(manuscript.requests(groups[:1], {})).sources, groups[0])

    def test_review_sees_all_analysts_and_actual_draft(self):
        groups = [[{"source": n, "first": 1, "root": "code", "text": f"source{n}"}] for n in (1, 2)]
        pipeline = manuscript.requests(groups, {})
        next(pipeline)
        for i in (1, 2):
            writer = pipeline.send({"findings": f"report{i}", "evidence": [{"source": i, "line": 1}]})
        review = pipeline.send(edition("wrong"))
        for request in (writer, review):
            for value in (b"report1", b"report2", b"source1", b"source2"):
                self.assertIn(value, request.prompt())
        self.assertIn(b"wrong", review.prompt())
        with self.assertRaises(StopIteration) as stop:
            pipeline.send(edition("right"))
        self.assertEqual(stop.exception.value, edition("right"))

    def test_review_keeps_related_lines_from_previous_group_without_adding_requests(self):
        groups = [[{"source": 1, "first": 1, "root": "code", "text": "a\nb\nc\nprivate_to_analyst\n"}],
                  [{"source": 2, "first": 1, "root": "code", "text": "d\n"}]]
        first = {"findings": "a" * 88000, "evidence": [{"source": 1, "line": n} for n in (1, 2, 3)]}
        last = {"findings": "d" * 88000, "evidence": [{"source": 2, "line": 1}]}
        exchange = manuscript.requests(groups, {})
        next(exchange)
        exchange.send(first)
        request = exchange.send(last)
        draft = edition("# 조건 세 가지")
        for index, i in enumerate((1, 2, 1, 2)):
            self.assertEqual(request.context["window"], {"first": i, "last": i, "total": 2})
            sources = request.sources
            self.assertEqual([(s["first"], s["text"].strip()) for s in sources if s["source"] == 1],
                             [(1, "a"), (2, "b"), (3, "c")])
            self.assertNotIn(b"private_to_analyst", request.prompt())
            if index == 3:
                break
            request = exchange.send(draft)
        with self.assertRaises(StopIteration):
            exchange.send(draft)

    def test_rejects_foreign_evidence_and_unusable_result(self):
        for text in ("", "unchanged"):
            with self.subTest(text=text), self.assertRaises(Problem):
                manuscript.validate(edition(text), manuscript.MANUSCRIPT, [])


@unittest.skipUnless(os.name == "nt", "실제 Windows WIKI와 검토 기록")
class PublicationTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.document.write_bytes(b"# Api\n<!-- Example -->\n# Extra\nEXCLUDED_SECOND\n")
        self.final = edition("# Api\n<!-- Example -->\n- **RULE** 정상\n")
        self.send.side_effect = [
            ({"findings": "분석자가 찾은 조건", "evidence": [{"source": 1, "line": 1}]}, {"input_tokens": 30}),
            (edition("# Api\n잘못 작성한 조건\n"), {"input_tokens": 45}),
            (self.final, {"input_tokens": 65})]

    def start(self):
        consent = self.query()
        self.assertIn("초안", consent["conditions"])
        self.send.assert_not_called()
        result = self.query("--approve-analysis", consent["analysis_ref"], code=0)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(result["manuscript"], self.final)
        self.assertEqual(result["usage"]["input_tokens"], 140)
        self.assertNotIn(b"EXCLUDED_SECOND", self.send.call_args.args[-1])
        self.assertIn("잘못 작성한 조건".encode(), self.send.call_args.args[-1])
        self.args = self.args[:3]
        return result

    def apply(self, plan, code=0):
        return self.query("--draft", "1", "--apply", "--input", "-", code=code,
                          body=json.dumps({"plan_ref": plan["plan_ref"], "decision": "approved",
                                           "evidence": {"channel": "agent", "response": "y"}}))

    def test_approve_reopen_correct_and_resume_again(self):
        result = self.start()
        draft = self.query("--draft", "1", code=0)
        self.assertEqual(self.apply(draft)["status"], "applied")
        self.assertEqual(self.document.read_bytes(), self.final["pages"][0]["markdown"].encode() +
                         b"# Extra\nEXCLUDED_SECOND\n")
        prior = self.query("--resume", "1", code=0)
        self.assertEqual(result["review_ref"], prior["review_ref"])
        correction = deepcopy(self.final)
        correction["pages"][0]["markdown"] = "# Api\n<!-- Example -->\n- **RULE** 개정일부터 적용합니다.\n"
        correction["questions"].pop(0)
        body = json.dumps({"review_ref": prior["review_ref"], "manuscript": correction})
        self.query("--resume", "1", "--input", "-", body=body, code=0)
        self.query("--resume", "1", "--input", "-", body=body, code=3)
        self.apply(self.query("--draft", "1", code=0))
        self.assertEqual(self.document.read_bytes(), correction["pages"][0]["markdown"].encode() +
                         b"# Extra\nEXCLUDED_SECOND\n")
        self.assertEqual(self.query("--resume", "1", code=0)["manuscript"], correction)
        self.assertEqual(self.send.call_count, 3)

    def test_missing_review_payload_keeps_the_manuscript_and_explains_how_to_reply(self):
        result = self.start()
        before = self.document.read_bytes()
        for invalid in ("", '{"answer":"DO_NOT_ECHO"}', "null"):
            error = self.query("--resume", "1", "--input", "-", body=invalid, code=3)
            self.assertEqual(error["reason"], "invalid_review_input")
            self.assertNotIn("DO_NOT_ECHO", str(error))
        prior = self.query("--resume", "1", code=0)
        self.assertIn("--resume 1 --json --input -", prior["edit_instructions"])
        self.assertEqual(prior["review_ref"], result["review_ref"])
        self.assertEqual(prior["manuscript"], self.final)
        self.assertEqual(self.document.read_bytes(), before)
        self.assertEqual(self.send.call_count, 3)

    def test_ascii_pipeline_cannot_replace_a_review_before_utf8_retry(self):
        initial = self.start()
        before = self.document.read_bytes()
        updated = deepcopy(self.final)
        updated["questions"] = ["어느 경우인가요? ???", "変更点は？"]
        payload = json.dumps({"review_ref": initial["review_ref"], "manuscript": updated}, ensure_ascii=False)
        damaged = payload.encode("ascii", "replace").decode("ascii")
        self.assertNotEqual(json.loads(damaged)["manuscript"], updated)
        error = self.query("--resume", "1", "--input", "-", body=damaged, code=3)
        self.assertEqual(error["reason"], "invalid_review_encoding")
        self.assertIn("$OutputEncoding", error["message"])
        prior = self.query("--review", "1", code=0)
        self.assertEqual(prior["review_ref"], initial["review_ref"])
        self.assertEqual(prior["manuscript"], self.final)
        self.query("--resume", "1", "--input", "-", body=payload, code=0)
        self.assertEqual(self.query("--review", "1", code=0)["manuscript"], updated)
        self.assertEqual(self.document.read_bytes(), before)
        self.assertEqual(self.send.call_count, 3)

    def test_unchanged_submission_keeps_questions_revision_and_approval_reference(self):
        initial = self.start()
        before = self.document.read_bytes()
        edited = deepcopy(self.final)
        edited["questions"].pop()
        prior = initial
        for revision in (0, 1):
            with self.subTest(revision=revision):
                plan = self.query("--draft", "1", code=0)
                with patch("oneploom.wiki.analysis_store.AnalysisStore.save_feedback") as write:
                    same = self.correct(prior, prior["manuscript"], mode="--resume")
                    write.assert_not_called()
                self.assertFalse(same["review_saved"])
                self.assertEqual(same["revision"], revision)
                reopened = self.query("--resume", "1", code=0)
                self.assertEqual(reopened["manuscript"], prior["manuscript"])
                self.assertEqual(reopened["review_ref"], prior["review_ref"])
                self.assertEqual(self.query("--draft", "1", code=0)["plan_ref"], plan["plan_ref"])
                if revision == 0:
                    prior = self.correct(reopened, edited)
                    self.assertTrue(prior["review_saved"])
        self.assertEqual(self.correct(initial, edited, code=3)["reason"], "review_changed")
        self.assertEqual(self.document.read_bytes(), before)
        self.assertEqual(self.send.call_count, 3)

    def test_user_edit_after_preview_cancels_approval(self):
        self.start()
        draft = self.query("--draft", "1", code=0)
        updated = self.document.read_bytes() + b"manual\n"
        self.document.write_bytes(updated)
        self.apply(draft, 3)
        self.assertEqual(self.document.read_bytes(), updated)

    def test_cannot_write_code_with_a_review_answer(self):
        original = self.code.read_bytes()
        result = self.start()
        change = deepcopy(self.final)
        change["pages"][0]["source"] = 1
        self.query("--resume", "1", "--input", "-", code=3,
                   body=json.dumps({"review_ref": result["review_ref"], "manuscript": change}))
        self.assertEqual(self.code.read_bytes(), original)
        self.assertEqual(self.query("--resume", "1", code=0)["manuscript"], self.final)
