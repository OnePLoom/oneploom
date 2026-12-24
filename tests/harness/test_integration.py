import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.harness import analysis, bundle, installation, integration
from tests.projects.fixtures import ConnectedFixture
from tests.harness.fixtures import INSTRUCTIONS


def proposal(root, *, fallback=(), selected="AGENTS.md", edits=None):
    changes = edits if edits is not None else [{"path": selected, "before": "", "after": INSTRUCTIONS.decode(),
                                               "reason": "부족한 조건부 연결 추가", "impact": "현재 내용은 보존"}]
    return {"fallback_names": list(fallback), "instructions_path": selected, "include_writing": False,
            "sources": [{"path": name, "sha256": (integration.read_source(root, name)[0] or {}).get("sha256")}
                        for name in dict.fromkeys(("AGENTS.override.md", "AGENTS.md", *fallback))],
            "findings": [{"requirement": name, "disposition": "add", "reason": "필수 연결을 추가한다.",
                          "evidence": [], "edit_indexes": [0]} for name in integration.REQUIREMENTS],
            "edits": changes, "unresolved": []}


@unittest.skipUnless(os.name == "nt", "Windows 원문 관측과 통합")
class IntegrationTests(ConnectedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf-8")
        self.evidence = {"channel": "terminal", "response": "y"}

    def plan(self, data=None):
        checked = integration.validate(self.root, proposal(self.root) if data is None else data)
        return installation.prepare(self.root, reviewed=checked)

    def test_empty_override_is_the_target_and_original_agents_is_preserved(self):
        (self.root / "AGENTS.override.md").write_bytes(b"")
        (self.root / "AGENTS.md").write_bytes(b"# Team\n")
        with self.assertRaises(Problem):
            self.plan()
        data = proposal(self.root, selected="AGENTS.override.md")
        _, required = bundle.split_writing(INSTRUCTIONS)
        data["edits"][0]["after"] = required.decode()
        data["include_writing"] = True
        checked = integration.validate(self.root, data)
        self.assertEqual(checked.review["edits"][0]["after"], INSTRUCTIONS.decode())
        self.assertEqual(data["edits"][0]["after"], required.decode())
        plan = installation.prepare(self.root, reviewed=checked)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual((self.root / "AGENTS.override.md").read_bytes(), INSTRUCTIONS)
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), b"# Team\n")

    def test_empty_agents_keeps_priority_over_configured_fallback(self):
        (self.root / "AGENTS.md").write_bytes(b"")
        (self.root / "TEAM_GUIDE.md").write_bytes(b"# Team guide\n")
        with self.assertRaises(Problem):
            self.plan(proposal(self.root, fallback=("TEAM_GUIDE.md",), selected="TEAM_GUIDE.md"))
        plan = self.plan(proposal(self.root, fallback=("TEAM_GUIDE.md",)))
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), INSTRUCTIONS)
        self.assertEqual((self.root / "TEAM_GUIDE.md").read_bytes(), b"# Team guide\n")

    def test_fallback_is_updated_without_creating_agents(self):
        original = b"# Team guide\nUse English and asterisk bullets.\n"
        (self.root / "TEAM_GUIDE.md").write_bytes(original)
        data = proposal(self.root, fallback=("TEAM_GUIDE.md",), selected="TEAM_GUIDE.md")
        _, required = bundle.split_writing(INSTRUCTIONS)
        data["edits"][0]["after"] = required.decode()
        plan = self.plan(data)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertEqual((self.root / "TEAM_GUIDE.md").read_bytes(), original + required)

    def test_wrong_selected_file_and_missing_higher_priority_input_are_rejected(self):
        (self.root / "AGENTS.override.md").write_bytes(b"effective")
        for data in [proposal(self.root), proposal(self.root, selected="AGENTS.override.md")]:
            if data["instructions_path"] == "AGENTS.override.md":
                data["sources"] = data["sources"][1:]
            with self.assertRaises(Problem) as caught:
                integration.validate(self.root, data)
            self.assertEqual(caught.exception.reason, "harness_analysis_invalid")

    def test_new_override_after_plan_is_rejected_before_any_asset_write(self):
        plan = self.plan()
        (self.root / "AGENTS.override.md").write_bytes(b"new policy")
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(caught.exception.reason, "harness_inputs_changed")
        self.assertFalse((self.root / "oneploom").exists())
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_changed_edit_target_is_detected_before_writing_other_files(self):
        (self.root / "AGENTS.md").write_bytes(b"original")
        plan = self.plan()
        (self.root / "AGENTS.md").write_bytes(b"new user change")
        with self.assertRaises(Problem) as caught:
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(caught.exception.reason, "harness_inputs_changed")
        self.assertFalse((self.root / "oneploom").exists())

    def test_unique_conflicting_span_changes_only_after_approval_and_preserves_bom_crlf(self):
        original = "\ufeff# Team\r\nRead all docs every time.\r\nKeep the formatter.\r\n".encode()
        file = self.root / "AGENTS.md"
        file.write_bytes(original)
        data = proposal(self.root, edits=[{"path": "AGENTS.md", "before": "Read all docs every time.",
                                         "after": "Read related docs when needed.", "reason": "Direct와 충돌", "impact": "필요한 문서만 읽기"}])
        for finding in data["findings"]:
            finding["disposition"] = "conflict"
            finding["evidence"] = [{"path": "AGENTS.md", "quote": "Read all docs every time."}]
        plan = self.plan(data)
        self.assertEqual(file.read_bytes(), original)
        with self.assertRaises(Problem):
            installation.apply(self.root, plan.reference())
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(file.read_bytes(), original.replace(b"Read all docs every time.", b"Read related docs when needed."))

    def test_equivalent_rules_can_be_reused_without_a_second_managed_block(self):
        file = self.root / "AGENTS.md"
        file.write_bytes(INSTRUCTIONS)
        data = proposal(self.root, edits=[])
        for finding in data["findings"]:
            finding.update(disposition="reuse", edit_indexes=[], evidence=[{"path": "AGENTS.md", "quote": "OnepLoom 조건부 작업"}])
        plan = self.plan(data)
        self.assertNotIn("AGENTS.md", plan.scope()["change"]["context"]["candidates"])
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(file.read_bytes(), INSTRUCTIONS)

    def test_rules_in_an_unselected_file_cannot_replace_a_missing_project_guide(self):
        file = self.root / "README.md"
        file.write_bytes(INSTRUCTIONS)
        data = proposal(self.root, edits=[])
        observed, _ = integration.read_source(self.root, file.name)
        data["sources"].append({"path": file.name, "sha256": observed["sha256"]})
        for finding in data["findings"]:
            finding.update(disposition="reuse", edit_indexes=[],
                           evidence=[{"path": file.name, "quote": "OnepLoom 조건부 작업"}])
        self.assert_rejected("harness_analysis_invalid", lambda: self.plan(data))
        self.assertIsNone(installation.read_installation(self.root))

    def test_reuse_review_cannot_replace_existing_user_rules(self):
        file = self.root / "AGENTS.md"
        original = "검증은 팀의 pytest 명령을 사용한다.\n들여쓰기는 공백 네 칸이다.\n"
        file.write_text(original, encoding="utf-8")
        data = proposal(self.root, edits=[{"path": "AGENTS.md", "before": original,
                                          "after": "검증은 unittest로 통일한다.\n",
                                          "reason": "OnepLoom 예시와 통일", "impact": "기존 검사 명령 변경"}])
        for finding in data["findings"]:
            finding.update(disposition="reuse", evidence=[{"path": "AGENTS.md", "quote": original}])
        with self.assertRaises(Problem) as caught:
            self.plan(data)
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")
        self.assertIn("필수 동작 충돌", str(caught.exception))
        self.assertEqual(file.read_text(encoding="utf-8"), original)
        self.assertIsNone(installation.read_installation(self.root))

    def test_missing_connection_can_be_added_while_user_test_rule_is_reused(self):
        file = self.root / "AGENTS.md"
        original = "검증은 팀의 pytest 명령을 사용한다.\n들여쓰기는 공백 네 칸이다.\n"
        file.write_text(original, encoding="utf-8")
        added = "\n문서를 찾을 때 필요한 관련 문서만 확인한다.\n"
        data = proposal(self.root, edits=[{"path": "AGENTS.md", "before": "", "after": added,
                                          "reason": "기존 검증을 유지하고 문서 연결 보완", "impact": "기존 명령과 스타일 보존"}])
        for finding in data["findings"]:
            if finding["requirement"] == "verification":
                finding.update(disposition="reuse", edit_indexes=[], evidence=[{"path": "AGENTS.md", "quote": "검증은 팀의 pytest 명령을 사용한다."}])
        plan = self.plan(data)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertEqual(file.read_text(encoding="utf-8"), original + added)

    def test_invalid_analysis_does_not_become_an_installation(self):
        (self.root / "AGENTS.md").write_bytes(b"repeat repeat")
        original = proposal(self.root)
        cases = []
        value = copy.deepcopy(original); value["findings"].pop(); cases.append(value)
        value = copy.deepcopy(original); value["edits"][0]["path"] = "../outside.md"; cases.append(value)
        value = copy.deepcopy(original); value["edits"][0]["before"] = "repeat"; cases.append(value)
        value = copy.deepcopy(original); value["edits"].append(copy.deepcopy(value["edits"][0])); cases.append(value)
        value = copy.deepcopy(original); value["findings"][0]["evidence"] = [{"path": "AGENTS.md", "quote": "invented"}]; cases.append(value)
        value = copy.deepcopy(original); value["sources"][1]["sha256"] = "0" * 64; cases.append(value)
        value = copy.deepcopy(original); value["unresolved"] = ["상위 정책 확인 불가"]; cases.append(value)
        value = copy.deepcopy(original); value["edits"][0]["after"] = "hidden\x1b[2J"; cases.append(value)
        value = copy.deepcopy(original); value["fallback_names"] = ["agents.md"]; cases.append(value)
        for data in cases:
            with self.subTest(data=data), self.assertRaises(Problem):
                self.plan(data)
        self.assertIsNone(installation.read_installation(self.root))
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), b"repeat repeat")

    def test_rejection_identifies_the_failed_check_without_echoing_model_input(self):
        original = b"Keep the existing team rule."
        (self.root / "AGENTS.md").write_bytes(original)
        bad_quote = "DO_NOT_ECHO_MODEL_INPUT"
        cases = []
        data = proposal(self.root)
        data["findings"][0]["evidence"] = [{"path": "AGENTS.md", "quote": bad_quote}]
        cases.append((data, "원문 인용"))
        data = proposal(self.root)
        data["instructions_path"] = bad_quote
        cases.append((data, "우선 지침"))
        data = proposal(self.root)
        data["sources"].pop()
        cases.append((data, "지침 선택에 필요한"))
        for data, expected in cases:
            with self.subTest(expected=expected), self.assertRaises(Problem) as caught:
                self.plan(data)
            error = caught.exception
            self.assertEqual(error.reason, "harness_analysis_invalid")
            self.assertIn(expected, str(error))
            self.assertIn("원본은 적용하지 않았습니다", str(error))
            self.assertNotIn(bad_quote, str(error))
            self.assertNotIn(str(self.root), str(error))
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), original)
        self.assertIsNone(installation.read_installation(self.root))

    def test_unexpected_decode_error_does_not_echo_its_exception_or_input(self):
        error = UnicodeDecodeError("utf-8", b"DO_NOT_ECHO_INPUT", 0, 1, "DO_NOT_ECHO_EXCEPTION")
        data = proposal(self.root, edits=[])
        with patch.object(integration, "read_source", side_effect=error), self.assertRaises(Problem) as caught:
            integration.validate(self.root, data)
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")
        self.assertNotIn("DO_NOT_ECHO", str(caught.exception))

    def test_prepare_without_semantic_review_does_not_append_the_template(self):
        with self.assertRaises(Problem) as caught:
            installation.prepare(self.root)
        self.assertEqual(caught.exception.reason, "harness_analysis_required")
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_incomplete_or_duplicated_managed_region_in_candidate_is_rejected(self):
        for body in (bundle.BEGIN, bundle.END, bundle.END + bundle.BEGIN, INSTRUCTIONS.decode() * 2):
            data = proposal(self.root)
            data["edits"][0]["after"] = body
            with self.subTest(body=body), self.assertRaises(Problem) as caught:
                integration.validate(self.root, data)
            self.assertEqual(caught.exception.reason, "harness_analysis_invalid")
        self.assertIsNone(installation.read_installation(self.root))

    def test_file_hash_hexadecimal_case_does_not_change_its_identity(self):
        (self.root / "AGENTS.md").write_bytes(b"original")
        data = proposal(self.root)
        for source in data["sources"]:
            if source["sha256"]:
                source["sha256"] = source["sha256"].upper()
        self.assertEqual(integration.validate(self.root, data).instructions_path, "AGENTS.md")

    def test_nested_instruction_evidence_also_observes_the_absent_override(self):
        folder = self.root / "src"
        folder.mkdir()
        (folder / "AGENTS.md").write_bytes(b"scoped rules")
        data = proposal(self.root)
        data["sources"].append({"path": "src/AGENTS.md", "sha256": integration.read_source(self.root, "src/AGENTS.md")[0]["sha256"]})
        with self.assertRaises(Problem) as caught:
            integration.validate(self.root, data)
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")
        data["sources"].append({"path": "src/AGENTS.override.md", "sha256": None})
        self.assertIn("src/AGENTS.override.md", integration.validate(self.root, data).sources)

    def test_nested_edit_must_use_existing_effective_file_without_shadowing(self):
        folder = self.root / "src"
        folder.mkdir()
        (folder / "AGENTS.md").write_bytes(b"scoped rules")
        data = proposal(self.root)
        data["sources"].extend([
            {"path": "src/AGENTS.md", "sha256": integration.read_source(self.root, "src/AGENTS.md")[0]["sha256"]},
            {"path": "src/AGENTS.override.md", "sha256": None}])
        data["edits"][0]["path"] = "src/AGENTS.override.md"
        with self.assertRaises(Problem) as caught:
            integration.validate(self.root, data)
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")
        data["edits"][0]["path"] = "src/AGENTS.md"
        self.assertIn("src/AGENTS.md", integration.validate(self.root, data).candidates)

    def test_license_fallback_cannot_turn_team_or_distribution_notices_into_editable_instructions(self):
        team = self.root / "LICENSE"
        team.write_bytes(b"team license")
        data = proposal(self.root, fallback=("LICENSE",), selected="LICENSE")
        with self.assertRaises(Problem) as caught:
            integration.validate(self.root, data)
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")

        path = self.root / bundle.NOTICE
        path.parent.mkdir()
        path.write_bytes(bundle.notice(None))
        data["sources"].extend([
            {"path": "oneploom/AGENTS.override.md", "sha256": None},
            {"path": "oneploom/AGENTS.md", "sha256": None},
            {"path": bundle.NOTICE, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}])
        data["edits"][0]["path"] = bundle.NOTICE
        with self.assertRaises(Problem) as caught:
            integration.validate(self.root, data)
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")

    def test_conflicting_notice_precedes_model_usage_and_keeps_the_file_private(self):
        path = self.root / bundle.NOTICE
        path.parent.mkdir()
        path.write_bytes(b"team text must not be printed")
        with patch.object(analysis, "run_console") as run, self.assertRaises(Problem) as caught:
            analysis.analyze(self.root)
        self.assertEqual(caught.exception.reason, "harness_notice_conflict")
        self.assertIn(bundle.NOTICE, str(caught.exception))
        self.assertNotIn("team text", str(caught.exception))
        run.assert_not_called()
        self.assertEqual(path.read_bytes(), b"team text must not be printed")

    def test_known_asset_conflict_stops_before_model_usage(self):
        file = self.root / "oneploom/followup.py"
        file.parent.mkdir()
        file.write_bytes(b"user file")
        with patch.object(analysis, "run_console") as called, self.assertRaises(Problem) as caught:
            analysis.analyze(self.root)
        self.assertEqual(caught.exception.reason, "harness_assets_conflict")
        called.assert_not_called()

    def analyze(self, run, *, arguments=()):
        executable = SimpleNamespace(command=("codex.exe",))
        with (patch.object(analysis, "discover_codex", return_value=executable),
              patch.object(analysis.host, "check_installation"),
              patch.object(analysis, "run_console", side_effect=run)):
            return analysis.analyze(self.root, arguments=arguments)

    def test_analysis_preserves_model_profile_and_does_not_request_broad_sandbox(self):
        def run(command, cwd, **options):
            self.assertEqual(cwd, self.root)
            self.assertIn("--model=user-model", command)
            self.assertIn("--profile=team", command)
            self.assertIn("--sandbox=read-only", command)
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            self.assertNotIn("--output-last-message", command)
            schema_path = Path(command[command.index("--output-schema") + 1])
            self.assertEqual(schema_path.name, "integration.schema.json")
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            requirements = schema["properties"]["findings"]["items"]["properties"]["requirement"]["enum"]
            self.assertEqual(set(requirements), set(integration.REQUIREMENTS))
            self.assertNotIn("--sandbox=workspace-write", command)
            self.assertNotIn("--trust", command)
            self.assertNotIn("--ignore-user-config", command)
            self.assertIn("oneploom_contract", options["input_text"])
            self.assertNotIn(bundle.NOTICE, options["input_text"])
            self.assertNotIn(bundle.notice(None).decode().strip(), options["input_text"])
            self.assertIn("include_writing", schema["required"])
            self.assertNotIn("**글쓰기**", options["input_text"])
            self.assertIn('"project_doc_fallback_filenames": ["TEAM_GUIDE.md"]', options["input_text"])
            self.assertNotIn("DO_NOT_COPY_CONFIG_VALUE", options["input_text"])
            options["stdout"].write(json.dumps(proposal(self.root, fallback=("TEAM_GUIDE.md",))).encode("utf-8"))
            return 0
        result = self.analyze(run, arguments=("--model=user-model", "--profile=team", "--sandbox=workspace-write",
                                              '--config=project_doc_fallback_filenames=["TEAM_GUIDE.md"]',
                                              '--config=unrelated="DO_NOT_COPY_CONFIG_VALUE"'))
        self.assertEqual(result.instructions_path, "AGENTS.md")
        self.assertFalse(list((self.root / ".oneploom/state").glob("integration-*")))

    def test_analysis_reuses_code_observations_without_model_metadata_copy(self):
        (self.root / "AGENTS.md").write_text("Keep team rules.\n", encoding="utf-8")
        def run(command, *_, **options):
            data = proposal(self.root)
            data["sources"] = []
            options["stdout"].write(json.dumps(data).encode("utf-8"))
            return 0
        reviewed = self.analyze(run)
        self.assertEqual(reviewed.sources["AGENTS.md"], integration.read_source(self.root, "AGENTS.md")[0])
        self.assertIsNone(reviewed.sources["AGENTS.override.md"])
        plan = installation.prepare(self.root, reviewed=reviewed)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        self.assertTrue((self.root / "AGENTS.md").read_text(encoding="utf-8").startswith("Keep team rules.\n"))

    def test_model_source_cannot_replace_the_earlier_code_observation(self):
        file = self.root / "AGENTS.md"
        file.write_bytes(b"before")
        extra = self.root / "TEAM_TESTS.md"
        extra.write_bytes(b"pytest")
        observed = {name: integration.read_source(self.root, name)[0] for name in ("AGENTS.override.md", "AGENTS.md")}
        changed = b"user concurrent edit"
        data = proposal(self.root)
        data["sources"] = [
            {"path": "TEAM_TESTS.md", "sha256": hashlib.sha256(extra.read_bytes()).hexdigest()},
            {"path": "AGENTS.md", "sha256": hashlib.sha256(changed).hexdigest()}]
        read_source = integration.read_source
        def change_between_reads(root, name):
            if name == "TEAM_TESTS.md":
                file.write_bytes(changed)
            return read_source(root, name)
        with patch.object(integration, "read_source", side_effect=change_between_reads), self.assertRaises(Problem) as caught:
            integration.validate(self.root, data, observed_sources=observed)
        self.assertEqual(caught.exception.reason, "harness_inputs_changed")
        self.assertEqual(file.read_bytes(), changed)
        self.assertIsNone(installation.read_installation(self.root))

    def test_analysis_cannot_omit_explicit_instruction_filename(self):
        def run(command, *_, **options):
            options["stdout"].write(json.dumps(proposal(self.root)).encode("utf-8"))
            return 0
        with self.assertRaises(Problem) as caught:
            self.analyze(run, arguments=('--config=project_doc_fallback_filenames=["TEAM_GUIDE.md"]',))
        self.assertEqual(caught.exception.reason, "harness_analysis_invalid")
        self.assertIsNone(installation.read_installation(self.root))

    def test_failed_or_incomplete_model_output_never_writes_project_assets(self):
        for runner in (lambda *a, **k: 130, lambda *a, **k: 0):
            with self.assertRaises(Problem):
                self.analyze(runner)
            self.assertFalse((self.root / "AGENTS.md").exists())
            self.assertFalse(list((self.root / ".oneploom/state").glob("integration-*")))

    def test_rejected_model_candidate_reports_check_and_cleans_temporary_response(self):
        calls = []
        def run(command, *_, **options):
            calls.append(command)
            data = proposal(self.root)
            data["instructions_path"] = "DO_NOT_ECHO_MODEL_INPUT"
            options["stdout"].write(json.dumps(data).encode("utf-8"))
            return 0
        with self.assertRaises(Problem) as caught:
            self.analyze(run)
        self.assertIn("우선 지침", str(caught.exception))
        self.assertNotIn("DO_NOT_ECHO", str(caught.exception))
        self.assertEqual(len(calls), 1)
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertFalse(list((self.root / ".oneploom/state").glob("integration-*")))
        self.assertIsNone(installation.read_installation(self.root))

    def test_source_changed_during_analysis_is_rejected_even_if_result_uses_new_hash(self):
        def run(command, *_, **options):
            (self.root / "AGENTS.md").write_bytes(b"concurrent write")
            options["stdout"].write(json.dumps(proposal(self.root)).encode("utf-8"))
            return 0
        with self.assertRaises(Problem) as caught:
            self.analyze(run)
        self.assertEqual(caught.exception.reason, "harness_inputs_changed")
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), b"concurrent write")

    def test_settings_change_between_analysis_and_plan_cannot_use_the_old_review(self):
        def run(command, *_, **options):
            options["stdout"].write(json.dumps(proposal(self.root)).encode("utf-8"))
            return 0
        reviewed = self.analyze(run)
        config = self.root / ".codex/config.toml"
        config.parent.mkdir()
        config.write_text('project_doc_fallback_filenames=["TEAM_GUIDE.md"]\n', encoding="utf-8")
        with self.assertRaises(Problem) as caught:
            installation.prepare(self.root, reviewed=reviewed)
        self.assertEqual(caught.exception.reason, "harness_inputs_changed")
        self.assertIsNone(installation.read_installation(self.root))
        self.assertFalse((self.root / "AGENTS.md").exists())
