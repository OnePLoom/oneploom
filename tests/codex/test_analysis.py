import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.codex import analysis, analysis_catalog
from oneploom.codex.discovery import CodexInstallation, InstallationKind
from oneploom.codex.options import RuntimeOptions
from oneploom.errors import Problem


class AnalysisPolicyTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = CodexInstallation(InstallationKind.NATIVE, Path("codex.exe"), ("codex.exe",))
        self.options = RuntimeOptions((), (), "project")
        self.config = {"features": dict.fromkeys(analysis._DISABLED, False), "web_search": "disabled",
                       "include_environment_context": False, "project_doc_max_bytes": 0}
        self.project = self.config
        self.hooks, self.skills, self.servers = [], [], []
        self.project_hooks = []
        self.requirements = iter(())
        self.commands = []
        factory = self.enterContext(patch("oneploom.codex.analysis.MetadataSession"))
        factory.return_value.__enter__.return_value.request.side_effect = self.metadata
        self.common = self.enterContext(patch("oneploom.codex.analysis._common_file",
                                              return_value=("AGENTS.md", "hash", "Write in Korean")))
        self.model = {"slug": "engine", "tool_mode": "code_mode_only", "multi_agent_version": "v2",
                      "experimental_supported_tools": ["tools"], "supports_search_tool": True,
                      "apply_patch_tool_type": "freeform", "base_instructions": "preserve",
                      "context_window": 10000}
        self.tools = []
        self.process = self.enterContext(patch("oneploom.codex.analysis.subprocess.run", side_effect=self.render))

    def metadata(self, method, params):
        if method == "config/read":
            return {"config": self.config if params["cwd"] == str(self.folder) else self.project}
        if method == "configRequirements/read":
            return {"requirements": next(self.requirements, None)}
        if method == "mcpServerStatus/list":
            return {"data": self.servers, "nextCursor": None}
        field = method.split("/")[0]
        cwd = params["cwds"][0]
        items = self.project_hooks if field == "hooks" and cwd != str(self.folder) else getattr(self, field)
        return {"data": [{"cwd": cwd, "errors": [], field: items}]}

    def render(self, cmd, **kwargs):
        self.commands.append(cmd)
        self.assertNotIn("exec", cmd)
        self.assertIn("project", cmd)
        if "models" in cmd:
            option = next((arg for arg in cmd if arg.startswith("model_catalog_json=")), None)
            data = json.loads(Path(json.loads(option.split("=", 1)[1])).read_text()) if option else {"models": [self.model]}
        else:
            data = [{"role": "user", "type": "message", "content": [{"text": text}]}
                    for text in ("Write in Korean", "oneploom-analysis-check")]
            if self.tools:
                data.insert(0, {"role": "developer", "type": "additional_tools", "tools": self.tools})
        return CompletedProcess(cmd, 0, json.dumps(data).encode())

    def inspect(self):
        return analysis.inspect_policy(self.cli, self.options, self.folder / "proj", self.folder / "wiki",
                                       self.folder, "engine")

    def test_selected_model_keeps_its_instructions_but_no_file_or_delegation_tools(self):
        policy = self.inspect()
        self.assertEqual(policy.instructions, ("Codex 공통 AGENTS.md",))
        model, = json.loads((self.folder / "analysis-model.json").read_text())["models"]
        for name in ("slug", "base_instructions", "context_window"):
            self.assertEqual(model[name], self.model[name])
        self.assertEqual(model["tool_mode"], "direct")
        self.assertIsNone(model["multi_agent_version"])
        self.assertFalse(model["experimental_supported_tools"])
        self.assertEqual(policy, self.inspect())
        self.assertNotIn("Write in Korean", repr(policy))

    def test_tool_overrides_and_ambiguous_runtime_never_proceed(self):
        for key, value in (("hooks", [{"enabled": True}]), ("skills", [{"enabled": True, "scope": "repo"}]),
                           ("servers", [{}]), ("tools", [{"name": "functions", "type": "namespace"}]),
                           ("project", dict(self.config, approval_policy="on-request"))):
            with self.subTest(key=key), patch.object(self, key, value), self.assertRaises(Problem):
                self.inspect()
        self.assertFalse(any("exec" in cmd for cmd in self.commands))

    def test_unknown_tool_settings_or_custom_catalog_are_preserved(self):
        for key, value in (("model_catalog_json", "user.json"), ("mcp_servers", {"x": {}}),
                           ("web_search", "live"), ("features", {}), ("include_environment_context", True)):
            with self.subTest(key=key), patch.dict(self.config, {key: value}), self.assertRaises(Problem):
                self.inspect()
        self.process.assert_not_called()

    def test_project_policy_cannot_disappear_when_analysing_in_a_different_directory(self):
        guard = {"enabled": True, "eventName": "preToolUse", "handlerType": "command",
                 "command": "verify_policy", "isManaged": False}
        guard.update(source="project", sourcePath=str(self.folder / "proj/.codex/hooks.json"))
        self.project_hooks = [guard]
        with self.assertRaises(Problem):
            self.inspect()
        self.process.assert_not_called()

    def test_only_hooks_outside_analysis_can_be_excluded_from_the_project(self):
        path = self.folder / "proj/.codex/hooks.json"
        entry = {"enabled": True, "source": "project", "eventName": "sessionStart", "handlerType": "command", "command": "team",
                 "isManaged": False, "matcher": "^resume$", "sourcePath": str(path)}
        self.project_hooks = [entry]
        first = self.inspect()
        entry["matcher"] = "fork|clear"
        self.assertNotEqual(first.environment, self.inspect().environment)
        self.process.reset_mock()
        for changes in ({"matcher": "*"}, {"matcher": "startup"}, {"matcher": "compact"},
                        {"matcher": "resume", "isManaged": True}, {"sourcePath": str(self.folder / "hooks.json")},
                        {"matcher": "manual|auto", "eventName": "preCompact"}, {"matcher": "(?i)resume"},
                        {"command": "oneploom followup session-start", "matcher": "startup", "async": True}):
            with self.subTest(changes=changes), patch.dict(entry, changes), self.assertRaises(Problem) as held:
                self.inspect()
            self.assertEqual(held.exception.reason, "analysis_policy_unverified")
            self.assertIn("--inspect", str(held.exception))
        self.process.assert_not_called()

    def test_trust_record_is_not_an_active_hook_and_must_match_in_both_locations(self):
        initial = self.inspect()
        state = {"state": {"project-hook": {"trusted_hash": "reviewed"}}}
        self.config["hooks"] = state
        approved = self.inspect()
        self.assertNotEqual(approved.environment, initial.environment)
        item = {"enabled": True, "source": "project", "eventName": "sessionStart", "handlerType": "command",
                "isManaged": False, "command": "oneploom followup session-start", "trustStatus": "trusted",
                "sourcePath": str(self.folder / "proj/.codex/hooks.json")}
        self.project_hooks = [item]
        self.assertNotEqual(self.inspect().environment, approved.environment)
        with patch.object(self, "hooks", [item]), self.assertRaises(Problem):
            self.inspect()
        for other in ({}, {"state": []}, {"state": {"project-hook": "invalid"}}):
            with self.subTest(other=other), patch.object(self, "project", dict(self.config, hooks=other)), self.assertRaises(Problem):
                self.inspect()

    @unittest.skipUnless(os.name == "nt", "Windows에서 실제 프로젝트 스크립트의 경로와 내용을 확인한다")
    def test_startup_review_follows_the_trusted_script_and_never_executes_it(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        script = root / ".codex/team.py"
        script.parent.mkdir()
        script.write_bytes(b"print('LOCAL_ONLY')")
        item = {"enabled": True, "source": "project", "eventName": "sessionStart", "handlerType": "command",
                "command": "python .codex/team.py", "isManaged": False, "async": False, "matcher": "startup",
                "sourcePath": str(script.parent / "hooks.json"), "trustStatus": "trusted",
                "key": "project-hook", "currentHash": "same-registration"}
        self.project_hooks = [item]

        def inspect():
            return analysis.inspect_policy(self.cli, self.options, root, root / "wiki", self.folder, "engine")

        first = inspect()
        self.assertEqual(first.chat_hooks, ("SessionStart (startup) · hooks.json · .codex/team.py",))
        self.assertNotIn("LOCAL_ONLY", repr(first))
        self.assertNotIn(str(root), repr(first))
        script.write_bytes(b"print('CHANGED')")
        current = inspect()
        self.assertNotEqual(first.fingerprint, current.fingerprint)
        self.assertNotEqual(first.environment, current.environment)
        self.assertEqual(current, inspect())
        self.assertTrue(all(cmd[0] == "codex.exe" for cmd in self.commands))
        for change in ({"isManaged": True}, {"trustStatus": "untrusted"}, {"async": True}, {"source": "user"},
                       {"command": "python ../team.py"}, {"command": "python .codex/team.py && other"},
                       {"command": "cmd /c python .codex/team.py"}, {"command": "python .codex/missing.py"},
                       {"matcher": "compact"}, {"eventName": "preCompact", "matcher": "auto"}):
            with self.subTest(change=change), patch.dict(item, change), self.assertRaises(Problem):
                inspect()
        os.link(script, root / "alias.py")
        with self.assertRaises(Problem):
            inspect()

    def test_inline_recovery_must_match_effective_command_and_other_settings(self):
        cmd = "oneploom followup pre-compact"
        handler = {"type": "command", "command": "other", "commandWindows": cmd}
        self.project = dict(self.config, hooks={"PreCompact": [{"matcher": "auto", "hooks": [handler]}]})
        entry = {"enabled": True, "source": "project", "eventName": "preCompact", "handlerType": "command", "command": cmd,
                 "isManaged": False, "matcher": "auto", "sourcePath": str(self.folder / "proj/.codex/config.toml")}
        self.project_hooks = [entry]
        self.inspect()
        with patch.dict(entry, {"enabled": False, "command": "team"}), patch.dict(handler, {"commandWindows": "team"}):
            self.assertFalse(self.inspect().chat_hooks)
            with patch.dict(handler, {"commandWindows": "changed"}), self.assertRaises(Problem):
                self.inspect()
        self.requirements = iter([{"allowManagedHooksOnly": True}, None])
        with self.assertRaises(Problem):
            self.inspect()
        with patch.dict(self.project, {"approval_policy": "different"}), self.assertRaises(Problem):
            self.inspect()
        with patch.dict(handler, {"commandWindows": "other"}), self.assertRaises(Problem):
            self.inspect()
        with patch.object(self, "project_hooks", []), self.assertRaises(Problem):
            self.inspect()

    def test_missing_common_instruction_or_changed_catalog_holds(self):
        self.common.return_value = ("AGENTS.md", "different", "Other rules")
        with self.assertRaises(Problem):
            self.inspect()
        self.model["slug"] = "replacement"
        with self.assertRaises(Problem):
            self.inspect()

    def test_only_stdin_contains_body_and_usage_gaps_stay_unknown(self):
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": '{"items":[]}'}}
        events = [{"type": "thread.started"}, {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "reasoning"}}, message,
                  {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": False}}]
        data = "\n".join(map(json.dumps, events)).encode()
        self.process.side_effect = None
        self.process.return_value = CompletedProcess([], 0, data)
        value, usage = analysis.analyze(self.cli, self.options, self.folder,
                                        {"model": "engine", "effort": "low"}, {}, b"SYNTHETIC_TEXT")
        self.assertEqual(value, {"items": []})
        self.assertEqual(usage, {"input_tokens": 9})
        self.assertEqual(self.process.call_args.kwargs["input"], b"SYNTHETIC_TEXT")
        self.assertNotIn("SYNTHETIC_TEXT", str(self.process.call_args.args))
        self.assertIn("--ephemeral", self.process.call_args.args[0])

    def test_malformed_duplicated_or_partial_responses_are_not_accepted(self):
        for data in (b'', b'{"type":"turn.started"}', b'{"type":"turn.completed"}',
                     b'{"type":"turn.started","type":"turn.completed"}',
                     b'{"type":"turn.started"}\n{"type":"item.completed","item":{"type":"command_execution"}}',
                     b'{"type":"turn.started"}\n{"type":"turn.started"}'):
            with self.subTest(data=data), self.assertRaises((Problem, ValueError)):
                analysis._response(data)
