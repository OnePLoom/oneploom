from contextlib import chdir, ExitStack, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile

from oneploom.commands import management, update
from oneploom.errors import Problem
from oneploom.harness import bundle
from oneploom.platforms.windows.files import protected_file
from oneploom.updates import execution
from tools.build_release import build_release
from .fixtures import DOCS, EVIDENCE, UpdateFixture


class Terminal(io.StringIO):
    def isatty(self):
        return True


class UpdateInputTests(unittest.TestCase):
    def test_rejects_empty_or_repeated_project_before_loading_a_release(self):
        for options in (["--project", "  "], ["--project", "first", "--project=second"]):
            with self.subTest(options=options):
                with self.assertRaises(Problem) as caught:
                    management.parse_args(["update", *options])
                self.assertEqual((caught.exception.code, caught.exception.reason), (2, "invalid_input"))


@unittest.skipUnless(os.name == "nt", "Windows 관리 ZIP")
class ReleaseUpdateTests(UpdateFixture, unittest.TestCase):
    def test_update_can_plan_a_missing_notice_while_another_project_reads_the_release(self):
        from tests.installation.fixtures import make_wheel

        # 이전 사본에는 설치기가 고지를 만든 기록이나 고지 파일이 없다.
        notice = self.root / bundle.NOTICE
        notice.parent.mkdir()
        notice.write_bytes(bundle.notice(None))
        with patch("oneploom.harness.installation.__version__", "0.9.0"):
            self.install()
        notice.unlink()
        wheel = make_wheel(self.base)
        archive = build_release(Path(__file__).resolve().parents[2], wheel, self.base / "dist")
        manager = self.base / "manager"
        with zipfile.ZipFile(archive) as package:
            package.extractall(manager)
        before = self.files()
        args = [sys.executable, "-I", "-B", "-X", "utf8", str(manager / "oneploom.py"),
                "update", "--check", "--json", "--project", str(self.root)]
        with ExitStack() as readers:
            for name in ("release.json", "LICENSE", wheel.name, "lib/oneploom/_version.py", "oneploom.py"):
                readers.enter_context(protected_file(manager / name, read_shared=True))
            result = subprocess.run(args, cwd=self.base, capture_output=True, timeout=45)
        plan = json.loads(result.stdout)
        self.assertEqual((result.returncode, plan["status"]), (0, "available"))
        self.assertEqual([change["path"] for change in plan["changes"]], [bundle.NOTICE])
        with protected_file(manager / "LICENSE", write=True):
            blocked = subprocess.run(args, cwd=self.base, capture_output=True, timeout=45)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertEqual(json.loads(blocked.stdout)["reason"], "file_busy")
        self.assertEqual(self.files(), before)


class ManagementFixture(UpdateFixture):
    def setUp(self):
        super().setUp()
        self.install()
        self.release = replace(self.release, root=self.base / "manager")
        self.enterContext(self.distribution({DOCS: self.original[DOCS] + b"\nUpdate\n"}))
        self.enterContext(patch.object(update, "load_release", return_value=self.release))
        self.host = self.enterContext(patch.object(execution, "verify_host"))

    def invoke(self, *options, answer=""):
        args = management.parse_args(["update", "--project", str(self.root), *options])
        output = Terminal()
        result, code = update.run(args, self.release, Terminal(answer), output)
        return code, result, output.getvalue()


