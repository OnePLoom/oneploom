"""준비 화면에서 선택한 값, 보류할 자료와 읽기·실행 경계를 대조한다."""

import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.codex.models import ModelCatalog, ModelOption
from oneploom.codex.model_context import ModelContext
from oneploom.commands.reconstruction_plan import choose_analysis
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.projects.connection import Connection
from oneploom.wiki.inspection import inspect_inputs
from tests.projects.fixtures import ConnectionFixture
from tests.test_cli import Terminal


CATALOG = ModelCatalog("chatgpt", True, (
    ModelOption("first", "first-engine", "First", ("suggested",), "suggested", True),
    ModelOption("second", "second-engine", "Second", ("small", "large"), "small", False),
    ModelOption("simple", "simple-engine", "Simple", (), None, False),
))


class PlanParsingTests(unittest.TestCase):
    def test_resolve_default_by_engine_and_decline_ambiguous_recommendation(self):
        args = parse_args(["reconstruct", "--plan", "--scope", ".", "--json"])
        for slug, effort, expected in [("second-engine", "large", ("second", "large")),
                                       ("second-engine", None, ("second", "small")),
                                       (None, None, ("first", "suggested"))]:
            context = ModelContext(slug, effort, "설정", "local")
            catalog = ModelCatalog("chatgpt", True, CATALOG.models, context)
            selected, needed = choose_analysis(catalog, args)
            self.assertIsNone(needed)
            self.assertEqual((selected["model_id"], selected["effort"]), expected)
        second = ModelOption("another", "other", "Other", (), None, True)
        for slug, models in [("gone", CATALOG.models), (None, (*CATALOG.models, second))]:
            context = ModelContext(slug, None, "설정", "local")
            selected, needed = choose_analysis(ModelCatalog("chatgpt", True, models, context), args)
            self.assertIsNone(selected)
            self.assertEqual(needed["required"], "model_id")
            self.assertNotIn("account_key", str(needed))

    def test_no_selection_overrides_or_implicit_read(self):
        for flags in (["--plan"], ["--model-id", "first"], ["--models", "--effort", "x"],
                      ["--preview", "--scope", ".", "--model-id", "first"],
                      ["--plan", "--scope", ".", "--inspect"],
                      ["--plan", "--scope", ".", "--model-id", ""],
                      ["--plan", "--scope", ".", "--effort", "small"],
                      ["--plan", "--scope", ".", "--model-id", "a", "--model-id", "b"],
                      ["--plan", "--scope", ".", "--model-id", "b", "--effort", "x", "--effort", "y"]):
            with self.subTest(flags=flags), self.assertRaises(Problem):
                parse_args(["reconstruct", *flags])


