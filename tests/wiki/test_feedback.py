"""현재 의견과 사용자가 지정한 시행 조건은 함께 저장하고 원래 후보와 분리한다."""

import unittest

from oneploom.errors import Problem
from oneploom.wiki.feedback import Feedback
from oneploom.wiki.resumption import check_answers, open_items


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.items = [{"basis": "unknown", "evidence": []}, {"basis": "observed", "evidence": []}]
        self.blank = Feedback.restore("digest", self.items, 0, None)
        self.current = {"action": "correct", "item": 1, "text": "보관 10일"}
        self.next_rule = {"action": "schedule", "item": 1, "start": "2027-01", "text": "보관 20일"}

    def test_question_numbers_survive_partial_answers_and_shared_sources(self):
        checks = [{"role": "context", "related": [1]}, {"role": "unresolved", "related": [1, 2]},
                  {"role": "verification_gap", "related": [2]}, {"role": "unresolved", "related": [1]}]
        blank = Feedback.restore("digest", self.items, 0, None, checks=checks)
        self.assertEqual(blank.reference, self.blank.reference)
        pending = blank.apply(self.items, [self.current, self.next_rule], True)
        self.assertEqual(open_items(pending), [1, 2])
        first = {"action": "answer", "item": 1, "question": 1, "text": "달력 일수 기준"}
        partial = pending.apply(self.items, [first], False)
        check_answers(pending, partial)
        self.assertEqual(open_items(partial), [1, 2])
        self.assertEqual(partial, Feedback.restore("digest", self.items, 2, partial.values(), checks=checks))
        self.assertEqual(partial.questions(checks), [
            {"item": 1, "question": 1, "source_check": 2, "answer": "달력 일수 기준"},
            {"item": 2, "question": 1, "source_check": 2, "answer": None},
            {"item": 1, "question": 2, "source_check": 4, "answer": None}])
        final = partial.apply(self.items, [dict(first, question=2, text="마감일 자정까지")], False)
        check_answers(partial, final)
        self.assertEqual(open_items(final), [2])
        self.assertEqual(final.answers[0].scheduled, pending.answers[0].scheduled)
        for changes in ([dict(first, text="달력 기준")], [dict(self.current, text="영구 보관")]):
            with self.subTest(changes=changes), self.assertRaises(Problem):
                check_answers(partial, partial.apply(self.items, changes, False))

    def test_conditions_never_confirm_a_parent_or_change_its_original_evidence(self):
        checks = [{"role": "unresolved", "related": [1]}]
        blank = Feedback.restore("digest", self.items, 0, None, checks=checks)
        reply = {"action": "answer", "item": 1, "question": 1, "text": "수령일 포함"}
        before = blank.apply(self.items, [reply], True)
        self.assertEqual(open_items(before), [1])
        self.assertEqual(before.summary(self.items)["draft"]["pending"], [1])
        self.assertEqual(before, Feedback.restore("digest", self.items, 1, before.values(), checks=checks))
        held = before.apply(self.items, [{"action": "defer", "item": 1}], False)
        finished = held.apply(self.items, [self.current], False)
        self.assertEqual(open_items(finished), [])
        self.assertEqual(finished.answers[0].conditions, ("수령일 포함",))
        for changes in ([reply, reply], [dict(reply, question=2)], [dict(reply, item=2)],
                        [dict(reply, question=True)], [dict(reply, question=0)], [dict(reply, text="")],
                        [dict(reply, text="여러\n줄")], [dict(reply, text=r"C:\Users\example\file")]):
            with self.subTest(changes=changes), self.assertRaises(Problem):
                blank.apply(self.items, changes, False)
        for invalid in ([], ["답", "답"], [False], ["여러\n줄"], [""]):
            altered = before.values()
            altered[0]["conditions"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Feedback.restore("digest", self.items, 1, altered, checks=checks)

    def test_existing_format_round_trips_and_pending_questions_stay_separate(self):
        before = self.blank.apply(self.items, [{"action": "confirm", "item": 2}], False)
        self.assertEqual(before.values(), [{"decision": "pending", "text": None},
                                           {"decision": "confirmed", "text": None}])
        updated = before.apply(self.items, [self.current, self.next_rule], False)
        check_answers(before, updated)
        self.assertEqual(updated, Feedback.restore("digest", self.items, 2, updated.values()))
        self.assertNotEqual(updated.reference, before.apply(self.items, [self.current], False).reference)
        other = before.apply(self.items, [dict(self.next_rule, item=2)], False)
        with self.assertRaises(Problem):
            check_answers(before, other)

    def test_ambiguous_or_invalid_schedule_rejects_the_whole_response(self):
        for changes in ([self.next_rule], [self.current, self.next_rule, self.next_rule],
                        [self.current, dict(self.next_rule, item=2)],
                        [self.current, dict(self.next_rule, text="두 줄\n금지")],
                        [self.current, dict(self.next_rule, text="")],
                        [self.current, dict(self.next_rule, start="2027-02-29")],
                        [self.current, dict(self.next_rule, start="2027-00")],
                        [self.current, dict(self.next_rule, start=True)],
                        [self.current, dict(self.next_rule, start="다음 달")],
                        [self.current, dict(self.next_rule, start="2027-01-01T12:00")],
                        [self.current, {"action": "replace", "item": 1, "text": "관련 없는 문장"}]):
            with self.subTest(changes=changes), self.assertRaises(Problem):
                self.blank.apply(self.items, changes, False)
        self.assertEqual(self.blank.summary(self.items)["draft"]["pending"], [1, 2])

    def test_defer_preserves_the_previous_suggestion_but_does_not_publish_it(self):
        proposed = self.blank.apply(self.items, [self.current, self.next_rule], False)
        held = proposed.apply(self.items, [{"action": "defer", "item": 1}], False)
        self.assertEqual(held, Feedback.restore("digest", self.items, 2, held.values()))
        self.assertEqual(held.summary(self.items)["draft"]["from_user"], [])
        self.assertEqual(held.answers[0].scheduled, proposed.answers[0].scheduled)
        values = held.values()
        values[0]["scheduled"]["start"] = "2027-13"
        with self.assertRaises(ValueError):
            Feedback.restore("digest", self.items, 2, values)
