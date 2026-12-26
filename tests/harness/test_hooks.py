import json
from pathlib import Path
import unittest
from unittest.mock import patch

from oneploom.codex.metadata import listing
from oneploom.errors import Problem
from oneploom.harness import bundle, hooks, host


def group(matcher, command="oneploom followup session-start", **options):
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command, **options}]}


def settings(*groups):
    return json.dumps({"hooks": {"SessionStart": groups}}).encode()


class HookTests(unittest.TestCase):
    def test_compact_reminder_does_not_require_a_second_command_or_modify_team_hooks(self):
        fresh = json.loads(bundle.hooks(None, None))["hooks"]
        self.assertEqual(set(fresh), {"PreCompact", "SessionStart"})
        self.assertIn("compact", fresh["SessionStart"][0]["matcher"].split("|"))
        team = group("manual", "team")
        prior = group("manual|auto", "oneploom followup post-compact")
        existing = json.dumps({"hooks": {"PostCompact": [team, prior]}}).encode()
        installed = bundle.hooks(existing, None)
        self.assertEqual(json.loads(installed)["hooks"]["PostCompact"], [team, prior])
        self.assertEqual(hooks.missing({}, owned={"PostCompact"})["PostCompact"], prior)
        with self.assertRaises(Problem):
            hooks.missing({"PostCompact": [prior, prior]})

    def test_only_uncovered_cases_added_and_repeat_has_no_changes(self):
        first = group("^(startup|clear)$")
        second = group("resume", "team", commandWindows='"C:\\Program Files\\OnepLoom\\oneploom.exe" followup session-start')
        original = settings(first, second)
        result = bundle.hooks(original, None)
        self.assertEqual(json.loads(result)["hooks"]["SessionStart"], [first, second, group("compact|fork")])
        self.assertEqual(bundle.hooks(result, None), result)
        entries = bundle.added_hooks({".codex/hooks.json": (None, original)}, {".codex/hooks.json": result})
        self.assertEqual(entries["SessionStart"], group("compact|fork"))

    def test_disabled_ambiguous_overlapping_or_wrong_modes_do_not_get_another_handler(self):
        for initial in ([group("startup"), group("resume|startup")], [group("(", "oneploom followup session-start")],
                        [group(".*", "oneploom followup pre-compact")], [group("startup", enabled=False)],
                        [group("*", **{"async": True})], [group("*", "oneploom followup session-start --project other")],
                        [group("startup", "cmd /c oneploom followup session-start")],
                        [group("resume", "python -m oneploom.cli followup session-start")]):
            with self.subTest(initial=initial), self.assertRaises(Problem) as caught:
                bundle.hooks(settings(*initial), None)
            self.assertEqual(caught.exception.reason, "hooks_conflict")
        with self.assertRaises(Problem):
            bundle.hooks(None, b"[features]\nhooks=false")

    def test_win_override_and_custom_format_are_preserved(self):
        original = (b'\xef\xbb\xbf{\r\n\t"options"  : [42,{"note":"}"}],\r\n\t"hooks": { "SessionStart" : ['
                    b'{"hooks":[{"type":"command","command":"oneploom followup session-start",'
                    b'"commandWindows":"user-action"}]}] }\r\n}\r\n')
        saved = bundle.hooks(original, None)
        self.assertTrue(saved.startswith(original.split(b"] }")[0]))
        self.assertEqual(saved.count(b"\r\n"), original.count(b"\r\n"))
        entries = json.loads(saved)["hooks"]["SessionStart"]
        self.assertEqual(entries[1], group("startup|resume|clear|compact|fork"))
        self.assertEqual(bundle.hooks(saved, None), saved)

    def test_trust_in_config_is_not_a_registration_in_hooks_json(self):
        config = b'[hooks.state.existing]\ntrusted_hash="reviewed"'
        saved = bundle.hooks(None, config)
        self.assertEqual(saved, bundle.hooks(None, None))
        self.assertEqual(bundle.hooks(saved, config), saved)
        with self.assertRaises(Problem):
            bundle.hooks(b'{"hooks":{"state":{}}}', None)

    def test_all_matching_and_split_sources_are_reused(self):
        for matcher in ("*", "", ".*", "^(?:startup|clear|resume|fork|compact)$"):
            existing = group(matcher)
            result = bundle.hooks(settings(existing), None)
            self.assertEqual(json.loads(result)["hooks"]["SessionStart"], [existing])
        config = (b'[[hooks.SessionStart]]\nmatcher="startup|clear"\n[[hooks.SessionStart.hooks]]\n'
                  b'type="command"\ncommand="user"\ncommand_windows="oneploom followup session-start"')
        given = settings(group("resume|compact|fork"))
        result = bundle.hooks(given, config)
        self.assertEqual(json.loads(result)["hooks"]["SessionStart"], json.loads(given)["hooks"]["SessionStart"])
        self.assertEqual(bundle.hooks(result, config), result)


class HostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("work")
        self.directory = self.root / ".codex"
        self.entry = {"eventName": "sessionStart", "command": "oneploom followup session-start",
                      "handlerType": "command", "matcher": "startup", "isManaged": False,
                      "enabled": True, "trustStatus": "trusted", "sourcePath": str(self.directory / "hooks.json")}

    def registered_host(self):
        session = self.enterContext(patch.object(host, "MetadataSession"))
        reader = session.return_value.__enter__.return_value
        self.hook_list = {"cwd": str(self.root), "errors": [], "warnings": [], "hooks": []}
        self.skill_list = {"cwd": str(self.root), "errors": [], "skills": []}
        self.responses = {"config/read": {"config": {}}, "configRequirements/read": {"requirements": None},
                          "hooks/list": {"data": [self.hook_list]}, "skills/list": {"data": [self.skill_list]}}
        reader.request.side_effect = lambda method, *_: self.responses[method]
        return reader

    def test_two_sources_advisory_only_when_both_loaded(self):
        inline = self.directory / "config.toml"
        advisory = (f"loading hooks from both {self.directory / 'hooks.json'} and {inline}; "
                    "prefer a single representation for this layer")
        items = [self.entry, dict(self.entry, matcher="resume|clear|compact|fork", sourcePath=str(inline))]
        response = {"cwd": str(self.root), "hooks": items, "errors": [], "warnings": [advisory]}
        with patch("oneploom.harness.host.MetadataSession") as session:
            reader = session.return_value
            reader.request.return_value = {"data": [response]}
            loaded = listing(reader, self.root, "hooks")
            self.assertNotIn("SessionStart", hooks.missing(host.registrations(self.root, loaded, require_trust=True)))
            for changes in ({"hooks": items[:1]}, {"warnings": [advisory, "other"]}, {"errors": ["wrong"]},
                            {"warnings": ""}, {"errors": False}):
                reader.request.return_value = {"data": [dict(response, **changes)]}
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    listing(reader, self.root, "hooks")

    def test_preflight_checks_same_name_and_other_sources_without_running_commands(self):
        expected = hooks.missing({"SessionStart": [self.entry]})
        reader = self.registered_host()
        items, skills = self.hook_list["hooks"], self.skill_list["skills"]
        items.append(self.entry)
        host.check_installation(("codex",), self.root, (), expected)
        skills.append({"path": "other/SKILL.md", "name": "oneploom-docs", "enabled": True})
        with self.assertRaises(Problem):
            host.check_installation(("codex",), self.root, (), expected)
        skills.clear()
        for change in ({"enabled": False}, {"isManaged": True}, {"sourcePath": "other/hooks.json"},
                       {"matcher": "resume"}, {"command": "oneploom followup post-compact"}):
            items[:] = [dict(self.entry, **change)]
            with self.subTest(change=change), self.assertRaises(Problem):
                host.check_installation(("codex",), self.root, (), expected)
        self.assertEqual({call.args[0] for call in reader.request.call_args_list},
                         {"config/read", "configRequirements/read", "hooks/list", "skills/list"})

    def test_managed_only_policy_and_unavailable_profile_do_not_retry_with_default_settings(self):
        with patch("oneploom.harness.host.MetadataSession") as session:
            reader = session.return_value.__enter__.return_value
            reader.request.return_value = {"config": {}, "requirements": {"allowManagedHooksOnly": True}}
            with self.assertRaisesRegex(Problem, "관리자"):
                host.check_installation(("codex",), self.root, (), {})
            session.reset_mock()
            reader.request.side_effect = Problem("codex_query_failed", "test")
            with self.assertRaisesRegex(Problem, "프로필"):
                host.check_installation(("codex",), self.root, ("--profile=team",), {})
            session.assert_called_once_with(("codex",), self.root, arguments=("--profile=team",))

    def test_disabled_project_instructions_stop_before_the_first_analysis(self):
        reader = self.registered_host()
        self.responses["config/read"]["config"] = {"project_doc_max_bytes": 0}
        with self.assertRaisesRegex(Problem, "project_doc_max_bytes"):
            host.check_installation(("codex",), self.root, (), hooks.missing({}))
        self.assertEqual(reader.request.call_count, 1)

    def test_invisible_project_hooks_point_to_review_without_assuming_a_trust_decision(self):
        self.registered_host()
        with self.assertRaises(Problem) as caught:
            host.check_installation(("codex",), self.root, (), None)
        self.assertEqual(caught.exception.reason, "harness_host_unverified")
        self.assertIn("같은 프로필", str(caught.exception))
        self.assertIn("/hooks", str(caught.exception))
        self.assertIn("/skills", str(caught.exception))

    def test_missing_optional_settings_and_unreadable_policy_are_distinct(self):
        self.registered_host()
        expected = hooks.missing({})
        for policy in (None, {}, {"allowManagedHooksOnly": False, "extra": True}):
            with self.subTest(policy=policy):
                self.responses["configRequirements/read"]["requirements"] = policy
                self.assertEqual(host.check_installation(("codex",), self.root, (), expected), [])
        for features, policy in (([], None), ({"hooks": 0}, None), (None, []),
                                 (None, {"allowManagedHooksOnly": 0})):
            with self.subTest(features=features, policy=policy):
                self.responses["config/read"]["config"] = {"features": features}
                self.responses["configRequirements/read"]["requirements"] = policy
                with self.assertRaises(Problem) as caught:
                    host.check_installation(("codex",), self.root, (), expected)
                self.assertEqual(caught.exception.reason, "harness_host_unverified")

    def test_incomplete_registration_is_not_an_empty_list(self):
        self.registered_host()
        expected = hooks.missing({})
        self.assertEqual(host.check_installation(("codex",), self.root, (), expected), [])
        for kind, entry in (("hooks", self.hook_list), ("skills", self.skill_list)):
            for key in tuple(entry):
                with self.subTest(kind=kind, field=key), patch.dict(entry):
                    del entry[key]
                    with self.assertRaises(Problem) as caught:
                        host.check_installation(("codex",), self.root, (), expected)
                    self.assertEqual(caught.exception.reason, "harness_host_unverified")

    def test_unreadable_registration_cannot_hide_among_valid_entries(self):
        expected = hooks.missing({"SessionStart": [self.entry]})
        self.registered_host()
        hook = dict(self.entry, command="echo ready", extra=True)
        skill = {"name": "team-docs", "path": "other/SKILL.md", "enabled": True}
        self.hook_list["hooks"] = [self.entry, hook]
        self.skill_list["skills"] = [skill]
        self.assertEqual(host.check_installation(("codex",), self.root, (), expected), [])

        for item, changes in ((hook, {"handlerType": None, "command": self.entry["command"]}),
                              (hook, {"command": " "}), (skill, {"name": []}), (skill, {"path": ""})):
            with self.subTest(changes=changes), patch.dict(item, changes):
                with self.assertRaises(Problem) as caught:
                    host.check_installation(("codex",), self.root, (), expected)
                self.assertEqual(caught.exception.reason, "harness_host_unverified")

    def test_registration_flags_must_be_booleans(self):
        expected = hooks.missing({"SessionStart": [self.entry]})
        skill = {"name": "oneploom-docs", "path": str(self.root / bundle.BASE_SKILLS["docs"]), "enabled": True}
        other = {**self.entry, "handlerType": "prompt", "extra": "new"}
        del other["command"]
        self.registered_host()
        self.hook_list["hooks"] = [other, self.entry]
        self.skill_list["skills"] = [skill]
        self.assertEqual(host.check_installation(("codex",), self.root, (), expected), [])
        for item, change in ((skill, {"enabled": "false"}), (self.entry, {"isManaged": 0}),
                             (self.entry, {"async": 0})):
            with self.subTest(change=change), patch.dict(item, change):
                with self.assertRaises(Problem) as caught:
                    host.check_installation(("codex",), self.root, (), expected)
                self.assertEqual(caught.exception.reason, "harness_host_unverified")

    def test_discovery_does_not_authorize_a_hook(self):
        items = [dict(self.entry, trustStatus="untrusted")]
        self.assertTrue(host.registrations(self.root, items, require_trust=False))
        with self.assertRaises(Problem) as caught:
            host.registrations(self.root, items, require_trust=True)
        self.assertEqual(caught.exception.reason, "update_hook_review")
