"""문서의 실제 범위와 입력 문장을 보존한 채 보강 가능한 것만 선택한다."""

import unittest
from hashlib import sha256
from types import SimpleNamespace

from oneploom.errors import Problem
from oneploom.wiki.amendments import propose, requirement_target
from oneploom.wiki.mapping import Role
from oneploom.wiki.selection import Choices, DocumentChoice, Reference


class AmendmentTests(unittest.TestCase):
    def setUp(self):
        self.ref = Reference("primary", Role.REQUIREMENTS, "실행")
        self.doc = DocumentChoice("기준.md", (self.ref,), frozenset({"보존"}))
        self.result = {
            "items": [{"basis": "unknown", "evidence": [{"root": "code"}], "statement": "시간 미확인"}],
            "feedback": {"answers": [{"decision": "corrected", "item": 1, "text": "1,000밀리초 이상 허용"}],
                         "draft": {"pending": [], "deferred": [], "compare": []}},
            "review": {"unresolved_items": []},
        }
        self.head = b"\xef\xbb\xbf" + "# 실행\r\n조건입니다.\r\n".encode()
        self.tail = "## 참고\r\n기존 메모\r\n# 보존\r\n별도 정책".encode()

    def test_keeps_original_encoding_nested_headings_and_other_sections(self):
        proposal = propose(self.result, self.doc, self.ref, self.head + self.tail, {})
        self.assertEqual(proposal.content, self.head + "\r\n- **기대 동작** 1,000밀리초 이상 허용\r\n\r\n".encode() + self.tail)
        self.assertEqual(propose(self.result, self.doc, self.ref, proposal.content, {}).reused, (1,))

    def test_user_text_cannot_add_a_link_html_or_image(self):
        self.result["feedback"]["answers"][0]["text"] = "![표](img) <img src=x>"
        content = propose(self.result, self.doc, self.ref, self.head + self.tail, {}).content
        self.assertNotIn(b"![", content)
        self.assertNotIn(b"<img", content)

    def test_conflict_with_an_existing_policy_or_changed_answer_needs_comparison(self):
        current = self.head + self.tail
        for basis in ("conflict", "documented"):
            self.result["items"][0].update(basis=basis, evidence=[{"root": "wiki"}])
            proposal = propose(self.result, self.doc, self.ref, current, {})
            self.assertEqual((proposal.compared, proposal.content), ((1,), current))
        self.result["items"][0].update(basis="observed")
        self.assertEqual(propose(self.result, self.doc, self.ref, current, {"1": "old"}).compared, (1,))

    def test_unresolved_or_postponed_claim_does_not_become_a_policy(self):
        current = self.head + self.tail
        self.result["review"]["unresolved_items"] = [1]
        self.assertEqual(propose(self.result, self.doc, self.ref, current, {}).content, current)
        self.result["review"]["unresolved_items"] = []
        self.result["feedback"]["draft"]["deferred"] = [1]
        self.assertEqual(propose(self.result, self.doc, self.ref, current, {}).held, (1,))

    def test_existing_policy_is_not_copied_when_only_a_condition_is_new(self):
        self.result["items"][0].update(basis="documented", statement="수령일부터 7일", evidence=[{"root": "wiki"}])
        answer = self.result["feedback"]["answers"][0]
        answer.update(decision="confirmed", text=None, conditions=["검증한 파일만 가능"])
        current = self.head + "수령일부터 7일\r\n".encode() + self.tail
        proposal = propose(self.result, self.doc, self.ref, current, {})
        self.assertEqual(proposal.content.count("수령일부터 7일".encode()), 1)
        self.assertEqual(proposal.content.count("검증한 파일만 가능".encode()), 1)
        saved = {"1": proposal.changes[0]["fingerprint"]}
        answer["conditions"] = ["경고가 있는 파일도 가능"]
        changed = propose(self.result, self.doc, self.ref, proposal.content, saved)
        self.assertEqual((changed.compared, changed.content), ((1,), proposal.content))

    def test_conditions_are_literal_and_do_not_merge_into_the_scheduled_period(self):
        answer = self.result["feedback"]["answers"][0]
        answer.update(conditions=["수령일 포함 [기준](doc)", "수령일 포함 [기준](doc)"],
                      scheduled={"start": "2027-01", "text": "2,000밀리초 이상 허용"})
        result = propose(self.result, self.doc, self.ref, self.head + self.tail, {})
        text = result.changes[0]["markdown"]
        self.assertIn("2027-01 시행 전 기준 · 1,000밀리초 이상 허용 / 2027-01부터 2,000밀리초 이상 허용", text)
        self.assertIn(r"\[기준\]", text)
        self.assertEqual(text.count("수령일 포함"), 1)

    def test_replacement_is_limited_to_a_unique_plain_sentence_at_the_original_position(self):
        answer = self.result["feedback"]["answers"][0]
        sentence = "보존은 7일 이내다."
        answer.update(replaces=sha256(sentence.encode()).hexdigest(), text="보존은 14일 이내다")
        ref = {"root": "wiki", "path": self.doc.path, "line": 2}
        self.result["items"][0].update(basis="documented", evidence=[ref])
        tail = "\n# 보존\n다른 범위\n"
        original = "# 실행\n" + sentence + " 처리 중에는 취소할 수 없다." + tail
        source = {**ref, "first": 1, "text": original}
        change = propose(self.result, self.doc, self.ref, original.encode(), {}, sources=[source])
        self.assertEqual(change.content, original.replace("7일", "14일").encode())
        for body, line, different_source in [
            ("# 실행\n" + sentence + " " + sentence + tail, 2, False),
            ("# 실행\n" + sentence + tail, 1, False),
            ("# 실행\n```text\n" + sentence + "\n```" + tail, 3, False),
            ("# 실행\n" + sentence + "\n===" + tail, 2, False),
            ("# 실행\n# 보존\n" + sentence, 3, False),
            ("# 실행\n**" + sentence + "**" + tail, 2, False),
            ("# 실행\n" + sentence + tail, 2, True),
        ]:
            with self.subTest(body=body, line=line):
                ref["line"] = line
                basis = original if different_source else body
                plan = propose(self.result, self.doc, self.ref, body.encode(), {}, sources=[dict(source, text=basis)])
                self.assertEqual((plan.content, plan.compared), (body.encode(), (1,)))

    def test_schedule_for_confirmed_document_keeps_its_existing_rule(self):
        self.result["items"][0].update(basis="documented", statement="기존 조건입니다.")
        self.result["feedback"]["answers"][0].update(decision="confirmed", text=None,
                                                      scheduled={"start": "2027-01", "text": "변경된 조건입니다."})
        current = self.head + self.tail
        plan = propose(self.result, self.doc, self.ref, current, {})
        self.assertIn("2027-01부터 변경된 조건입니다.", plan.content.decode())
        self.assertEqual(plan.content.count("기존 조건입니다.".encode()), 0)
        self.assertTrue(plan.content.startswith(self.head))
        self.assertEqual(propose(self.result, self.doc, self.ref, plan.content, {}).reused, (1,))

    def test_common_or_ambiguous_target_cannot_silently_receive_a_feature_change(self):
        scope = SimpleNamespace(features=("primary",), documents=())
        common = DocumentChoice("README.md", (Reference("common", Role.REQUIREMENTS, ""),), frozenset())
        other = DocumentChoice("additional.md", (self.ref,), frozenset())
        for documents in ((common,), (other, self.doc)):
            with self.assertRaises(Problem):
                requirement_target(Choices((), documents, (), 0, ()), scope)
        self.assertEqual(requirement_target(Choices((), (common, self.doc), (), 0, ()), scope), (self.doc, self.ref))

    def test_only_registered_feature_is_not_the_target_for_the_whole_project(self):
        scope = SimpleNamespace(features=(), documents=())
        choices = Choices(("primary",), (self.doc,), (), 0, ())
        with self.assertRaises(Problem):
            requirement_target(choices, scope)
        scope.documents = (self.doc.path,)
        self.assertEqual(requirement_target(choices, scope), (self.doc, self.ref))
        scope.documents = ()
        common = Reference("common", Role.REQUIREMENTS, "")
        project = DocumentChoice("REQUIREMENTS.md", (common,))
        self.assertEqual(requirement_target(Choices((), (project,), (), 0, ()), scope), (project, common))

    def test_unfinished_block_document_is_not_a_safe_insertion_point(self):
        ref = Reference("common", Role.REQUIREMENTS, "")
        doc = DocumentChoice("rules.md", (ref,), frozenset())
        for text in ("# Terms\n~~~text\nopen", "# Terms\n<!-- hidden", "# A\n100\n# B\n200"):
            with self.subTest(text=text), self.assertRaises(Problem):
                propose(self.result, doc, ref, text.encode(), {})
