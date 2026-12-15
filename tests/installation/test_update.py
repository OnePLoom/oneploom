"""새 Python 환경을 준비한 뒤 중단된 계정 갱신을 같은 패키지로 끝낸다."""

import hashlib
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.installation import execution, planning
from oneploom.installation.registration import read_registration
from oneploom.platforms.windows.environment import read_user_path
from tests.installation.fixtures import RegistrationFixture, make_wheel


class CommandUpdateTests(RegistrationFixture, unittest.TestCase):
    estimated_test_ms = 75_000

    def prepare(self, operation, version):
        wheel = make_wheel(self.area, version=version)
        options = {"wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "version": version}
        return planning.prepare_request(operation, wheel, **options), wheel, options

    def decide(self, plan, operation, decision):
        approved, _ = planning.confirm_request(plan.reference(), operation=operation, decision=decision,
                                               evidence={"channel": "terminal", "response": decision})
        return approved

    def test_resume_only_approved_version_and_never_downgrade(self):
        initial, first, previous = self.prepare("install", "1.0.1")
        execution.execute_registration(self.decide(initial, "install", "approved"))
        registered = read_registration(self.root)
        before = read_user_path()
        upgrade, wheel, selected = self.prepare("update", "1.1.0")
        self.decide(upgrade, "update", "cancelled")
        self.assertEqual(read_registration(self.root), registered)
        self.assertEqual(read_user_path(), before)
        for operation in ("repair", "install"):
            with self.assertRaises(Problem) as caught:
                planning.prepare_request(operation, wheel, **selected)
            self.assertEqual(caught.exception.reason, "environment_version_changed")

        plan = planning.prepare_request("update", wheel, **selected)
        approved = self.decide(plan, "update", "approved")
        publish = execution._publish

        def interrupt(journal, attempt, subject, *args, **kwargs):
            if subject == "command":
                raise KeyboardInterrupt
            return publish(journal, attempt, subject, *args, **kwargs)

        with patch.object(execution, "_publish", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            execution.execute_registration(approved)
        self.assertEqual(read_registration(self.root)[0]["current"], registered[0]["current"])
        for changed in ({"version": "1.2.0"}, {"wheel_sha256": "0" * 64}):
            with self.assertRaises(Problem) as caught:
                planning.prepare_request("update", wheel, **(selected | changed))
            self.assertEqual(caught.exception.reason, "registration_release_changed")
        pending = planning.prepare_request("update", wheel, **selected)
        with patch.object(execution, "prepare_environment", side_effect=AssertionError("second environment")):
            result = execution.execute_registration(pending)
        self.assertEqual(read_user_path(), before)
        self.assertIn("1.1.0", subprocess.check_output([result["command"], "--version"], text=True))
        self.assertEqual(planning.prepare_request("update", wheel, **selected)["reason"], "command_ready")
        with self.assertRaises(Problem) as caught:
            planning.prepare_request("update", first, **previous)
        self.assertEqual(caught.exception.reason, "update_version")
        self.assertTrue(Path(result["command"]).is_file())
