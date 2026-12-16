from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.harness import hooks
from oneploom.updates import host
from oneploom.updates.comparison import DETACH, HOOKS, OPERATION


class HostVerificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("project")
        team = {"eventName": "sessionStart", "handlerType": "command", "command": "oneploom followup session-start",
                "sourcePath": str(self.root / ".codex/config.toml"), "matcher": "startup",
                "isManaged": False, "enabled": True, "trustStatus": "trusted"}
        owned = hooks.missing({"SessionStart": [team]})
        self.items = [team] + [dict(team, eventName=event, sourcePath=str(self.root / HOOKS),
                                   matcher=group["matcher"], command=group["hooks"][0]["command"])
                               for event, group in owned.items()]
        self.plan = SimpleNamespace(operation=OPERATION, source={"hooks": owned},
                                    origin=SimpleNamespace(assets={}, hook_entries=owned))
        self.enterContext(patch.object(host, "discover_codex"))
        self.enterContext(patch.object(host, "load_connection"))
        session = self.enterContext(patch.object(host, "MetadataSession"))
        session.return_value.__enter__.return_value.request.return_value = {
            "data": [{"cwd": str(self.root), "errors": [], "hooks": self.items, "skills": []}]}

    def test_update_requires_all_cases_and_checks_owned_source(self):
        for previous in (True, False):
            host.verify_host(self.root, self.plan, previous=previous)
        for change in ({"matcher": "resume|fork"}, {"matcher": "*"}, {"trustStatus": "untrusted"},
                       {"sourcePath": self.items[0]["sourcePath"]}, {"enabled": False}):
            with self.subTest(change=change), patch.dict(self.items[1], change), self.assertRaises(Problem):
                host.verify_host(self.root, self.plan, previous=False)

    def test_detach_distinguishes_team_matcher_from_installed_matcher(self):
        self.plan.operation = DETACH
        self.items[0]["sourcePath"] = str(self.root / HOOKS)
        host.verify_host(self.root, self.plan, previous=True)
        with self.assertRaises(Problem):
            host.verify_host(self.root, self.plan, previous=False)
        del self.items[1:]
        host.verify_host(self.root, self.plan, previous=False)
