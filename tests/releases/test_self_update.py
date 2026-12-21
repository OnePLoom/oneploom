"""계정과 현재 하네스의 선택을 분리한다. 실제 등록 교체는 설치 통합 검사에서 수행한다."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from oneploom import cli
from oneploom.commands import self_update
from oneploom.errors import Problem
from oneploom.releases.catalog import Asset


class Terminal(io.StringIO):
    def isatty(self):
        return True


class UpdateCommands(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(self_update, "__version__", "1.1.0"))
        self.asset = Asset("1.2.0", 1, 100, "a" * 64, True)
        self.select = self.enterContext(patch.object(self_update, "select_release", return_value=self.asset))
        self.account = self.enterContext(patch.object(self_update, "_pending_account_version", return_value=None))
        self.enterContext(patch.object(self_update, "registration_root", return_value=Path.cwd()))
        self.cleanup = self.enterContext(patch.object(self_update, "cleanup_registration", return_value={"status": "complete"}))
        self.open = self.enterContext(patch.object(self_update, "open_manager"))
        self.manager = self.open.return_value.__enter__.return_value
        self.manager.return_value = 0
        self.root = Path.cwd()
        self.project = self.enterContext(patch.object(self_update, "_project", return_value=(self.root, None)))
        self.origin = self.enterContext(patch.object(self_update, "origin",
                                                     return_value=SimpleNamespace(versions={"harness": "1.0.0"})))

    def invoke(self, *args):
        with patch("sys.stdin", Terminal()), redirect_stdout(Terminal()) as output:
            code = cli.main(["update", *args])
        return code, output.getvalue()

    def test_check_only_and_failed_check_do_not_touch_registration_or_project(self):
        code, output = self.invoke("--check", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["status"], "available")
        self.assertTrue(json.loads(output)["newer_major"])
        self.select.side_effect = Problem("release_unavailable", "확인 실패", 3)
        code, output = self.invoke("--check", "--json")
        self.assertEqual((code, json.loads(output)["reason"]), (3, "release_unavailable"))
        self.open.assert_not_called()
        self.account.assert_not_called()
        self.project.assert_not_called()
        self.cleanup.assert_not_called()

    def test_account_and_project_use_one_package_in_order(self):
        self.manager.side_effect = [0, 4]
        self.assertEqual(self.invoke()[0], 4)
        self.open.assert_called_once_with(self.asset)
        self.assertEqual(self.manager.call_args_list, [call("command", "update"), call("update", "--project", str(self.root))])

    def test_interrupted_account_uses_original_version_and_cancellation_stops_here(self):
        self.account.return_value = "1.2.0"
        self.manager.return_value = 4
        self.assertEqual(self.invoke()[0], 4)
        self.select.assert_called_once_with(pending="1.2.0")
        self.project.assert_not_called()
        self.manager.assert_called_once_with("command", "update")

    def test_outside_project_and_when_already_at_or_above_release(self):
        self.project.return_value = None, None
        self.assertEqual(self.invoke()[0], 0)
        self.manager.assert_called_once_with("command", "update")
        self.open.reset_mock()
        for version in ("1.1.0", "1.0.0"):
            self.select.return_value = Asset(version, 1, 100, "a" * 64, False)
            self.assertEqual(self.invoke()[0], 0)
        self.open.assert_not_called()
        self.cleanup.assert_called_once()
        self.assertTrue(self.cleanup.call_args.kwargs["pending_only"])

    def test_project_offer_checks_each_installed_component_after_account_update(self):
        self.select.return_value = Asset("1.1.0", 1, 100, "a" * 64, False)
        for base, git, offer in (("1.0.0", "1.1.0", True), ("1.1.0", "1.0.0", True),
                                 ("1.0.0", "1.2.0", False), ("1.1.0", "1.1.0", False)):
            with self.subTest(base=base, git=git):
                self.manager.reset_mock()
                self.origin.return_value.versions = {"harness": base, "git": git}
                self.assertEqual(self.invoke()[0], 0)
                self.assertEqual(self.manager.call_args_list, [call("update", "--project", str(self.root))] if offer else [])

    def test_project_can_catch_up_after_account_and_resume_without_switching_version(self):
        self.select.return_value = Asset("1.1.0", 1, 100, "a" * 64, False)
        self.assertEqual(self.invoke()[0], 0)
        self.manager.assert_called_once_with("update", "--project", str(self.root))
        self.project.return_value = self.root, SimpleNamespace(details={"release": {"version": "1.1.0"}})
        self.assertEqual(self.invoke()[0], 3)
        for action in ("--retry", "--restore"):
            self.assertEqual(self.invoke(action)[0], 0)
            self.select.assert_called_with(pending="1.1.0")
            self.manager.assert_called_with("update", "--project", str(self.root), action)

    def test_no_implicit_lookup_or_unattended_write(self):
        with redirect_stdout(Terminal()):
            with self.assertRaises(SystemExit) as help_exit:
                cli.main(["--help"])
            self.assertEqual(help_exit.exception.code, 0)
            self.assertEqual(self.invoke("--json")[0], 2)
            with patch("sys.stdin", io.StringIO()):
                self.assertEqual(cli.main(["update"]), 3)
        self.select.assert_not_called()
        self.open.assert_not_called()