@unittest.skipUnless(os.name == "nt", "Windows 관리 명령")
class ManagementTests(ManagementFixture, unittest.TestCase):
    def test_implicit_project_requires_a_worktree_at_the_call_site(self):
        def check_from(folder):
            with chdir(folder), redirect_stdout(io.StringIO()) as output:
                code = management.main(["update", "--check", "--json"], release_root=self.release.root)
            return code, json.loads(output.getvalue())

        self.release.root.mkdir()
        original = self.files()
        with patch.object(management, "load_release", return_value=self.release):
            code, missing = check_from(self.release.root)
            self.assertEqual((code, missing["status"]), (3, "needs_input"))
            self.assertEqual(missing["reason"], "project_not_found")
            self.assertIn("--project", missing["message"])
            code, found = check_from(self.root / ".agents")
            self.assertEqual((code, found["status"]), (0, "available"))
        self.assertEqual(original, self.files())
        self.host.assert_not_called()

    def test_enter_cancels_without_running_codex_then_explicit_yes_applies(self):
        notice = self.root / bundle.NOTICE
        notice.unlink()
        original = self.files()
        code, _, prompt = self.invoke(answer="\n")
        self.assertEqual(code, 4)
        self.assertIn("Enter=취소", prompt)
        self.assertIn("+Update", prompt)
        self.assertIn(bundle.NOTICE, prompt)
        self.assertIn("MIT", prompt)
        self.assertNotIn("Permission is hereby granted", prompt)
        self.assertEqual(original, self.files())
        self.host.assert_not_called()
        code, result, _ = self.invoke(answer="Y\n")
        self.assertEqual((code, result["status"]), (0, "applied"))
        self.assertEqual(notice.read_bytes(), bundle.notice(None))
        self.assertEqual(self.invoke("--check")[1]["status"], "current")

    def test_json_requires_exact_choice_and_closed_sessions_before_apply(self):
        original = self.files()
        _, plan, _ = self.invoke("--json", "--check")
        value = {"plan_ref": plan["plan_refs"]["apply"], "decision": "approved", "sessions_closed": True,
                 "evidence": EVIDENCE}
        for invalid in ({"sessions_closed": False}, {"plan_ref": "other"}, {"instructions_reviewed": True},
                        {"evidence": EVIDENCE | {"response": "n"}}):
            with self.assertRaises(Problem):
                self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(value | invalid))
        self.assertEqual(original, self.files())
        self.host.assert_not_called()
        self.assertEqual(self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(value))[0], 0)

    def test_untrusted_or_wrong_host_source_prevents_start(self):
        self.host.side_effect = Problem("update_hook_review", "검토 필요", 3)
        before = self.files()
        with self.assertRaises(Problem):
            self.invoke(answer="y\n")
        self.assertEqual(self.files(), before)


