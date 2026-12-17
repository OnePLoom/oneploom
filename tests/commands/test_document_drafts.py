"""같은 명령으로 검토한 문서와 연결을 승인하고 중단된 파일부터 이어간다."""

from dataclasses import replace
import json
import os
import unittest
from unittest.mock import patch

from oneploom.installation import editing
from oneploom.wiki import details
from oneploom.wiki.mapping import locate_documents
from tests.commands.requirements_fixture import RequirementsFixture
from tests.test_cli import Terminal


@unittest.skipUnless(os.name == "nt", "Windows WIKI 문서 저장")
class DocumentDraftTests(RequirementsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.args.remove("--requirements")
        self.send.side_effect = self.respond
        self.contract = self.wiki / "contracts/primary.md"
        self.design = self.wiki / "features/primary.md"
        self.changes = ["처리기는 설정에서 제한 시간을 읽는다.", "시간은 정수다."]
        self.extra = []

    def respond(self, *args):
        schema, prompt = args[-2:]
        if "source_checks" in schema["properties"]:
            return self.candidate, {}
        if schema == details.ROUTING:
            routes = []
            for goal in json.loads(prompt[prompt.index(b'{"targets":'):])["targets"]:
                wanted = goal["role"] in ("architecture", "contract")
                routes.append({"target": goal["target"], "status": "needed" if wanted else "insufficient",
                               "sources": [1], "related": [1], "reason": "구현을 대조합니다.",
                               "owner": next(iter(goal["existing"]), 0), "standalone": goal["role"] == "contract"})
            return {"routes": routes}, {}
        self.assert_document_request(schema, prompt)
        kind = int(b'"role":"contract"' in prompt.split(b'"requirements"')[0])
        item = {**self.candidate["items"][0], "statement": self.changes[kind], "related": [1]}
        return {"items": [item, *self.extra]}, {}

    def prepare(self, *, confirm=True):
        result = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.number = str(result["record"]["id"])
        self.args = self.args[:3]
        if confirm:
            self.query("--review", self.number, "--edit", terminal=Terminal("확인 1\n저장\n"), code=0)
        self.args += ["--draft", self.number]
        self.send.side_effect = AssertionError("no AI during draft or application")
        return self.query(code=0)

    def apply(self, plan, *, code=0, resume=False):
        decision = {"plan_ref": plan["plan_ref"], "decision": "continue" if resume else "approved"}
        if not resume:
            decision["evidence"] = {"channel": "agent", "response": "y"}
        return self.query("--apply", "--input", "-", body=json.dumps(decision), code=code)

    def test_external_call_is_reported_without_adding_a_document_or_an_extra_analysis(self):
        self.code.write_bytes(b"limit = 100\nsave(limit)\n")
        other = self.root / "storage.py"
        other.write_text("EXCLUDED_STORAGE")
        reason = "저장 요청 이후의 내부 정규화 규칙은 확인하지 않았습니다."
        self.candidate["source_checks"] = [{"role": "outside_scope", "related": [1], "reason": reason,
                                            "evidence": {"source": 1, "line": 2, "quote": "save(limit)"}}]
        plan = self.prepare()
        self.assertEqual(plan["outside_scope"], {"count": 1, "review": "oneploom reconstruct --review 1"})
        self.assertEqual(len(plan["documents"]), 2)
        self.assertNotIn(reason, str(plan))
        self.assertEqual(self.apply(plan)["outside_scope"], plan["outside_scope"])
        self.args = self.args[:3] + ["--review", self.number]
        review = self.query(code=0)
        self.assertFalse(review["review"]["unresolved_items"])
        self.assertFalse(review["can_resume"])
        screen = self.query(terminal=Terminal(""), code=0)
        self.assertEqual(screen.count(reason), 1)
        self.assertIn("code/primary/rules.py:2", screen)
        self.assertIn("답변은 필요하지 않습니다", screen)
        self.assertIn("--scope", screen)
        for path in self.wiki.rglob("*.md"):
            self.assertNotIn(reason, path.read_text(encoding="utf8"))
        self.assertEqual(other.read_text(), "EXCLUDED_STORAGE")
        self.assertEqual(self.send.call_count, 4)
        for request in self.send.call_args_list:
            self.assertNotIn(b"EXCLUDED_STORAGE", request.args[-1])

    def test_one_document_cannot_cover_a_missing_link_in_another(self):
        def missing(*args):
            response, usage = self.respond(*args)
            if args[-2]["properties"].keys() == details.DOCUMENT["properties"].keys() and b'"role":"contract"' in args[-1]:
                response["items"][0]["related"] = []
            return response, usage

        self.send.side_effect = missing
        plan = self.prepare()
        self.assertFalse(plan["unlinked"])
        comparison = {"missing_links": [{"unit": 2, "requirements": [1]}], "conflicts": []}
        self.assertEqual(plan["comparison"], comparison)
        first = self.query(terminal=Terminal(""), code=0)
        self.assertIn("상세 문서 2", first)
        self.assertIn("연결 미확인", first)
        self.assertIn("--review 1", first)
        self.assertEqual(self.apply(plan)["comparison"], comparison)
        self.args = self.args[:3] + ["--review", self.number]
        summary = self.query(code=0)["details"]
        self.assertEqual(summary["comparison"], comparison)
        self.assertEqual(summary["run_usage"]["requests"], 0)
        self.assertEqual(self.send.call_count, 4)
        self.assertNotIn("연결 미확인", self.contract.read_text(encoding="utf8"))

    def test_new_detail_conflict_holds_only_the_linked_claim_across_documents(self):
        self.code.write_bytes(b"display_limit = 100\nactual_limit = 200\nretries = 2\n")
        before = self.document.read_bytes(), self.code.read_bytes()

        def conflicting(*args):
            response, usage = self.respond(*args)
            if args[-2]["properties"].keys() == details.DOCUMENT["properties"].keys():
                if b'"role":"contract"' in args[-1]:
                    response["items"] = [{"statement": "표시 시간 100밀리초와 실제 시간 200밀리초가 다르다.",
                                          "basis": "conflict", "related": [1], "evidence": [
                                              {"source": 1, "line": 1, "quote": "100"},
                                              {"source": 1, "line": 2, "quote": "200"}]}]
                else:
                    response["items"].append({"statement": "재시도는 두 번이다.", "basis": "observed",
                                              "evidence": [{"source": 1, "line": 3, "quote": "2"}],
                                              "related": []})
            return response, usage

        self.send.side_effect = conflicting
        plan = self.prepare()
        self.assertEqual(plan["documents"][0]["held"], [{"item": 1, "related": [1]}])
        self.assertEqual(plan["requirements"]["held"], [1])
        self.assertEqual(plan["comparison"]["conflicts"], [{"unit": 2, "item": 1, "related": [1]}])
        saved = self.apply(plan)
        self.assertEqual(saved["comparison"], plan["comparison"])
        self.assertEqual(before, (self.document.read_bytes(), self.code.read_bytes()))
        self.assertFalse(self.contract.exists())
        text = self.design.read_text(encoding="utf8")
        self.assertIn("재시도는 두 번", text)
        self.assertNotIn(self.changes[0], text)
        self.args = self.args[:3] + ["--review", self.number]
        first = self.query(terminal=Terminal(""), code=0)
        self.assertIn("상세 문서 2", first)
        self.assertIn("정정 1", first)
        edited = self.query("--edit", terminal=Terminal("정정 1 표시 시간과 실제 시간은 모두 200밀리초다.\n저장\n"), code=0)
        self.assertIn("상세 문서 2 · 문장 1 · 충돌", edited)
        self.assertIn("정정 1 <현재 기준>", edited)
        self.args = self.args[:3] + ["--draft", self.number]
        next_plan = self.query(code=0)
        self.assertEqual(len(next_plan["requirements"]["additions"]), 1)
        self.assertTrue(next_plan["documents"][0]["held"])
        self.apply(next_plan)
        self.assertIn("표시 시간과 실제 시간은 모두 200밀리초다.", self.document.read_text(encoding="utf8"))
        self.assertEqual(text, self.design.read_text(encoding="utf8"))
        self.args = self.args[:3] + ["--review", self.number]
        self.assertNotIn("정정 1 <현재 기준>", self.query(terminal=Terminal(""), code=0))
        self.assertEqual(self.send.call_count, 4)

    def test_single_approval_registers_and_reopens_all_selected_documents(self):
        before = self.mapping.read_bytes(), self.document.read_bytes(), self.code.read_bytes()
        plan = self.prepare()
        self.assertEqual([d["path"] for d in plan["documents"]], ["features/primary.md", "contracts/primary.md"])
        self.assertEqual(len(plan["registration"]["entries"]), 2)
        self.assertTrue(plan["completion"]["insufficient_targets"])
        self.assertEqual(plan["completion"]["analyzed_documents"], 2)
        self.assertNotEqual(plan["completion"]["status"], "complete")
        shown = self.query("--apply", terminal=Terminal("\n"), code=4)
        self.assertIn("contracts/primary.md", shown)
        self.assertEqual(before, (self.mapping.read_bytes(), self.document.read_bytes(), self.code.read_bytes()))
        self.assertFalse(self.design.exists())
        with self.workspace_only():
            self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertIn("100으로", self.document.read_text(encoding="utf8"))
        self.assertTrue(self.document.read_bytes().endswith(b"# Extra\nEXCLUDED_SECOND\n"))
        for path, value in zip((self.design, self.contract), self.changes):
            text = path.read_text(encoding="utf8")
            self.assertEqual(text.count(value), 1)
            self.assertIn("code/primary/rules.py:1", text)
        found = locate_documents(self.root, self.wiki, roles=["contract"], scopes=["primary"])
        self.assertEqual(found["issues"], [])
        self.assertEqual(found["entries"][0]["path"], str(self.contract))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(before[2], self.code.read_bytes())
        self.assertEqual(self.send.call_count, 4)

    def test_next_batch_keeps_the_first_record_after_approved_detail_was_saved(self):
        original = self.args.copy()
        self.args += ["--max-documents", "1"]
        plan = self.prepare(confirm=False)
        self.assertEqual(len(plan["analysis_remaining"]), 1)
        self.assertEqual(plan["completion"]["status"], "incomplete")
        self.assertEqual(plan["completion"]["remaining"], plan["analysis_remaining"])
        self.args = original
        stale = self.query()["analysis_ref"]
        self.args = self.args[:3] + ["--draft", self.number]
        self.apply(plan)
        before = self.design.read_bytes()
        self.assertEqual(self.send.call_count, 3)
        self.args = original
        self.send.side_effect = self.respond
        notice = self.query()
        self.assertEqual(str(notice["continuation"]["record"]), self.number)
        self.assertEqual(self.query("--approve-analysis", stale)["reason"], "analysis_changed")
        self.assertNotIn("features/primary.md", [s["path"] for s in notice["sources"]])
        result = self.query("--approve-analysis", notice["analysis_ref"], code=0)
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(str(result["record"]["id"]), self.number)
        self.assertEqual(result["details"]["started"], plan["analysis_remaining"])
        self.assertFalse(result["details"]["remaining"])
        self.args = self.args[:3] + ["--draft", self.number]
        second = self.query(code=0)
        self.assertEqual([e["path"] for e in second["registration"]["entries"]], ["contracts/primary.md"])
        self.apply(second)
        self.assertEqual(self.design.read_bytes(), before)
        self.assertIn(self.changes[1], self.contract.read_text(encoding="utf8"))
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_same_range_reuses_confirmed_additions_but_not_manual_edits_or_a_different_policy(self):
        original = self.args.copy()
        self.apply(self.prepare())
        snapshot = self.design.read_bytes()
        self.args = original
        reviewed = self.query(code=0)
        self.assertEqual(reviewed["applied_documents"], 3)
        self.assertEqual(reviewed["details"]["run_usage"]["requests"], 0)
        self.assertEqual(reviewed["citation_basis"], "before_application")
        previous = self.policy.return_value
        self.policy.return_value = replace(previous, fingerprint="new-policy")
        self.assertEqual(self.query()["stage"], "analysis_consent")
        self.policy.return_value = previous
        mapping = self.mapping.read_bytes()
        updated = json.loads(mapping)
        next(e for e in updated["entries"] if e["path"] == "features/primary.md")["role"] = "development"
        self.write_json(self.mapping, updated)
        self.assertEqual(self.query()["stage"], "analysis_consent")
        self.mapping.write_bytes(mapping)
        self.design.write_bytes(snapshot + b"edited by the team\n")
        notice = self.query()
        self.assertIn("features/primary.md", [s["path"] for s in notice["sources"]])
        self.assertEqual(self.design.read_bytes(), snapshot + b"edited by the team\n")
        self.assertEqual(self.send.call_count, 4)

    def test_saved_user_correction_becomes_new_input_for_the_next_batch(self):
        original = self.args.copy()
        self.args += ["--max-documents", "1"]
        self.prepare(confirm=False)
        self.args = original[:3]
        self.query("--review", self.number, "--edit", terminal=Terminal("정정 1 시간 기준은 150밀리초입니다.\n저장\n"), code=0)
        self.args += ["--draft", self.number]
        self.apply(self.query(code=0))
        self.assertIn("150밀리초", self.document.read_text(encoding="utf8"))
        self.args = original
        notice = self.query()
        self.assertEqual(notice["stage"], "analysis_consent")
        self.assertNotIn("continuation", notice)
        basis, = [s for s in notice["sources"] if s["path"] == "rules.md"]
        self.assertGreater(basis["last"], 2)
        self.assertEqual(self.send.call_count, 3)

    def test_without_user_confirmation_only_observations_not_policies_can_be_approved(self):
        before = self.document.read_bytes()
        self.extra.append({**self.candidate["items"][0], "statement": "보정 여부가 불명확하다.",
                           "basis": "unknown", "related": []})
        plan = self.prepare(confirm=False)
        self.assertEqual(plan["remaining"], [1])
        self.assertTrue(plan["documents"][0]["held"])
        self.apply(plan)
        self.assertEqual(self.document.read_bytes(), before)
        self.assertNotIn("보정", self.design.read_text(encoding="utf8"))
        self.assertIn("구현 관찰", self.contract.read_text(encoding="utf8"))

    def test_existing_sections_preserve_other_owners_and_do_not_create_replacements(self):
        self.contract = self.wiki / "contract.md"
        self.contract.write_bytes(b"# Base\r\nValue\r\n# Extra\r\nEXCLUDED_EXTRA\r\n")
        data = json.loads(self.mapping.read_bytes())
        data["entries"].extend(dict(root="wiki", scope=scope, path="contract.md", role="contract", section=title)
                               for scope, title in (("primary", "Base"), ("second", "Extra")))
        self.write_json(self.mapping, data)
        plan = self.prepare()
        self.assertEqual(len(plan["registration"]["entries"]), 1)
        self.apply(plan)
        original = self.contract.read_bytes()
        self.assertEqual(original.count(self.changes[1].encode()), 1)
        self.assertTrue(original.endswith(b"# Extra\r\nEXCLUDED_EXTRA\r\n"))
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_first_requirements_and_details_share_the_new_map(self):
        self.document.unlink()
        self.mapping.unlink()
        self.args = [value for value in self.args if value not in ("--feature", "primary")]
        original = self.args.copy()
        plan = self.prepare()
        self.assertEqual(len(plan["registration"]["entries"]), 3)
        self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.assertEqual(len(json.loads(self.mapping.read_bytes())["entries"]), 3)
        self.args = original
        self.assertEqual(self.query(code=0)["details"]["run_usage"]["requests"], 0)

    def _first_features(self, groups, decisions, *, standalone=True):
        self.document.unlink()
        self.mapping.unlink()
        self.args = [value for value in self.args if value not in ("--feature", "primary")]
        original = self.args.copy()
        self.code.write_bytes(b"limit = 100\ninterval = 5\nencoding = 'utf8'\n")
        for line, (quote, statement) in enumerate((("interval = 5", "간격은 5초입니다."),
                                                  ("encoding = 'utf8'", "공통 인코딩은 UTF-8입니다.")), 2):
            self.candidate["items"].append(dict(basis="observed", statement=statement,
                                                evidence=[dict(source=1, line=line, quote=quote)]))

        def respond(*args):
            if args[-2] == details.DISCOVERY:
                routes, usage = self.respond(*args[:-2], details.ROUTING, args[-1])
                routes["features"] = groups
                routes["routes"][1]["standalone"] = standalone
                return routes, usage
            return self.respond(*args)

        self.send.side_effect = respond
        record = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.number = str(record["record"]["id"])
        self.assertEqual(self.send.call_count, 4)
        self.send.side_effect = AssertionError("unexpected analysis")
        self.args = self.args[:3]
        self.query("--review", self.number, "--edit", terminal=Terminal(decisions + "저장\n"), code=0)
        self.args += ["--draft", self.number]
        return original, self.query(code=0)

    def test_child_addition_preserves_parent_and_the_first_child_after_a_deferred_answer(self):
        groups = [dict(name="limits", parent="settings", related=[1]),
                  dict(name="refresh", parent="settings", related=[2]),
                  dict(name="settings", parent="", related=[3])]
        original, plan = self._first_features(groups, "확인 1 3\n보류 2\n")
        parent = self.wiki / "features/settings/README.md"
        first = parent.with_name("limits.md")
        second = parent.with_name("refresh.md")
        common = self.wiki / "REQUIREMENTS.md"
        self.assertFalse(parent.parent.exists())
        self.assertNotIn("refresh.md", str(plan["registration"]))
        self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertFalse(second.exists())
        index, existing = common.read_bytes(), first.read_bytes()
        self.assertIn(b"features/settings/README.md", index)
        self.assertNotIn("refresh.md", parent.read_text(encoding="utf8"))
        self.args = self.args[:3]
        self.query("--review", self.number, "--edit", terminal=Terminal("확인 2\n저장\n"), code=0)
        self.args += ["--draft", self.number]
        added = self.query(code=0)
        self.assertEqual(self.apply(added)["status"], "applied")
        self.assertEqual((common.read_bytes(), first.read_bytes()), (index, existing))
        text = parent.read_text(encoding="utf8")
        self.assertEqual(text.count("(limits.md)"), 1)
        self.assertEqual(text.count("(refresh.md)"), 1)
        self.assertEqual(text.count("공통 인코딩"), 1)
        self.assertIn("간격은", second.read_text(encoding="utf8"))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.args = original
        self.assertEqual(self.query(code=0)["details"]["run_usage"]["requests"], 0)
        self.args += ["--feature", "limits"]
        scoped = self.query()
        self.assertEqual({s["path"] for s in scoped["sources"] if s["root"] == "wiki"},
                         {"REQUIREMENTS.md", "features/settings/README.md", "features/settings/limits.md",
                          "contracts/limits.md"})

    def test_reusing_one_sentence_in_a_child_keeps_both_role_links(self):
        self.changes[1] = self.changes[0]
        groups = [dict(name="limits", parent="settings", related=[1]),
                  dict(name="settings", related=[2, 3])]
        _, plan = self._first_features(groups, "확인 1 2 3\n", standalone=False)
        self.assertEqual(self.apply(plan)["status"], "applied")
        child = self.wiki / "features/settings/limits.md"
        self.assertEqual(child.read_text(encoding="utf8").count(self.changes[0]), 1)
        found = locate_documents(self.root, self.wiki, scopes=["limits"], roles=["architecture", "contract"])
        self.assertFalse(found["issues"])
        entry, = found["entries"]
        self.assertEqual(entry["path"], str(child))
        self.assertEqual({ref["role"] for ref in entry["references"]}, {"architecture", "contract"})
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_child_named_like_instructions_preserves_them_and_reopens_its_own_document(self):
        folder = self.wiki / "features/tools"
        folder.mkdir(parents=True)
        guidance = folder / "CLAUDE.md"
        original = b"# EXCLUDED_GUIDANCE\n"
        guidance.write_bytes(original)
        groups = [dict(name="claude", parent="tools", related=[1]),
                  dict(name="tools", related=[2, 3])]
        args, plan = self._first_features(groups, "확인 1 2 3\n")
        child = folder / "claude/README.md"
        self.assertFalse(child.exists())
        self.assertEqual(self.apply(plan)["status"], "applied")
        self.assertEqual(guidance.read_bytes(), original)
        self.assertIn("(claude/README.md)", (folder / "README.md").read_text(encoding="utf8"))
        self.assertIn("100으로 설정", child.read_text(encoding="utf8"))
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.args = args + ["--feature", "claude"]
        paths = {s["path"] for s in self.query()["sources"] if s["root"] == "wiki"}
        self.assertIn("features/tools/claude/README.md", paths)
        self.assertNotIn("features/tools/CLAUDE.md", paths)

    def test_index_without_a_shared_policy_recovers_between_child_and_parent(self):
        groups = [dict(name=name, parent="group", related=[i]) for i, name in enumerate(("one", "two"), 1)]
        _, plan = self._first_features(groups, "확인 1 2 3\n")
        parent = self.wiki / "features/group/README.md"
        self.assertIn("Enter=취소", self.query("--apply", terminal=Terminal("\n"), code=4))
        self.assertFalse(parent.parent.exists())
        save = editing.apply_file_edit

        def interrupt(journal, content):
            if journal.change_id == "feature-group":
                raise KeyboardInterrupt
            return save(journal, content)

        with patch("oneploom.commands.document_drafts.apply_file_edit", side_effect=interrupt):
            self.apply(plan, code=4)
        child = parent.with_name("one.md")
        written = child.stat().st_mtime_ns
        self.assertFalse(parent.exists())
        self.assertFalse(self.mapping.exists())
        self.assertTrue(self.query(code=0)["continue_batch"])
        self.assertEqual(self.apply(plan, resume=True)["status"], "applied")
        self.assertEqual(child.stat().st_mtime_ns, written)
        index = parent.read_text(encoding="utf8")
        self.assertIn("(one.md)", index)
        self.assertIn("(two.md)", index)
        self.assertNotIn("기대 동작", index)
        found = locate_documents(self.root, self.wiki, scopes=["one"], roles=["requirements"])
        self.assertFalse(found["issues"])
        self.assertEqual({r["path"] for r in found["entries"]},
                         {str(self.wiki / "REQUIREMENTS.md"), str(parent), str(child)})
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_first_features_survive_interrupted_registration_and_scoped_lookup(self):
        original, plan = self._first_features([dict(name="limits", related=[1]),
                                               dict(name="refresh", related=[2])], "확인 1 2 3\n")
        self.assertEqual(len(plan["features"]), 2)
        self.assertFalse(self.mapping.exists())
        finish = editing._result

        def interrupt(journal, *args):
            if journal.change_id == "requirements-map":
                raise KeyboardInterrupt
            return finish(journal, *args)

        with patch.object(editing, "_result", side_effect=interrupt):
            self.apply(plan, code=4)
        with patch.object(editing, "_write_body", side_effect=AssertionError("duplicate write")):
            self.assertEqual(self.apply(plan, resume=True)["status"], "applied")
        common = self.wiki / "REQUIREMENTS.md"
        first, second = (self.wiki / "features" / name / "README.md" for name in ("limits", "refresh"))
        index = common.read_text(encoding="utf8")
        self.assertIn("공통 인코딩", index)
        self.assertIn("features/limits/README.md", index)
        self.assertNotIn("간격은", index)
        self.assertIn("간격은", second.read_text(encoding="utf8"))
        self.assertIn(self.changes[0], first.read_text(encoding="utf8"))
        self.assertNotIn("간격은", first.read_text(encoding="utf8"))
        found = locate_documents(self.root, self.wiki, roles=["requirements", "architecture", "contract"],
                                 scopes=["limits"])
        self.assertFalse(found["issues"])
        self.assertEqual({r["path"] for r in found["entries"]},
                         {str(common), str(first), str(self.wiki / "contracts/limits.md")})
        self.assertEqual(self.query(code=0)["status"], "unchanged")
        self.args = original
        self.assertEqual(self.query(code=0)["details"]["run_usage"]["requests"], 0)

    def test_analysis_advancing_during_prompt_invalidates_entire_approval(self):
        self.prepare()
        original = self.mapping.read_bytes(), self.document.read_bytes()

        def change_during_prompt(*args, **kwargs):
            with self.tx(write=True) as db:
                db.execute("INSERT INTO document_analyses(analysis_id,unit,input_ref) VALUES(?,3,?)",
                           (self.number, "a" * 64))
            return "y", True

        with patch("oneploom.commands.drafts.confirm", side_effect=change_during_prompt):
            output = self.query("--apply", terminal=Terminal("y\n"), code=3)
        self.assertIn("검토한 후보나 의견이 바뀌었습니다", output)
        self.assertFalse(self.design.exists())
        self.assertEqual(original, (self.mapping.read_bytes(), self.document.read_bytes()))

    def interrupt(self, stop_at):
        plan = self.prepare()
        save = editing.apply_file_edit

        def stop(journal, content):
            if journal.change_id == stop_at:
                raise KeyboardInterrupt
            return save(journal, content)

        with patch("oneploom.commands.document_drafts.apply_file_edit", side_effect=stop):
            self.assertEqual(self.apply(plan, code=4)["reason"], "user_cancelled")
        return plan

    def test_continue_between_documents_skips_written_files(self):
        first = self.interrupt("document-2")
        original = self.design.stat().st_mtime_ns
        self.assertFalse(self.contract.exists())
        plan = self.query(code=0)
        self.assertTrue(plan["continue_batch"])
        self.assertEqual(plan["plan_ref"], first["plan_ref"])
        self.assertEqual(self.apply(plan, resume=True)["status"], "applied")
        self.assertEqual(self.design.stat().st_mtime_ns, original)
        self.assertEqual(self.document.read_text(encoding="utf8").count("100으로"), 1)
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_written_map_without_result_is_recorded_without_duplicate_writes(self):
        plan = self.prepare()
        finish = editing._result

        def stop(journal, *args):
            if journal.change_id == "requirements-map":
                raise KeyboardInterrupt
            return finish(journal, *args)

        with patch.object(editing, "_result", side_effect=stop):
            self.apply(plan, code=4)
        with patch.object(editing, "_write_body", side_effect=AssertionError("duplicate write")):
            self.assertEqual(self.apply(plan, resume=True)["status"], "applied")
        self.assertEqual(self.query(code=0)["status"], "unchanged")

    def test_user_file_at_new_target_and_old_approval_are_preserved(self):
        proposal = self.prepare()
        self.design.parent.mkdir()
        self.design.write_bytes(b"# Team\n")
        self.assertEqual(self.apply(proposal, code=3)["reason"], "draft_changed")
        plan = self.query(code=0)
        self.assertTrue(plan["blocked"])
        self.assertEqual(len(plan["registration"]["entries"]), 1)
        self.apply(plan)
        self.assertTrue(self.contract.exists())
        self.assertEqual(self.design.read_bytes(), b"# Team\n")

    def test_user_changes_between_documents_prevent_publication_of_the_map(self):
        before = self.mapping.read_bytes()
        self.interrupt("requirements-map")
        self.design.write_bytes(b"user edit")
        self.assertEqual(self.query()["reason"], "resume_source_changed")
        self.assertEqual(self.design.read_bytes(), b"user edit")
        self.assertEqual(self.mapping.read_bytes(), before)
