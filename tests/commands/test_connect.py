"""실제 Windows 프로젝트에서 같은 CLI의 대화형/JSON 연결 과정을 확인한다."""

from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from oneploom.cli import main, parse_args
from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.projects import connect
from oneploom.projects.loading import load_connection
from tests.projects.fixtures import ConnectRequestFixture
from tests.test_cli import Terminal


class ConnectParsingTests(unittest.TestCase):
    def test_invalid_or_conflicting_modes(self):
        for args in [("--preview", "--prepare"), ("--apply",), ("--chat",), ("--project", ""), ("--", "extra"), ("--pre",),
                     ("--cancel", "--preview"), ("--cancel", "--prepare"), ("--cancel", "--apply")]:
            with self.subTest(args=args), self.assertRaises(Problem):
                parse_args(["connect", *args])

    def test_confirmation_display_is_lowercase_and_responses_ignore_case(self):
        from oneploom.commands.prompts import confirm
        for default, label in ((True, "진행"), (False, "취소")):
            for answer, expected in (("y", True), ("Y", True), ("yes", True), ("YES", True),
                                     ("n", False), ("N", False), ("No", False), ("", default)):
                with self.subTest(default=default, answer=answer):
                    output = io.StringIO()
                    _, approved = confirm(Terminal(answer + "\n"), output, "확인", default=default)
                    self.assertEqual(approved, expected)
                    self.assertIn("[y/n, Enter=" + label + "]", output.getvalue())

    def test_prepare_and_apply_accept_json_without_preview(self):
        self.assertTrue(parse_args(["connect", "--prepare", "--json"]).prepare)
        self.assertTrue(parse_args(["connect", "--apply", "--input", "-", "--json"]).apply)