@unittest.skipUnless(os.name == "nt", "Windows 관리 명령")
class TeamInstructionsTests(ManagementFixture, unittest.TestCase):
    def install(self):
        # 이미 팀이 구성한 유효 지침은 설치기의 관리 구간이 아니다.
        self.guide = self.root / "AGENTS.override.md"
        self.team = b"# Team policy\r\n" + bundle.instructions().replace(b"## OnepLoom", b"## Team")
        self.guide.write_bytes(self.team)
        super().install()
        self.incoming = bundle.instructions().replace(b"## OnepLoom", b"## New OnepLoom").replace(
            "**글쓰기** ".encode(), "**글쓰기** Optional ".encode())
        self.enterContext(patch.object(bundle, "instructions", return_value=self.incoming))

    def test_terminal_separates_required_rules_from_edits_and_preserves_team_ownership(self):
        before = self.files()
        code, _, prompt = self.invoke(answer="\n")
        self.assertEqual(code, 4)
        self.assertIn("AGENTS.override.md", prompt)
        self.assertIn("+## New OnepLoom", prompt)
        self.assertIn("필수 동작", prompt)
        self.assertNotIn("Optional", prompt)
        self.assertNotIn("Team policy", prompt)
        self.assertEqual(before, self.files())
        self.host.assert_not_called()
        self.assertEqual(self.invoke(answer="y\n")[1]["status"], "applied")
        self.assertEqual(self.guide.read_bytes(), self.team)
        self.assertTrue((self.root / DOCS).read_bytes().endswith(b"Update\n"))
        self.assertNotIn("instruction_review", self.invoke("--check", "--json")[1])
        self.assertNotIn(self.guide.name, execution.inspect_detach(self.root).plan.after)

    def test_review_only_advances_basis_after_approval_and_is_not_a_same_version_override(self):
        with patch.object(bundle, "assets", return_value=self.original):
            _, plan, _ = self.invoke("--check", "--json")
            self.assertFalse(plan["changes"])
            self.assertIn("instruction_review", plan)
            self.assertEqual(self.invoke(answer="yes\n")[1]["status"], "applied")
            self.assertEqual(self.invoke("--check")[1]["status"], "current")
            with patch.object(bundle, "instructions", return_value=self.incoming + b"\nChanged again"):
                with self.assertRaises(Problem) as mismatch:
                    self.invoke("--check")
                self.assertEqual(mismatch.exception.reason, "update_source_mismatch")
            self.release = replace(self.release, version="1.1.0", wheel_sha256="b" * 64)
            with patch.object(bundle, "instructions", return_value=self.incoming.replace(b"Optional", b"Other")):
                _, later, _ = self.invoke("--check", "--json")
                self.assertNotIn("instruction_review", later)
                self.assertEqual(later["status"], "available")
        self.assertEqual(self.guide.read_bytes(), self.team)

    def test_review_is_explicit_and_bound_to_the_actual_team_file(self):
        before = self.files()
        _, plan, _ = self.invoke("--check", "--json")
        review = plan["instruction_review"]
        self.assertEqual(review["path"], self.guide.name)
        self.assertNotIn(self.guide.name, [item["path"] for item in plan["changes"]])
        self.assertNotIn("Team policy", json.dumps(plan))
        value = {"plan_ref": plan["plan_refs"]["apply"], "decision": "approved", "sessions_closed": True,
                 "evidence": {"channel": "agent", "response": "승인"}}

        def submit(data):
            return self.invoke("--apply", "--input", "-", "--json", answer=json.dumps(data))

        self.assertEqual(submit(value | {"decision": "cancelled"})[0], 4)
        for extra in ({}, {"instructions_reviewed": False}, {"instructions_reviewed": 1}):
            with self.subTest(extra=extra), self.assertRaises(Problem):
                submit(value | extra)
        with self.assertRaises(Problem):
            execution.execute(self.root, self.release, "apply", value["plan_ref"], EVIDENCE, notify=None)
        self.host.assert_not_called()
        self.assertEqual(self.files(), before)
        value["instructions_reviewed"] = True
        self.guide.write_bytes(self.team + b"\nChanged during review\n")
        edited = self.files()
        with self.assertRaises(Problem) as stale:
            submit(value)
        self.assertIn("update --check", str(stale.exception))
        self.assertEqual(self.files(), edited)
        self.host.assert_not_called()
        value["plan_ref"] = self.invoke("--check", "--json")[1]["plan_refs"]["apply"]
        self.assertEqual(submit(value)[1]["status"], "applied")
        self.assertEqual(self.guide.read_bytes(), self.team + b"\nChanged during review\n")

    def test_interrupted_reviewed_update_can_restore_then_retry_without_losing_team_rules(self):
        for action in ("--restore", "--retry"):
            with self.subTest(action=action):
                self.host.side_effect = [None, Problem("update_hook_review", "검토 필요", 3)]
                with self.assertRaises(Problem) as failed:
                    self.invoke(answer="y\n")
                self.assertEqual(failed.exception.reason, "update_hook_review")
                self.host.side_effect = None
                _, pending, _ = self.invoke("--check", "--json")
                self.assertEqual(pending["status"], "pending")
                self.assertNotIn("instruction_review", pending)
                self.assertEqual(self.invoke(action, answer="y\n")[0], 0)
                self.assertEqual(self.guide.read_bytes(), self.team)
                _, plan, _ = self.invoke("--check", "--json")
                self.assertEqual("instruction_review" in plan, action == "--restore")