@unittest.skipUnless(os.name == "nt", "Windows 설치와 프로젝트 연결")
class PlanTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.connect_wiki(self.wiki, clear_codex=True)
        (self.root / ".gitignore").write_text("/.oneploom/\n")
        self.src = self.root / "실행 예제"
        self.src.mkdir()
        (self.src / "period.py").write_bytes(b"limit = 100\n")
        self.omit = self.src / "unused.py"
        self.omit.write_bytes(b"token = SYNTHETIC_VALUE")
        (self.wiki / "period.md").write_bytes(b"period\n")
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", path="period.md", scope="primary", role="contract"),
        ]})
        self.args = ["reconstruct", "--project", str(self.root), "--plan", "--scope", str(self.src),
                     "--exclude", str(self.omit), "--feature", "primary"]
        self.options = ["--model-id", "second", "--effort", "large"]
        self.lookup = self.enterContext(patch("oneploom.commands.reconstruct.read_model_catalog", return_value=CATALOG))
        self.discover = self.enterContext(patch("oneploom.commands.reconstruct.discover_codex"))
        self.inspect = self.enterContext(patch("oneploom.commands.reconstruct.inspect_inputs",
                                               wraps=inspect_inputs))

    def query(self, *flags, code=0, stream=None, terminal=False):
        before = self.files()
        output = Terminal() if terminal else io.StringIO()
        with patch("sys.stdin", stream if stream is not None else io.StringIO()), contextlib.redirect_stdout(output):
            status = main([*self.args, *flags])
        text = output.getvalue()
        self.assertEqual(status, code, text)
        self.assertEqual(self.files(), before)
        self.assertNotIn("SYNTHETIC_VALUE", text)
        self.assertNotIn(str(self.base), text)
        return json.loads(text) if "--json" in flags else text

    def test_plan_requires_a_unique_section_and_preserves_summary_boundary(self):
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", path="period.md", scope="primary", role="contract", section="승인")]})
        path = self.wiki / "period.md"
        for body, reason in (("# 보류", "section_missing"), ("# 승인\n# 승인", "section_duplicate")):
            with self.subTest(reason=reason):
                path.write_bytes(body.encode())
                result = self.query("--json", "--summary", *self.options, code=3)
                self.assertEqual(result["findings"], {reason: 1})
                self.assertEqual(result["status"], "needs_input")
                self.assertNotIn("current_input", result)
                self.assertEqual(result["checked"]["wiki"], 0)
                self.assertEqual(result["sections"], 0)
                for hidden in ("승인", "period.md", "candidates", "files"):
                    self.assertNotIn(hidden, str(result))
        path.write_bytes("# 승인\n후불\n# 기타".encode())
        result = self.query("--json", *self.options)
        self.assertEqual(result["sections"], 1)
        checked = next(item for item in result["files"] if item["root"] == "wiki")
        self.assertEqual(checked["sections"]["ranges"], [[1, 2]])
        self.assertNotIn("후불", str(result))

    def test_plan_reuses_the_allowed_common_code_and_selected_text_across_roles(self):
        common = self.root / "common"
        common.mkdir()
        (common / "period.py").write_bytes(b"rate = 5\n")
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", path="period.md", scope="common", role="contract"),
            dict(root="wiki", path="period.md", scope="primary", role="requirements", section="승인"),
            dict(root="wiki", path="period.md", scope="primary", role="contract", section="승인"),
            dict(root="wiki", path="period.md", scope="second", role="contract", section="보존")]})
        text = "단위\r\n# 승인\r\n승인 조건\r\n"
        full = (text + "# 보존\r\n보존 정책").encode("utf-8-sig")
        (self.wiki / "period.md").write_bytes(full)
        base = len(b"limit = 100\n")
        narrow = self.query("--json", *self.options)
        self.assertEqual(narrow["current_input"], {"bytes": base + len(text.encode()), "excerpts": 3})
        expanded = ["--scope", str(common), "--scope", str(common / "period.py"), *self.options]
        result = self.query("--json", "--summary", *expanded)
        self.assertEqual(result["bytes"], base + len(b"rate = 5\n") + len(full))
        selected = base + len(b"rate = 5\n") + len(text.encode())
        self.assertEqual(result["current_input"], {"bytes": selected, "excerpts": 4})
        output = self.query(*expanded)
        self.assertIn(f"선택 본문: {selected} bytes", output)
        for value in ("승인 조건", "보존 정책", "rate = 5"):
            self.assertNotIn(value, output + str(result))

    def test_empty_code_cannot_supply_a_requirement_source(self):
        (self.src / "period.py").write_bytes(b"")
        result = self.query("--json", *self.options, code=3)
        self.assertNotIn("current_input", result)
        self.assertIn("확인한 코드 자료가 없습니다", str(result["guidance"]))

    def test_model_and_effort_are_selected_from_the_same_list(self):
        result = self.query("--max-documents", "1", stream=Terminal("\n5\n2\n0\n2\n"), terminal=True)
        self.assertIn("기본값 없음", result)
        self.assertEqual(result.count("목록의 번호가 필요합니다."), 3)
        self.assertIn("Second (second) · 추론 강도: large", result)
        self.assertIn("실행 예제", result)
        self.assertIn("unused.py", result)
        self.assertIn("범위 내 핵심 문서 전체", result)
        self.assertIn("이번 착수 한도: 1개", result)
        self.assertIn("토큰", result)
        self.assertIn("요구사항", result)
        self.lookup.assert_called_once()
        self.inspect.assert_called_once()

    def test_machine_missing_input_is_not_interactive_or_authorized(self):
        tty = Terminal("1\n1\n")
        result = self.query("--json", "--summary", code=3, terminal=True, stream=tty)
        self.assertEqual(tty.tell(), 0)
        self.assertEqual((result["required"], result["status"]), ("model_id", "needs_input"))
        self.assertEqual([m["id"] for m in result["catalog"]["models"]], ["first", "second", "simple"])
        effort = self.query("--json", "--model-id", "second", code=3)
        self.assertEqual((effort["required"], effort["efforts"]), ("effort", ["small", "large"]))
        self.assertNotIn("catalog", effort)
        pipe = io.StringIO("1\n1\n")
        self.assertIn("--model-id", self.query(code=3, stream=pipe))
        self.assertEqual(pipe.tell(), 0)
        self.inspect.assert_not_called()

    def test_decline_interrupt_and_eof_never_start_inspection(self):
        for answer, code in (("N\n", 4), ("2\nq\n", 4), ("", 3), ("2\n", 3)):
            self.query(stream=Terminal(answer), terminal=True, code=code)
        with patch.object(Terminal, "readline", side_effect=KeyboardInterrupt):
            self.query(stream=Terminal(), terminal=True, code=4)
        self.inspect.assert_not_called()

    def test_noninteractive_matching_scope_effort_and_limit_without_paths(self):
        result = self.query("--json", "--summary", *self.options, "--document", "period.md",
                            "--max-documents", "1", "--", "--profile=chosen")
        self.assertEqual(self.lookup.call_args.args[2].profile, "chosen")
        self.assertEqual((result["stage"], result["status"]), ("plan", "checked"))
        self.assertEqual(result["checked"], {"code": 1, "wiki": 1})
        self.assertEqual(result["wiki_references"],
                         {"features": 1, "unresolved_contracts": 0, "unresolved_requirements": 1})
        self.assertEqual(result["bytes"], len(b"limit = 100\nperiod\n"))
        self.assertEqual((result["analysis"]["model_id"], result["analysis"]["model"],
                          result["analysis"]["effort"]), ("second", "second-engine", "large"))
        self.assertEqual(result["analysis"]["quality"], "not_verified")
        self.assertEqual(result["tokens"], "unknown")
        self.assertEqual(result["targets"]["selected_count"], 1)
        self.assertEqual(result["targets"]["max_documents"], 1)
        for private in ("period.md", "실행 예제", "unused.py", "chosen", "primary"):
            self.assertNotIn(private, json.dumps(result, ensure_ascii=False))
        self.assertIn("별도 동의", result["conditions"])

    def test_no_effort_choice_for_model_without_levels_and_explicit_history(self):
        result = self.query("--json", "--model-id", "simple", "--history", "1")
        self.assertIsNone(result["analysis"]["effort"])
        self.assertNotIn("history", result)
        self.assertNotIn("changes", result)
        self.assertIn("조회할 Git 이력이 없어", result["history_notice"])
        self.assertEqual(result["targets"]["goal"], "all_core")
        self.assertIsNone(result["targets"]["max_documents"])

    def test_unknown_values_cannot_fall_back_to_first_or_recommended(self):
        for options, reason in ((["--model-id", "gone"], "codex_model_selection_required"),
                                (["--model-id", "second", "--effort", "gone"], "codex_effort_selection_required"),
                                (["--model-id", "simple", "--effort", "small"], "codex_effort_selection_required")):
            result = self.query("--json", *options, code=3)
            self.assertEqual(result["reason"], reason)
            self.assertNotIn("project_root", result)
        self.inspect.assert_not_called()

    def test_unconsumed_runtime_options_are_not_silently_ignored(self):
        for forwarded in (["--profile=a", "--profile=b"], ["--model=x"], ["--sandbox=read-only"], ["--profile="]):
            result = self.query("--json", *self.options, "--", *forwarded, code=2)
            self.assertEqual(result["reason"], "invalid_plan_options")
        self.discover.assert_not_called()

    def test_other_windows_context_never_retries_or_opens_sources(self):
        self.lookup.side_effect = Problem("codex_user_context_required", "원래 환경에서 확인하세요.", 3)
        result = self.query("--json", *self.options, code=3)
        self.assertEqual(result["reason"], "codex_user_context_required")
        self.assertEqual(result["required"], "user_context")
        self.assertEqual(result["stage"], "models")
        self.assertFalse({"catalog", "analysis", "checked", "files", "project_root"} & result.keys())
        self.lookup.assert_called_once()
        self.inspect.assert_not_called()

    def test_failed_query_keeps_auth_and_sources_separate_and_gives_next_action(self):
        self.lookup.side_effect = Problem("codex_query_failed", "SYNTHETIC_VALUE", 3)
        result = self.query("--json", *self.options, code=3)
        self.assertEqual(result["required"], "model_catalog")
        self.assertEqual(result["reason"], "codex_query_failed")
        self.assertEqual(result["status"], "needs_input")
        self.assertIn("--models", result["message"])
        self.assertIn("--inspect", result["message"])
        self.assertNotIn("analysis", result)
        self.lookup.assert_called_once()
        self.inspect.assert_not_called()
        profile = self.query("--json", *self.options, "--", "--profile=chosen", code=3)
        self.assertIn("--profile", profile["message"])
        self.assertNotIn("chosen", profile["message"])
        self.assertNotIn("--models", profile["message"])
        self.assertEqual(self.lookup.call_count, 2)
        self.inspect.assert_not_called()
        self.lookup.side_effect = Problem("codex_login_required", "로그인이 필요합니다.", 3)
        result = self.query("--json", code=3)
        self.assertEqual(result["reason"], "codex_login_required")
        self.assertNotIn("catalog", result)

    def test_suspect_names_are_not_echoed_in_the_plan(self):
        path = self.root / "token=SYNTHETIC_VALUE.py"
        path.write_bytes(b"print(1)")
        result = self.query("--json", *self.options, "--scope", str(path), code=3)
        self.assertIn("sensitive_content", result["findings"])
        self.assertNotIn(path.name, str(result))
        self.assertNotIn("scope", result)
        local = self.query(*self.options, "--scope", str(path), code=3)
        self.assertIn("(경로 생략)", local)
        self.assertNotIn(path.name, local)

    def test_changed_connection_does_not_use_a_different_wiki(self):
        with patch("oneploom.commands.reconstruct.load_connection",
                   side_effect=[Connection(self.wiki, None), Connection(self.old, None)]):
            result = self.query("--json", *self.options, code=3)
        self.assertEqual(result["reason"], "connection_changed")
        self.inspect.assert_not_called()

    def test_sensitive_content_or_no_eligible_code_never_looks_ready(self):
        (self.src / "period.py").write_bytes(b"token = SYNTHETIC_VALUE")
        result = self.query("--json", *self.options, code=3)
        self.assertIn("sensitive_content", result["findings"])
        self.assertEqual(result["status"], "needs_input")
        result = self.query("--json", *self.options, "--exclude", str(self.src), code=3)
        self.assertEqual(result["checked"]["code"], 0)
        self.assertTrue(result["guidance"])
