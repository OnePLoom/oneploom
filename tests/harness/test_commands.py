from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.harness import analysis, bundle, installation, integration
from oneploom.installation import editing
from oneploom.updates.detach import compare_detach
from oneploom.updates.origin import origin
from tests.harness.fixtures import prepare, reviewed
from tests.harness.test_integration import proposal
from tests.projects.fixtures import ConnectRequestFixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


@unittest.skipUnless(os.name == "nt", "Windows 최초 준비 명령")
class InitializationCommandTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.catalog = self.local_data / "OnepLoom/projects.json"
        user = patch("oneploom.platforms.windows.paths.local_app_data", return_value=self.local_data)
        user.start()
        self.addCleanup(user.stop)
        analysis = patch("oneploom.commands.initialize.analysis.analyze", side_effect=reviewed)
        analysis.start()
        self.addCleanup(analysis.stop)

    def invoke(self, args, response="", *, terminal=False):
        stream = Terminal(response) if terminal else io.StringIO(response)
        output = Terminal() if terminal else io.StringIO()
        with patch("sys.stdin", stream), patch.object(Path, "cwd", return_value=self.root), redirect_stdout(output):
            code = main(args)
        return code, output.getvalue()

    def test_init_json_prepares_without_implicit_approval_and_applies_same_reference(self):
        code, out = self.invoke(["init", "--prepare", "--json"])
        self.assertEqual(code, 0, out)
        value = json.loads(out)
        self.assertEqual(value["status"], "prepared")
        self.assertTrue(value["register_project"])
        self.assertIn("계정의 목록", value["message"])
        self.assertFalse(self.catalog.exists())
        self.assertFalse((self.root / "AGENTS.md").exists())
        data = {"plan_ref": value["plan_ref"], "evidence": {"channel": "terminal", "response": "y"}}
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["status"], "ready")
        self.assertEqual(json.loads(out)["catalog"]["status"], "ready")
        self.assertEqual(json.loads(self.catalog.read_bytes()), [self.root.as_posix()])
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT catalog_registered FROM harness_installations").fetchone()[0], 1)

    def test_empty_answer_cancels_and_mixed_case_yes_applies(self):
        code, out = self.invoke(["init"], "\n", terminal=True)
        self.assertEqual(code, 4, out)
        self.assertIn("Enter=취소", out)
        self.assertIn("계정의 목록", out)
        self.assertFalse(self.catalog.exists())
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertIn("기본 스킬", out)
        self.assertNotIn("  추가: .agents/skills/oneploom-reconstruct/SKILL.md", out)
        code, out = self.invoke(["init"], "D\nYeS\n", terminal=True)
        self.assertEqual(code, 0, out)
        additions = len(installation.read_installation(self.root).scope()["changes"])
        self.assertEqual(out.count("이 하네스 준비를 적용할까요? [y/n, Enter=취소]\n> "), 2)
        self.assertEqual(out.split("[전체 파일 목록과 검토 근거]")[1].count("  추가: "), additions)
        self.assertIn("  추가: .agents/skills/oneploom-reconstruct/SKILL.md", out)
        self.assertIn(f"하네스 파일 준비: {additions}/{additions}개 완료", out)
        self.assertTrue((self.root / ".agents/skills/oneploom-reconstruct/SKILL.md").is_file())
        self.assertIn("하네스 적용 확인: 완료", out)
        before = self.files()
        code, out = self.invoke(["init"], "", terminal=True)
        self.assertEqual(code, 0, out)
        self.assertNotIn("[y/n", out)
        self.assertEqual(self.files(), before)

    def test_preview_details_and_eof_never_authorize_writes_or_repeat_the_analysis(self):
        review = integration.validate(self.root, proposal(self.root))
        with patch.object(analysis, "analyze", return_value=review):
            code, out = self.invoke(["init", "--prepare"], terminal=True)
        self.assertEqual(code, 0, out)
        self.assertIn("[설치 내용 확인]", out)
        self.assertNotIn("plan_ref", out)
        self.assertNotIn(bundle.BEGIN, out)
        plan = installation.read_installation(self.root)
        with patch.object(analysis, "analyze", side_effect=AssertionError("duplicate analysis")):
            code, out = self.invoke(["start"], "d\n", terminal=True)
        self.assertEqual(code, 3, out)
        self.assertIn("[전체 파일 목록과 검토 근거]", out)
        self.assertIn(bundle.BEGIN, out.split("[전체 파일 목록과 검토 근거]")[1])
        self.assertIn("입력이 종료됐습니다", out)
        self.assertEqual(installation.read_installation(self.root).reference(), plan.reference())
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertFalse(self.catalog.exists())

    def test_custom_proposal_and_existing_instruction_edits_are_visible_before_consent(self):
        from oneploom.commands.initialize import _show_plan

        data = proposal(self.root)
        for action, addition in (("create", "\nLocal policy"), ("update", "")):
            with self.subTest(action=action):
                data["edits"][0]["after"] = bundle.instructions().decode() + addition
                result = {"changes": [{"action": action, "path": "AGENTS.md"}], "review": data}
                output = Terminal()
                _show_plan(output, self.root, result, {"distribution": {}})
                screen = output.getvalue()
                for key in ("reason", "impact", "after"):
                    self.assertIn(data["edits"][0][key].replace("\r\n", "\n"), screen)

    def test_start_prepares_assets_once_before_codex_and_does_not_launch_on_cancel(self):
        launch = SimpleNamespace(installation=SimpleNamespace(entry_path=Path("C:/Codex/codex.exe")))
        with patch("oneploom.cli.prepare_launch", return_value=launch), patch("oneploom.cli.run_launch", return_value=0) as run:
            code, out = self.invoke(["start"], "n\n", terminal=True)
            self.assertEqual(code, 4, out)
            run.assert_not_called()
            self.catalog.parent.mkdir(exist_ok=True)
            self.catalog.write_bytes(b"invalid")
            code, out = self.invoke(["start"], "y\n", terminal=True)
            self.assertEqual(code, 0, out)
            self.assertIn("projects add --project", out)
            self.assertEqual(self.catalog.read_bytes(), b"invalid")
            run.assert_called_once_with(launch)
            before = self.files()
            code, out = self.invoke(["start"], "", terminal=True)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.files(), before)
            self.assertEqual(run.call_count, 2)
            launch.command = ("codex", "--add-dir", "private-location")
            run.return_value = 1
            code, out = self.invoke(["start"], terminal=True)
            self.assertEqual((code, run.call_count), (1, 3))
            self.assertIn("추가 쓰기 폴더가 거절됐다면", out)
            self.assertNotIn("private-location", out)
            self.assertTrue(out.endswith("\n\n"))
            self.assertEqual(self.files(), before)

    def team_files(self):
        files = {**bundle.assets(), "AGENTS.md": b"Team rules\n" + bundle.instructions(),
                 ".codex/hooks.json": bundle.hooks(None, None)}
        files[bundle.BASE_SKILLS["verify"]] += b"\nTeam checks\n"
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return files

    def test_team_checkout_registers_once_without_reinstalling_or_owning_shared_files(self):
        files = self.team_files()
        launch = SimpleNamespace(installation=SimpleNamespace(entry_path=Path("C:/Codex/codex.exe")))
        with (patch.object(analysis, "analyze", side_effect=AssertionError("unexpected analysis")),
              patch.object(analysis, "environment", return_value=(("codex",), ())),
              patch.object(analysis.host, "check_installation", return_value=["SessionStart"]) as check,
              patch("oneploom.cli.prepare_launch", return_value=launch),
              patch("oneploom.cli.run_launch", return_value=0) as run):
            before = self.files()
            code, out = self.invoke(["init", "--preview", "--json"])
            self.assertEqual((code, json.loads(out)["status"]), (0, "shared"))
            self.assertCountEqual(json.loads(out)["reused"], files)
            self.assertEqual(before, self.files())
            code, out = self.invoke(["start"], "\n", terminal=True)
            self.assertEqual(code, 4, out)
            self.assertIn("팀", out)
            self.assertFalse(self.catalog.exists())
            run.assert_not_called()
            code, out = self.invoke(["start"], "y\nn\n", terminal=True)
            self.assertEqual(code, 0, out)
            self.assertIn("SessionStart", out)
            self.assertNotIn("파일을 저장", out)
            code, out = self.invoke(["init", "--preview", "--json"])
            self.assertEqual((code, json.loads(out)["status"]), (0, "ready"))
            self.assertCountEqual(json.loads(out)["reused"], files)
            self.assertEqual(json.loads(self.catalog.read_bytes()), [self.root.as_posix()])
            self.assertTrue(check.called)
            check.reset_mock()
            self.assertEqual(self.invoke(["projects", "remove", "--project", "."])[0], 0)
            self.assertEqual(self.invoke(["resume"], terminal=True)[0], 0)
            self.assertEqual(run.call_count, 2)
            check.assert_not_called()
        self.assertEqual(json.loads(self.catalog.read_bytes()), [])
        self.assertEqual(files, {name: (self.root / name).read_bytes() for name in files})
        self.assertFalse((self.root / bundle.NOTICE).exists())
        self.assertFalse(compare_detach(self.root).after)
        self.assert_rejected("update_baseline_unknown", lambda: origin(self.root))

    def test_shared_approval_does_not_cover_new_preferred_instructions(self):
        self.team_files()
        with (patch.object(analysis, "analyze", side_effect=AssertionError("unexpected analysis")),
              patch.object(analysis, "environment", return_value=(("codex",), ())),
              patch.object(analysis.host, "check_installation", return_value=[])):
            code, out = self.invoke(["init", "--prepare", "--json"])
            self.assertEqual(code, 0, out)
            plan = json.loads(out)
            self.assertEqual(plan["changes"], [])
            self.assertIsNone(plan["review"])
            data = json.dumps({"plan_ref": plan["plan_ref"], "evidence": self.evidence})
            (self.root / "AGENTS.override.md").write_bytes(b"New team rules")
            code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], data)
            self.assertEqual((code, json.loads(out)["reason"]), (3, "harness_inputs_changed"))
            self.assertFalse(self.catalog.exists())
            self.assertFalse(installation.read_installation(self.root).completed)

    def test_team_can_use_the_selected_fallback_only_when_codex_can_read_it(self):
        files = self.team_files()
        guide = self.root / "TEAM.md"
        (self.root / "AGENTS.md").rename(guide)
        config = {"project_doc_fallback_filenames": ["TEAM.md"], "project_doc_max_bytes": guide.stat().st_size}
        with (patch.object(analysis, "analyze", side_effect=AssertionError("unexpected analysis")),
              patch.object(analysis, "environment", return_value=(("codex",), ())),
              patch.object(analysis.host, "MetadataSession") as session):
            session.return_value.__enter__.return_value.request.return_value = {"config": config}
            code, out = self.invoke(["init", "--preview", "--json"])
            self.assertEqual((code, json.loads(out)["status"]), (0, "shared"))
            code, out = self.invoke(["init", "--prepare", "--json"])
            self.assertEqual(code, 0, out)
            plan = json.loads(out)
            self.assertIn(guide.name, plan["reused"])
            data = json.dumps({"plan_ref": plan["plan_ref"], "evidence": self.evidence})
            for limit, names in ((0, ["TEAM.md"]), (guide.stat().st_size - 1, ["TEAM.md"]),
                                 (guide.stat().st_size, []), (guide.stat().st_size, ["OTHER.md", "TEAM.md"])):
                config.update(project_doc_max_bytes=limit, project_doc_fallback_filenames=names)
                with self.subTest(limit=limit, names=names):
                    code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], data)
                    self.assertEqual((code, json.loads(out)["reason"]), (3, "harness_instructions_unavailable"))
                    self.assertFalse(self.catalog.exists())
                    self.assertFalse(installation.read_installation(self.root).completed)
        self.assertEqual(guide.read_bytes(), files["AGENTS.md"])
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_shared_registration_rechecks_codex_after_approval_before_first_write(self):
        files = self.team_files()
        with (patch.object(analysis, "analyze", side_effect=AssertionError("unexpected analysis")),
              patch.object(analysis, "environment", return_value=(("codex",), ())),
              patch.object(analysis.host, "check_installation", return_value=[]) as check):
            code, out = self.invoke(["init", "--prepare", "--json"])
            self.assertEqual(code, 0, out)
            data = json.dumps({"plan_ref": json.loads(out)["plan_ref"], "evidence": self.evidence})
            with patch.object(installation, "private_directory", side_effect=KeyboardInterrupt):
                self.assertEqual(self.invoke(["init", "--apply", "--input", "-", "--json"], data)[0], 4)
            self.assertFalse(self.catalog.exists())
            check.side_effect = Problem("harness_host_unverified", "Codex 확인 필요", 3)
            code, out = self.invoke(["init", "--json"])
            self.assertEqual((code, json.loads(out)["reason"]), (3, "harness_host_unverified"))
            self.assertIn("이 사본의 등록을 보류", json.loads(out)["message"])
            self.assertFalse(self.catalog.exists())
            self.assertFalse(installation.read_installation(self.root).completed)
            check.side_effect = None
            code, out = self.invoke(["init", "--json"])
            self.assertEqual((code, json.loads(out)["status"]), (0, "ready"))
            self.assertEqual(json.loads(self.catalog.read_bytes()), [self.root.as_posix()])
        self.assertEqual(files, {name: (self.root / name).read_bytes() for name in files})

    def test_shared_configuration_requires_complete_assets_hooks_and_visible_instructions(self):
        self.team_files()
        override = self.root / "AGENTS.override.md"
        override.write_bytes(b"\xff\xfe")
        self.assert_rejected("harness_assets_conflict", lambda: installation.shared_configuration(self.root))
        override.write_bytes(b"")
        self.assertIsNone(installation.shared_configuration(self.root))
        override.write_bytes(b"Team instructions")
        shared = installation.shared_configuration(self.root)
        self.assertEqual(shared.instructions_path, override.name)
        self.assertNotIn("AGENTS.md", shared.sources)
        hooks = self.root / ".codex/hooks.json"
        hooks.write_bytes(b'{"hooks":{}}')
        self.assertIsNone(installation.shared_configuration(self.root))
        handler = self.root / bundle.FOLLOWUP_HANDLER
        original = handler.read_bytes()
        for invalid in (b"\n", b"\0\0", b"def handle("):
            handler.write_bytes(invalid)
            with self.subTest(invalid=invalid):
                self.assert_rejected("harness_assets_conflict", lambda: installation.shared_configuration(self.root))
                self.assertEqual(handler.read_bytes(), invalid)
        handler.write_bytes(original)
        hooks.write_bytes(bundle.hooks(None, None))
        skill = self.root / bundle.BASE_SKILLS["docs"]
        for empty in (True, False):
            with self.subTest(empty=empty):
                if empty:
                    skill.write_bytes(b"\xef\xbb\xbf\r\n")
                else:
                    skill.unlink()
                self.assert_rejected("harness_assets_conflict", lambda: installation.shared_configuration(self.root))

    def test_catalog_failure_only_requires_registration_not_another_installation(self):
        self.catalog.parent.mkdir(exist_ok=True)
        self.catalog.write_bytes(b"invalid")
        code, out = self.invoke(["init", "--prepare", "--json"])
        self.assertEqual(code, 0, out)
        plan = json.loads(out)
        data = json.dumps({"plan_ref": plan["plan_ref"], "evidence": self.evidence})
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], data)
        self.assertEqual(code, 1, out)
        result = json.loads(out)
        self.assertEqual((result["stage"], result["reason"]), ("catalog", "invalid_project_catalog"))
        self.assertEqual(result["catalog"]["status"], "incomplete")
        self.assertIn("projects add --project", result["message"])
        self.assertTrue(installation.read_installation(self.root).completed)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT catalog_registered FROM harness_installations").fetchone()[0], 0)
        self.assertEqual(self.catalog.read_bytes(), b"invalid")
        self.catalog.write_bytes(b"[]")
        with patch("oneploom.commands.initialize.analysis.analyze", side_effect=AssertionError):
            code, out = self.invoke(["projects", "add", "--project", ".", "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(self.catalog.read_bytes()), [self.root.as_posix()])
        self.assertEqual(installation.read_installation(self.root).reference(), plan["plan_ref"])

    def test_host_check_after_save_keeps_catalog_and_cleanup_results(self):
        target = self.root / "AGENTS.md"
        target.write_bytes(b"Team settings")
        self.catalog.parent.mkdir(exist_ok=True)
        self.catalog.write_bytes(b"invalid")
        proposal = replace(reviewed(self.root), settings_key=analysis.settings_key(()))
        plan = installation.prepare(self.root, reviewed=proposal, register_project=True)
        data = json.dumps({"plan_ref": plan.reference(), "evidence": self.evidence})
        unverified = Problem("harness_host_unverified", "등록 미확인", 3)
        with (patch.object(analysis, "environment", return_value=(("codex",), ())),
              patch.object(analysis.host, "check_installation", side_effect=[None, unverified]),
              patch.object(editing, "prepared_file_removal", side_effect=Problem("file_busy", "busy"))):
            code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], data)
        result = json.loads(out)
        self.assertEqual((code, result["stage"], result["status"], result["reason"]),
                         (3, "host", "needs_input", unverified.reason))
        self.assertEqual(result["catalog"]["reason"], "invalid_project_catalog")
        self.assertEqual(result["cleanup"], "pending")
        self.assertIn("projects add --project", result["message"])
        self.assertIn("oneploom을 다시 실행", result["message"])
        self.assertIn("저장하고 확인", result["message"])
        self.assertIn("아직 대화를 열지 않았습니다", result["message"])
        self.assertEqual(self.catalog.read_bytes(), b"invalid")
        self.assertTrue(target.read_bytes().startswith(b"Team settings"))
        self.assertTrue(installation.read_installation(self.root).completed)

    def test_missing_handler_warns_without_stopping_the_conversation_or_creating_files(self):
        before = self.files()
        for mode in ("pre-compact", "post-compact", "session-start"):
            with self.subTest(mode=mode):
                code, out = self.invoke(["followup", mode])
                self.assertEqual(code, 0, out)
                result = json.loads(out)
                self.assertIs(result["continue"], True)
                self.assertIn("file_not_found", result["systemMessage"])
                self.assertNotIn("stopReason", result)
                self.assertNotIn("active.md", out)
                self.assertNotIn(str(self.root), result["systemMessage"])
                self.assertNotIn(self.root.as_posix(), out)
        self.assertEqual(self.files(), before)

    def test_pending_candidate_requires_the_same_analysis_settings_and_completed_install_does_not(self):
        def analyze(root, **options):
            return replace(reviewed(root), settings_key=analysis.settings_key(options["arguments"]))
        with (patch("oneploom.commands.initialize.analysis.analyze", side_effect=analyze) as called,
              patch.object(analysis, "environment", return_value=(("codex",), ("--profile=team",))),
              patch.object(analysis.host, "check_installation", return_value=["SessionStart"]) as check):
            code, out = self.invoke(["init", "--prepare", "--json", "--", "--profile=team"])
            self.assertEqual(code, 0, out)
            reference = json.loads(out)["plan_ref"]
            data = json.dumps({"plan_ref": reference, "evidence": self.evidence})
            args = ["init", "--apply", "--input", "-", "--json", "--"]
            code, out = self.invoke(args + ["--profile=other"], data)
            self.assertEqual(code, 3, out)
            self.assertEqual(json.loads(out)["reason"], "harness_analysis_settings_changed")
            self.assertFalse((self.root / "AGENTS.md").exists())
            code, out = self.invoke(args + ["--profile=team"], data)
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["hook_review"], ["SessionStart"])
            code, out = self.invoke(["init", "--json", "--", "--profile=other"])
            self.assertEqual(code, 0, out)
            self.assertEqual(called.call_count, 1)
            self.assertEqual(check.call_count, 2)

    def test_invalid_forwarded_target_does_not_start_analysis_or_install_assets(self):
        with patch("oneploom.commands.initialize.analysis.analyze") as called:
            code, out = self.invoke(["start", "--", "--remote=other"], "y\n", terminal=True)
        self.assertEqual(code, 5, out)
        called.assert_not_called()
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_unknown_apply_reference_is_rejected_even_after_installation(self):
        plan = prepare(self.root)
        installation.apply(self.root, plan.reference(), evidence={"channel": "terminal", "response": "y"})
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"],
                                json.dumps({"plan_ref": {}, "evidence": {}}))
        self.assertEqual(code, 3, out)
        self.assertEqual(json.loads(out)["reason"], "harness_plan_changed")

    def test_cancel_preview_and_negative_answer_keep_plan_until_explicit_apply(self):
        plan = prepare(self.root)
        code, out = self.invoke(["init", "--cancel"], "\n", terminal=True)
        self.assertEqual(code, 4, out)
        self.assertEqual(installation.read_installation(self.root).reference(), plan.reference())
        before = self.files()
        code, out = self.invoke(["init", "--cancel", "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.files(), before)
        data = {"plan_ref": json.loads(out)["plan_ref"], "decision": "cancelled", "evidence": self.evidence}
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 0, out)
        self.assertIsNone(installation.read_installation(self.root))
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 3, out)
        self.assertEqual(json.loads(out)["reason"], "harness_plan_changed")

    def test_partial_write_is_explained_then_recovered_with_exact_current_reference(self):
        plan = prepare(self.root)

        def partial(stream, path, body):
            stream.write(body[:8])
            stream.flush()
            raise RuntimeError("interrupted")

        with patch.object(editing, "_write_body", partial), self.assertRaises(RuntimeError):
            installation.apply(self.root, plan.reference(), evidence=self.evidence)
        before = self.files()
        code, out = self.invoke(["init"], "n\n", terminal=True)
        self.assertEqual(code, 4, out)
        self.assertIn("중단된 파일:", out)
        self.assertIn("로컬 DB에 보존", out)
        self.assertEqual(self.files(), before)
        code, out = self.invoke(["init", "--json"])
        self.assertEqual(code, 3, out)
        current = json.loads(out)
        self.assertEqual(current["reason"], "edit_recovery_required")
        data = {"plan_ref": current["plan_ref"], "evidence": self.evidence, "recovery_ref": current["recovery_ref"]}
        code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], json.dumps(data))
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["status"], "ready")

    def test_finished_install_retries_only_the_busy_work_file(self):
        target = self.root / "AGENTS.md"
        target.write_bytes(b"Team settings")
        plan = prepare(self.root)
        data = json.dumps({"plan_ref": plan.reference(), "evidence": self.evidence})
        with patch.object(editing, "prepared_file_removal", side_effect=Problem("file_busy", "busy")):
            code, out = self.invoke(["init", "--apply", "--input", "-", "--json"], data)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["cleanup"], "pending")
        work, = plan.state_path.parent.glob("edit-*/after")
        target.write_bytes(b"User revision")
        self.assertEqual(self.invoke(["init", "--preview", "--json"])[0], 0)
        self.assertTrue(work.exists())
        with patch.object(installation, "apply_file_edit", side_effect=AssertionError("duplicate write")):
            code, out = self.invoke(["init", "--json"])
        self.assertEqual(code, 0, out)
        self.assertFalse(work.exists())
        self.assertEqual(work.with_name("before").read_bytes(), b"Team settings")
        self.assertEqual(target.read_bytes(), b"User revision")
        work.write_bytes(b"Unrelated")
        self.assertEqual(self.invoke(["init", "--json"])[0], 0)
        self.assertEqual(work.read_bytes(), b"Unrelated")
