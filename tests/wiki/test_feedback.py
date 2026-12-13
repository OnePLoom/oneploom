"""현재 의견과 사용자가 지정한 시행 조건은 함께 저장하고 원래 후보와 분리한다."""

import unittest

from oneploom.errors import Problem
from oneploom.wiki.feedback import Feedback
from oneploom.wiki.resumption import check_answers


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.items = [{"basis": "unknown", "evidence": []}, {"basis": "observed", "evidence": []}]
        self.blank = Feedback.restore("digest", self.items, 0, None)
        self.current = {"action": "correct", "item": 1, "text": "보관 10일"}
        self.next_rule = {"action": "schedule", "item": 1, "start": "2027-01", "text": "보관 20일"}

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