@unittest.skipUnless(os.name == "nt", "실제 Windows 연결 CLI")
class ConnectCommandTests(ConnectRequestFixture, unittest.TestCase):
    def invoke(self, args=(), data=None, *, terminal=None):
        options = ["connect", "--project", str(self.root), *args]
        stdin = Terminal(terminal) if terminal is not None else io.StringIO(json.dumps(data or {}, ensure_ascii=False))
        output = Terminal() if terminal is not None else io.StringIO()
        errors = io.StringIO()
        with patch("sys.stdin", stdin), redirect_stdout(output), redirect_stderr(errors):
            code = main(options)
        return code, output.getvalue(), errors.getvalue()

    def request(self, args=(), data=None):
        code, text, errors = self.invoke(["--input", "-", "--json", *args], data)
        self.assertEqual(errors, "")
        return code, json.loads(text)

    def test_chat_switch_and_reuse_do_not_require_access_above_project_or_wiki(self):
        original_open = files.open_existing

        def limited(api, path, **kwargs):
            if not any(path.is_relative_to(base) for base in (self.root, self.old, self.wiki)):
                raise Problem("file_access_denied", "작업 범위 밖입니다.")
            return original_open(api, path, **kwargs)

        target = {"wiki_root": str(self.wiki)}
        with patch.object(files, "open_existing", side_effect=limited), patch.object(connect, "profile_mismatch", return_value=True):
            code, plan = self.request(["--prepare", "--chat"], target)
            self.assertEqual((code, plan["stage"]), (0, "plan"))
            self.assertEqual(load_connection(self.root).wiki_root, self.old)
            self.assertNotIn("plan_ref", plan)
            self.assertNotIn("state_root", json.dumps(plan))
            data = {"review_ref": plan["review_ref"], "decision": "approved",
                    "evidence": {"channel": "agent", "response": "이 경로로 연결"}}
            code, result = self.request(["--apply", "--chat"], data)
            self.assertEqual((code, result["stage"], result["wiki_root"]), (0, "connection", str(self.wiki)))
            self.assertNotIn("다시 실행", result["message"])
            before = self.files()
            # 응답이 유실돼도 이미 끝난 확인으로 새 계획을 적용하지 않는다.
            self.assertEqual(self.request(["--apply", "--chat"], data)[1]["reason"], "plan_changed")
            code, same = self.request(["--prepare", "--chat"], target)
            self.assertEqual((code, same["stage"]), (0, "connection"))
            self.assertNotIn("review_ref", same)
            self.assertEqual(self.files(), before)

    def test_chat_approval_cannot_follow_a_new_plan_for_the_same_folder(self):
        target = {"wiki_root": str(self.wiki)}
        _, plan = self.request(["--prepare", "--chat"], target)
        code, pending = self.request(["--cancel", "--chat"])
        self.assertEqual((code, pending["review_ref"]), (3, plan["review_ref"]))
        cancel = {"review_ref": pending["review_ref"], "decision": "cancelled",
                  "evidence": {"channel": "agent", "response": "취소"}}
        self.assertEqual(self.request(["--apply", "--chat"], cancel)[0], 4)
        _, new = self.request(["--prepare", "--chat"], target)
        self.assertNotEqual(plan["review_ref"], new["review_ref"])
        stale = {"review_ref": plan["review_ref"], "decision": "approved",
                 "evidence": {"channel": "agent", "response": "승인"}}
        before = self.files()
        code, error = self.request(["--apply", "--chat"], stale)
        self.assertEqual((code, error["reason"]), (3, "plan_changed"))
        self.assertEqual(self.files(), before)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_same_path_replacement_needs_explicit_confirmation_and_keeps_both_folders(self):
        first = self.old.rename(self.base / "original")
        self.old.mkdir()
        note = self.old / "note.md"
        note.write_bytes(b"new")
        self.assert_rejected("wiki_changed", lambda: connect.resume_connection(self.root))
        code, text, _ = self.invoke(terminal=f"{self.old}\n\n")
        self.assertEqual(code, 4, text)
        self.assertIn("같은 위치에 다른 폴더", text)
        self.assertIn("Enter=취소", text)
        self.assert_rejected("wiki_changed", lambda: load_connection(self.root))
        code, plan = self.request(["--prepare"], {"wiki_root": str(self.old)})
        self.assertEqual(code, 0)
        self.assertTrue(plan["wiki_replaced"])
        self.assertEqual(plan["previous_wiki_root"], plan["wiki_root"])
        data = {"plan_ref": plan["plan_ref"], "decision": "approved", "evidence": self.evidence}
        self.assertEqual(self.request(["--apply"], data)[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        self.assertEqual(note.read_bytes(), b"new")
        self.assertEqual((first / "map.json").read_bytes(), b"{}")
        note.write_bytes(b"edited")
        before = self.files()
        self.assertEqual(self.request(["--apply"], data)[0], 0)
        self.assertIsNone(connect.prepare_request(self.root, str(self.old)))
        self.assertEqual(self.files(), before)
        self.assertFalse((self.old / "map.json").exists())

    def test_replaced_pending_target_can_be_cancelled_without_replaying_stale_approval(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        with patch.object(connect, "_apply_saved", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply(prepared)
        saved = self.wiki.rename(self.base / "planned")
        self.wiki.mkdir()
        self.assert_rejected("connection_changed", lambda: connect.resume_connection(self.root))
        code, pending = self.request(["--cancel"])
        self.assertEqual(code, 3)
        self.assertIn("적용하지 못한", pending["message"])
        self.wiki.rename(self.base / "replacement")
        saved.rename(self.wiki)
        code, error = self.request(["--apply"], {"plan_ref": pending["plan_ref"], "decision": "cancelled",
                                                 "evidence": self.evidence})
        self.assertEqual((code, error["reason"]), (3, "connection_already_approved"))
        self.wiki.rename(saved)
        self.assertEqual(self.invoke(["--cancel"], terminal="y\n")[0], 0)
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.old)
        self.assertIsNone(connect.read_pending_request(self.root))

    def test_preview_never_creates_plan_or_state(self):
        self.path.unlink()
        before = self.files()
        code, result = self.request(["--preview"], {"wiki_root": str(self.wiki), "initialize_local": True})
        self.assertEqual(code, 0)
        self.assertNotIn("plan_ref", result)
        self.assertEqual(self.files(), before)

    def test_noninteractive_request_never_assumes_confirmation(self):
        code, result = self.request(data={"wiki_root": str(self.wiki)})
        self.assertEqual(code, 3)
        self.assertIn("plan_ref", result)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_interactive_change_explains_then_applies_once(self):
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\nyes\n")
        self.assertEqual(code, 0)
        self.assertIn(str(self.old), text)
        self.assertIn(str(self.wiki), text)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(text.count("이 연결을 적용할까요?"), 1)

    def test_interactive_enter_applies_displayed_default_and_records_evidence(self):
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\n\n")
        self.assertEqual(code, 0)
        self.assertIn("[y/n, Enter=진행]", text)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        with self.tx() as db:
            decision, evidence = db.execute(
                "SELECT d.decision,d.evidence_json FROM plan_decisions d JOIN attempts a ON a.plan_id=d.plan_id "
                "JOIN attempt_connections c ON c.attempt_id=a.id JOIN current_connection s ON s.revision=c.after_revision"
            ).fetchone()
        self.assertEqual(decision, "approved")
        saved = json.loads(evidence)
        self.assertEqual(saved["input"], {"channel": "terminal", "response": "Enter (기본값: Yes)"})
        self.assertEqual(saved["operation"], "wiki.connect")
        self.assertEqual(len(saved["plans"]), 1)

    def test_invalid_confirmation_reprompts_and_explicit_no_preserves_connection(self):
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\nmaybe\nN\n")
        self.assertEqual(code, 4)
        self.assertEqual(text.count("이 연결을 적용할까요?"), 2)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        self.assertIsNone(connect.read_pending_request(self.root))

    def test_path_cancel_never_prepares_or_changes_state(self):
        before = self.files()
        for response in ("n", "N", "no", "q", "Q"):
            with self.subTest(response=response):
                code, _, _ = self.invoke(terminal=response + "\n")
                self.assertEqual(code, 4)
                self.assertEqual(self.files(), before)

    def test_blank_path_reuses_valid_current_connection_without_new_confirmation(self):
        before = self.files()
        code, text, _ = self.invoke(terminal="\n")
        self.assertEqual(code, 0)
        self.assertIn(f"Enter: {self.old}", text)
        self.assertNotIn("이 연결을 적용할까요?", text)
        self.assertEqual(self.files(), before)

    def test_missing_database_with_old_state_does_not_suggest_a_new_location(self):
        self.path.unlink()
        before = self.files()
        code, text, _ = self.invoke(terminal="\n" + str(self.wiki) + "\n\n")
        self.assertEqual(code, 4)
        self.assertIn("필수 입력, 기본값 없음", text)
        self.assertIn("[y/n, Enter=취소]", text)
        self.assertEqual(self.files(), before)

    def test_cancel_word_in_explicit_path_is_not_interpreted_as_cancellation(self):
        folder = self.root / "n"
        folder.mkdir()
        (folder / "map.json").write_text('{}', encoding="utf8")
        code, _, _ = self.invoke(terminal=".\\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(load_connection(self.root).wiki_root, folder)

    def test_json_never_prompts_even_on_terminal(self):
        before = self.files()
        code, text, _ = self.invoke(["--json", "--prepare"], terminal="unexpected\n")
        self.assertEqual(code, 0)  # 같은 유효한 연결 조회
        self.assertEqual(json.loads(text)["stage"], "connection")
        self.assertEqual(self.files(), before)

    def test_project_input_conflict_does_not_write(self):
        self.assertEqual(self.request(["--prepare"], {"project_root": str(self.base), "wiki_root": str(self.wiki)})[0], 3)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_unknown_fields_and_device_registration_fail_before_changes(self):
        for data, expected in [({"features": []}, 2), ({"register_command": True}, 3), ({"initialize_local": "yes"}, 2)]:
            with self.subTest(data=data):
                before = self.files()
                self.assertEqual(self.request(["--prepare"], data)[0], expected)
                self.assertEqual(self.files(), before)

    def test_missing_confirmation_is_actionable(self):
        code, result = self.request(["--apply"], {"decision": "approved"})
        self.assertEqual(code, 3)
        self.assertEqual(result["stage"], "apply")

    def test_chat_rejects_mixed_or_malformed_references_before_lookup(self):
        for fields in ({"review_ref": "short"}, {"review_ref": None}, {"review_ref": "a" * 64, "plan_ref": {}}):
            with self.subTest(fields=fields), patch.object(connect, "read_pending_request") as pending:
                code, _ = self.request(["--apply", "--chat"], fields | {"decision": "approved", "evidence": self.evidence})
                self.assertEqual(code, 2)
                pending.assert_not_called()

    def test_duplicate_json_keys_and_invalid_bytes_are_not_echoed(self):
        for value in ['{"wiki_root":"PRIVATE_VALUE","wiki_root":"other"}', '{"secret":NaN}']:
            with patch("sys.stdin", io.StringIO(value)), redirect_stdout(io.StringIO()) as output:
                code = main(["connect", "--project", str(self.root), "--input", "-", "--json"])
            self.assertEqual(code, 2)
            self.assertNotIn("PRIVATE_VALUE", output.getvalue())

    def test_subprocess_command_prepares_applies_and_rereads_actual_state(self):
        command = [sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "connect", "--project", str(self.root), "--input", "-", "--json"]
        source = Path(__file__).resolve().parents[2]
        def call(args, data):
            result = subprocess.run([*command, *args], input=json.dumps(data), encoding="utf8", capture_output=True, cwd=source, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)
        plan = call(["--prepare"], {"wiki_root": str(self.wiki)})
        applied = call(["--apply"], {"plan_ref": plan["plan_ref"], "decision": "approved", "evidence": self.evidence})
        self.assertEqual(applied["wiki_root"], str(self.wiki))
        self.assertEqual(call([], {})["wiki_root"], str(self.wiki))

    def fresh_project(self):
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        return self.root / "docs"

    def test_first_chat_proposal_is_not_a_connection_or_permission_to_create(self):
        folder = self.fresh_project()
        code, result = self.request(["--preview"])
        self.assertEqual((code, result["reason"], result["status"]), (3, "wiki_path_required", "needs_input"))
        self.assertEqual(result["suggested_wiki_root"], str(folder))
        self.assertNotIn("wiki_root", result)
        self.assertTrue(result["create_wiki"])
        self.assertIn("Git", result["message"])
        for missing in ({}, {"initialize_local": True}, {"wiki_root": ""}, {"wiki_root": "docs"}):
            self.assertNotEqual(self.request(["--prepare", "--chat"], missing)[0], 0)
        self.assertFalse(list(self.local_data.iterdir()))
        data = {"wiki_root": "docs", "initialize_local": True}
        code, plan = self.request(["--prepare", "--chat"], data)
        self.assertEqual((code, plan["create_wiki"], plan["wiki_location"]), (0, True, "internal"))
        self.assertFalse(folder.exists())
        code, saved = self.request(["--apply", "--chat"], {"review_ref": plan["review_ref"], "decision": "approved",
                                  "evidence": {"channel": "agent", "response": "만들고 연결해 주세요."}})
        self.assertEqual((code, saved["stage"], saved["wiki_root"]), (0, "connection", str(folder)))
        self.assertEqual(list(folder.iterdir()), [])
        with patch("oneploom.commands.connect.first_wiki", side_effect=AssertionError):
            self.assertEqual(self.request(["--preview"])[1]["wiki_root"], str(folder))

    def test_first_terminal_selection_needs_setup_consent_and_keeps_unanswered_plan(self):
        from oneploom.commands.initialize import ensure_connection
        folder = self.fresh_project()
        for answers, status in (("N\n", 4), ("\n\n", 4), ("\n", 3)):
            code, text, _ = self.invoke(terminal=answers)
            self.assertEqual(code, status)
            self.assertIn(f"Enter: {folder}", text)
            self.assertIn("Git", text)
            self.assertFalse(folder.exists())
            self.assertFalse(list(self.local_data.iterdir()))
        code, text, _ = self.invoke(terminal="\ny\n")
        self.assertEqual(code, 3)
        self.assertIn("이 폴더를 만들고 연결할까요?", text)
        self.assertFalse(folder.exists())
        output = Terminal()
        connected = ensure_connection(self.root, Terminal("\n\n"), output)
        self.assertIn("완료하지 않은 연결 계획", output.getvalue())
        self.assertEqual(connected.wiki_root, folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_ambiguous_and_external_locations_require_a_choice(self):
        folder = self.fresh_project()
        folder.mkdir()
        self.assertIsNone(self.request(["--preview"])[1]["suggested_wiki_root"])
        other = self.root / "자료"
        other.mkdir()
        (other / "REQUIREMENTS.md").write_text("원문", encoding="utf8")
        code, result = self.request(["--preview"])
        self.assertIsNone(result["suggested_wiki_root"])
        self.assertCountEqual(result["wiki_candidates"], [str(folder), str(other)])
        folder.rmdir()
        self.assertEqual(self.request(["--preview"])[1]["suggested_wiki_root"], str(other))
        (self.root / "README.md").write_text("[팀 위키](../private/wiki)", encoding="utf8")
        code, result = self.request(["--preview"])
        self.assertIsNone(result["suggested_wiki_root"])
        self.assertNotIn("private", str(result))
        code, text, _ = self.invoke(terminal="\n" + str(self.wiki) + "\ny\ny\n")
        self.assertIn("필수 입력, 기본값 없음", text)
        self.assertEqual((code, load_connection(self.root).wiki_root), (0, self.wiki))
        self.assertFalse(folder.exists())
        self.assertEqual((other / "REQUIREMENTS.md").read_text(encoding="utf8"), "원문")

    def test_local_guide_and_lost_registration_do_not_fall_back_to_new_docs(self):
        folder = self.fresh_project()
        guide = self.root / "README.md"
        guide.write_text("[WIKI](manual/home.md)", encoding="utf8")
        self.assertIsNone(self.request(["--preview"])[1]["suggested_wiki_root"])
        manual = self.root / "manual"
        manual.mkdir()
        (manual / "home.md").touch()
        self.assertEqual(self.request(["--preview"])[1]["suggested_wiki_root"], str(manual))
        with patch("oneploom.projects.suggestions.read_catalog", return_value=[str(self.root)]):
            self.assertIsNone(self.request(["--preview"])[1]["suggested_wiki_root"])
        self.assertFalse(folder.exists())
        self.assertFalse(list(self.local_data.iterdir()))

    def test_first_preview_stays_inside_project_when_codex_uses_a_different_account(self):
        from oneploom.harness import bundle
        folder = self.fresh_project()
        (self.root / "AGENTS.md").write_bytes(bundle.instructions())
        original = files.open_existing

        def limited(api, path, **kwargs):
            self.assertTrue(path.is_relative_to(self.root))
            return original(api, path, **kwargs)

        with patch.object(files, "open_existing", side_effect=limited), patch.object(connect, "profile_mismatch", return_value=True), \
                patch("oneploom.projects.suggestions.read_catalog", side_effect=AssertionError):
            code, result = self.request(["--preview"])
            self.assertEqual((code, result["suggested_wiki_root"]), (3, str(folder)))
            self.assertIn("프로젝트 안에서만", result["message"])
            self.assertTrue(self.request(["--preview"], {"wiki_root": "docs"})[1]["create_wiki"])
            code, result = self.request(["--prepare", "--chat"], {"wiki_root": "docs", "initialize_local": True})
            self.assertEqual((code, result["reason"]), (3, "setup_profile_mismatch"))
        self.assertFalse(list(self.local_data.iterdir()))
        self.assertFalse(folder.exists())

    def test_interactive_first_setup_confirms_creation_then_connection(self):
        self.fresh_project()
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\ny\n\n")
        self.assertEqual(code, 0)
        self.assertIn("기존 기록이 사라진 경우에는 취소", text)
        self.assertIn("새 작업 사본의 첫 연결이 맞나요? [y/n, Enter=취소]\n> ", text)
        self.assertIn("\n[WIKI 연결 확인]\n\n", text)
        self.assertIn("승인 뒤 중단되면", text)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_cleanup_failure_keeps_connection_and_same_reference_retries_after_source_removal(self):
        prepared = self.initial()
        data = {"plan_ref": prepared.reference(), "decision": "approved", "evidence": self.evidence}
        with patch("oneploom.state.handoff_cleanup._remove", side_effect=PermissionError()):
            code, applied = self.request(["--apply"], data)
        self.assertEqual(code, 0)
        self.assertEqual(applied["cleanup"]["status"], "pending")
        self.assertTrue(prepared.state_path.exists())
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        before = self.files()
        self.assertEqual(self.request(["--prepare"], {"wiki_root": str(self.wiki)})[0], 0)
        self.assertEqual(self.files(), before)
        code, ready = self.request(data={"wiki_root": str(self.wiki)})
        self.assertEqual((code, ready["cleanup"]["status"]), (0, "complete"))
        self.assertFalse(prepared.state_path.parent.exists())
        before = self.files()
        self.assertEqual(self.request(["--apply"], data)[0], 0)
        self.assertEqual(self.files(), before)

    def test_first_setup_does_not_start_without_explicit_creation_input(self):
        self.path.unlink()
        before = self.files()
        code, result = self.request(["--prepare"], {"wiki_root": str(self.wiki)})
        self.assertEqual(code, 3)
        self.assertEqual(result["reason"], "local_setup_confirmation_required")
        self.assertEqual(self.files(), before)

    def test_first_setup_does_not_use_another_accounts_empty_setup_directory(self):
        self.path.unlink()
        before = self.files()
        with patch.object(connect, "profile_mismatch", return_value=True):
            code, result = self.request(["--prepare"], {"wiki_root": str(self.wiki), "initialize_local": True})
        self.assertEqual((code, result["reason"]), (3, "setup_profile_mismatch"))
        self.assertFalse(list(self.local_data.iterdir()))
        self.assertEqual(self.files(), before)

    def test_missing_old_map_can_be_changed_interactively(self):
        (self.old / "map.json").unlink()
        code, _, _ = self.invoke(terminal=str(self.wiki) + "\ny\n")
        self.assertEqual(code, 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_eof_at_confirmation_preserves_prepared_plan_and_old_connection(self):
        code, text, _ = self.invoke(terminal=str(self.wiki) + "\n")
        self.assertEqual(code, 3)
        self.assertIn("같은 명령으로 상태를 다시 확인", text)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plan_decisions").fetchone()[0], 1)
        first = self.path.read_bytes()
        code, _ = self.request(["--prepare"], {"wiki_root": str(self.wiki)})
        self.assertEqual(code, 0)
        self.assertEqual(self.path.read_bytes(), first)

    def test_interrupt_at_confirmation_preserves_plan_and_retry_applies_once(self):
        stream = Terminal()
        with patch.object(stream, "readline", side_effect=[str(self.wiki) + "\n", KeyboardInterrupt]), patch("sys.stdin", stream), redirect_stdout(Terminal()) as output:
            self.assertEqual(main(["connect", "--project", str(self.root)]), 4)
        self.assertIn("같은 명령", output.getvalue())
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        self.assertIsNotNone(connect.read_pending_request(self.root))
        self.assertEqual(self.invoke(terminal=str(self.wiki) + "\n\n")[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_missing_wiki_error_explains_reconnection_without_changing_state(self):
        before = self.files()
        code, result = self.request(["--prepare"], {"wiki_root": str(self.base / "missing")})
        self.assertEqual(code, 3)
        self.assertEqual(result["reason"], "wiki_not_found")
        self.assertIn("connect", result["message"])
        self.assertEqual(self.files(), before)

    def test_unexpected_error_after_save_does_not_report_rollback_or_repeat(self):
        plan = connect.prepare_request(self.root, str(self.wiki))
        apply = connect.apply_request
        def fail_after_save(*args, **kwargs):
            apply(*args, **kwargs)
            raise RuntimeError("PRIVATE_PATH_AND_SECRET")
        with patch("oneploom.commands.connect.connect.apply_request", side_effect=fail_after_save) as attempted:
            code, result = self.request(["--apply"], {"plan_ref": plan.reference(), "decision": "approved", "evidence": self.evidence})
        self.assertEqual(code, 1)
        self.assertEqual(result["reason"], "internal_error")
        self.assertEqual(result["stage"], "unknown")
        self.assertNotIn("PRIVATE_PATH_AND_SECRET", result["message"])
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        attempted.assert_called_once()

    def test_connection_does_not_fake_a_map_for_an_existing_wiki(self):
        self.mapping.unlink()
        code, result = self.request(["--prepare"], {"wiki_root": str(self.wiki)})
        self.assertEqual(code, 0)
        self.assertEqual(result["wiki_root"], str(self.wiki))
        self.assertFalse(self.mapping.exists())
        self.assertNotIn("전체 설치 완료", result["message"])

    def test_lost_confirmation_can_cancel_missing_target_then_choose_another_wiki(self):
        code, _, _ = self.invoke(terminal=str(self.wiki) + "\n")
        self.assertEqual(code, 3)
        self.mapping.unlink()
        code, text, _ = self.invoke(["--cancel"], terminal="y\n")
        self.assertEqual(code, 0, text)
        self.assertIn(str(self.wiki), text)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        other = self.base / "다른 WIKI"
        other.mkdir()
        (other / "map.json").write_text('{}', encoding="utf8")
        self.assertEqual(self.invoke(terminal=str(other) + "\ny\n")[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, other)

    def test_pending_cancel_enter_and_eof_do_not_change_plan(self):
        connect.prepare_request(self.root, str(self.wiki))
        before = self.files()
        for response, expected in [("\n", 4), ("", 3)]:
            with self.subTest(response=response):
                self.assertEqual(self.invoke(["--cancel"], terminal=response)[0], expected)
                self.assertEqual(self.files(), before)

    def test_pending_cancel_json_returns_reference_without_writing(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        before = self.files()
        code, result = self.request(["--cancel"])
        self.assertEqual(code, 3)
        self.assertEqual(result["plan_ref"], prepared.reference())
        self.assertEqual(self.files(), before)
        code, _ = self.request(["--apply"], {"plan_ref": result["plan_ref"], "decision": "cancelled",
                                             "evidence": {"channel": "agent", "response": "이 계획 취소"}})
        self.assertEqual(code, 4)
        self.assertIsNone(connect.read_pending_request(self.root))
        self.assertEqual(load_connection(self.root).wiki_root, self.old)

    def test_pending_cancel_without_plan_does_not_prepare_or_prompt(self):
        for initial in (False, True):
            with self.subTest(initial=initial):
                if initial:
                    self.path.unlink()
                before = self.files()
                self.assertEqual(self.invoke(["--cancel"], terminal="")[0], 0)
                self.assertEqual(self.files(), before)

    def test_pending_cancel_does_not_accept_a_new_path_or_initialization(self):
        for data in ({"wiki_root": str(self.wiki)}, {"initialize_local": True}, {"decision": "cancelled"}):
            with self.subTest(data=data):
                before = self.files()
                self.assertEqual(self.request(["--cancel"], data)[0], 2)
                self.assertEqual(self.files(), before)

    def test_pending_cancel_first_setup_preserves_source_without_handoff(self):
        prepared = self.initial()
        self.assertEqual(self.invoke(["--cancel"], terminal="y\n")[0], 0)
        self.assertFalse(self.path.exists())
        self.assertTrue(prepared.state_path.exists())
        self.assertIsNone(connect.read_pending_request(self.root))

    def test_pending_cancel_already_approved_does_not_discard_work(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        with patch.object(connect, "_apply_saved", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.apply(prepared)
        before = self.files()
        code, result = self.request(["--cancel"])
        self.assertEqual(code, 3)
        self.assertEqual(result["reason"], "connection_already_approved")
        self.assertEqual(self.files(), before)
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.wiki)

    def test_pending_cancel_cannot_overwrite_a_decision_made_during_confirmation(self):
        prepared = connect.prepare_request(self.root, str(self.wiki))
        def decide(*args, **kwargs):
            self.apply(prepared)
            return "y", True
        with patch("oneploom.commands.connect.confirm", side_effect=decide):
            self.assertEqual(self.invoke(["--cancel"], terminal="y\n")[0], 3)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)

    def test_pending_cancel_handoff_in_progress_is_not_resumed(self):
        prepared = self.initial()
        with patch("oneploom.state.handoff_execution.copy_to_reserved_database", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.apply(prepared)
        before = self.files()
        code, result = self.request(["--cancel"])
        self.assertEqual(code, 1)  # 빈 인계 대상 DB는 읽기 오류를 유지하며 자동 재개하지 않는다.
        self.assertEqual(result["reason"], "state_database_failed")
        self.assertEqual(self.files(), before)

    def test_pending_cancel_works_after_map_changes_without_approving_changed_scope(self):
        connect.prepare_request(self.root, str(self.wiki))
        self.mapping.write_text('{"changed":true}', encoding="utf8")
        self.assertEqual(self.invoke(["--cancel"], terminal="y\n")[0], 0)
        self.assertEqual(load_connection(self.root).wiki_root, self.old)
        self.assertEqual(self.mapping.read_text(encoding="utf8"), '{"changed":true}')

    def test_pending_cancel_received_handoff_is_preserved_until_resume(self):
        prepared = self.initial()
        with patch("oneploom.state.handoff_execution.release_handoff", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.apply(prepared)
        before = self.files()
        code, result = self.request(["--cancel"])
        self.assertEqual(code, 3)
        self.assertEqual(result["reason"], "handoff_pending")
        self.assertEqual(self.files(), before)
        self.assertEqual(connect.resume_connection(self.root).wiki_root, self.wiki)

    def test_pending_cancel_subprocess_uses_saved_plan_without_previous_output(self):
        connect.prepare_request(self.root, str(self.wiki))
        command = [sys.executable, "-B", "-X", "utf8", "-m", "oneploom.cli", "connect", "--project", str(self.root)]
        source = Path(__file__).resolve().parents[2]
        found = subprocess.run([*command, "--cancel", "--json"], capture_output=True, encoding="utf8", cwd=source, timeout=60)
        self.assertEqual(found.returncode, 3, found.stderr)
        request = {"plan_ref": json.loads(found.stdout)["plan_ref"], "decision": "cancelled", "evidence": self.evidence}
        saved = subprocess.run([*command, "--apply", "--input", "-", "--json"], input=json.dumps(request),
                               capture_output=True, encoding="utf8", cwd=source, timeout=60)
        self.assertEqual(saved.returncode, 4, saved.stderr)
        self.assertIsNone(connect.read_pending_request(self.root))

    def test_pending_cancel_does_not_touch_a_different_project_identity(self):
        connect.prepare_request(self.root, str(self.wiki))
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET project_identity=?", ("0" * 64,))
        before = self.files()
        code, result = self.request(["--cancel"])
        self.assertEqual(code, 3)
        self.assertEqual(result["reason"], "state_mismatch")
        self.assertEqual(self.files(), before)
