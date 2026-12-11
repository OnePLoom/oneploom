"""실제 Windows 프로세스의 강제 종료, 잠금과 완료 후 재개를 검사한다."""

import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

from oneploom.errors import Problem
from oneploom.installation.execution import execute_registration
from oneploom.installation.cleanup import remove_environment
from oneploom.installation.planning import confirm_request, pending_plan, prepare_request
from oneploom.installation.registration import read_registration
from oneploom.platforms.windows.environment import read_user_path
from tests.installation.fixtures import RegistrationFixture


class ProcessRecoveryTests(RegistrationFixture, unittest.TestCase):
    def approve(self, operation):
        plan = prepare_request(operation, self.wheel, **self.options)
        return confirm_request(plan.reference(), operation=operation, decision="approved",
                               evidence={"channel": "terminal", "response": "y"})[0]

    def interrupt_worker(self, boundary):
        config = self.area / "worker.json"
        config.write_text(json.dumps({"registry": self.registry_name, "area": str(self.area), "boundary": boundary}), encoding="utf-8")
        source = Path(__file__).resolve().parents[2]
        child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-m", "tests.installation.crash_worker", str(config)],
                                 cwd=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            deadline = time.monotonic() + 180
            while not (self.area / "worker-ready").exists():
                if child.poll() is not None:
                    self.fail("worker exited before boundary: " + child.communicate()[1])
                if time.monotonic() >= deadline:
                    self.fail("worker did not reach boundary")
                time.sleep(0.05)
            with self.assertRaises(Problem) as caught:
                prepare_request("install", self.wheel, **self.options)
            self.assertEqual(caught.exception.reason, "state_busy")
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=30)
        self.assertNotEqual(child.returncode, 0)

    def test_killed_after_path_write_resumes_without_duplicate_environment(self):
        plan = self.approve("install")
        self.interrupt_worker("path")
        environments = list((self.root / "envs").iterdir())
        self.assertEqual(pending_plan(self.root).journal.task_id, plan.journal.task_id)
        self.assertEqual(pending_plan(self.root).review.sha256, plan.review.sha256)
        self.assertEqual(execute_registration(plan)["status"], "completed")
        self.assertEqual(list((self.root / "envs").iterdir()), environments)
        self.assertEqual(read_user_path().value.count(str(self.root / "bin")), 1)
        self.assertIsNone(pending_plan(self.root))

    def test_killed_after_cleanup_delete_retries_only_cleanup(self):
        plan = self.approve("install")
        self.interrupt_worker("cleanup")
        self.assertIsNone(pending_plan(self.root))
        effects = plan.journal.effects()
        environments = list((self.root / "envs").iterdir())
        result = execute_registration(plan)
        self.assertTrue(result["previously_completed"])
        self.assertEqual(result["cleanup"]["status"], "complete", result)
        self.assertEqual(plan.journal.effects(), effects)
        self.assertEqual(list((self.root / "envs").iterdir()), environments)
        self.assertEqual(list(self.root.glob("*.before")), [])

    def test_killed_after_removal_commit_finishes_detach_and_keeps_retained_report(self):
        execute_registration(self.approve("install"))
        registered, _ = read_registration(self.root)
        note = self.root / registered["current"]["environment"] / "keep.txt"
        note.write_text("user file", encoding="utf-8")
        plan = self.approve("remove")
        self.interrupt_worker("complete")
        self.assertIsNotNone(plan.journal.record()["completed_at"])
        before = read_user_path()
        result = execute_registration(plan)
        self.assertEqual(len(result["retained_environments"]), 1)
        self.assertFalse(result["previously_completed"])
        self.assertEqual(read_user_path(), before)
        self.assertEqual(note.read_text(), "user file")
        self.assertIsNone(read_registration(self.root)[0])
        replay = execute_registration(plan)
        self.assertTrue(replay["previously_completed"])
        self.assertEqual(replay["retained_environments"], result["retained_environments"])

    def test_running_python_environment_is_kept_and_can_be_removed_after_exit(self):
        plan = self.approve("install")
        execute_registration(plan)
        effect = next(e for e in plan.journal.effects() if e["kind"] == "environment" and e["result"].get("inventory"))
        environment = self.root / effect["intent"]["relative"]
        child = subprocess.Popen([str(environment / "Scripts/python.exe"), "-I", "-B", "-c",
                                  "import sys; print('ready', flush=True); sys.stdin.read()"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            result = remove_environment(environment, effect["result"]["inventory"])
            self.assertFalse(result["removed"], result)
            self.assertTrue(all((environment / name).exists() for name in effect["result"]["inventory"]["files"]))
        finally:
            child.communicate("", timeout=30)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(remove_environment(environment, effect["result"]["inventory"]), {"removed": True})
