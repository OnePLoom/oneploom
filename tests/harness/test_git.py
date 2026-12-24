from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.harness import bundle, installation
from oneploom.platforms.windows import files
from tests.harness.fixtures import prepare, reviewed
from tests.harness.test_commands import Terminal
from tests.projects.fixtures import ConnectRequestFixture


class GitArgumentsTests(unittest.TestCase):
    def test_cli_separates_lookup_from_mutation(self):
        from oneploom.commands.arguments import parse_args
        for args in (["pr"], ["issue"], ["commit"], ["commit", "--check", "1"], ["off", "--apply", "a" * 64], ["pr", "--check", "1", "--input", "-"],
                     ["pr", "--check", "1", "--apply", "a" * 64], ["status", "--input", "-"],
                     ["on", "--recent"], ["pr", "--check", "1", "--recent"], ["on", "local"],
                     ["wiki", "--recent"], ["code", "local", "--apply", "a" * 64], ["wiki", "off"]):
            with self.subTest(args=args), self.assertRaises(Problem):
                parse_args(["git", *args])


@unittest.skipUnless(os.name == "nt", "Windows 작업 사본의 Git 선택")
class GitOptionTests(ConnectRequestFixture, unittest.TestCase):
    def invoke(self, *options, code=0, terminal=None):
        output = StringIO() if terminal is None else Terminal()
        stream = StringIO() if terminal is None else Terminal(terminal)
        with patch("sys.stdin", stream), redirect_stdout(output), patch.object(Path, "cwd", return_value=self.root):
            result = main([*options, *(["--json"] if terminal is None else [])])
        self.assertEqual(result, code, output.getvalue())
        return json.loads(output.getvalue()) if terminal is None else output.getvalue()

    def test_sharing_is_per_role_and_does_not_depend_on_git_automation(self):
        with patch("oneploom.commands.initialize.analysis.analyze", side_effect=reviewed):
            self.invoke("init", terminal="y\nY\n")
        with patch("oneploom.github.client.graphql") as network:
            self.assertEqual(self.invoke("git", "wiki")["scope"], "folder")
            self.assertEqual(self.invoke("git", "code")["origin"], "none")
            self.assertFalse(self.invoke("git", "code")["has_commit"])
            self.invoke("git", "wiki", "local")
            self.invoke("git", "off")
            self.invoke("git", "code", "local")
            self.assertEqual(self.invoke("git", "status")["local_only"], ["code", "wiki"])
            self.invoke("git", "code", "allow")
            self.invoke("git", "on", terminal="y\n")
            self.assertEqual(self.invoke("git", "status")["local_only"], ["wiki"])
            self.invoke("git", "wiki", "allow")
            self.assertEqual(self.invoke("git", "status")["local_only"], [])
            network.assert_not_called()
        self.assertFalse((self.wiki / ".git").exists())
        with self.tx(write=True) as db:
            db.execute("DROP TABLE git_local_only")
        self.assertIsNone(self.invoke("git", "status")["local_only"])
        self.assertEqual(self.invoke("git", "wiki", "local", code=3)["reason"], "git_sharing_unknown")
        with self.tx() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='git_local_only'").fetchone())

    def test_first_install_then_disable_keeps_shared_file(self):
        with patch("oneploom.commands.initialize.analysis.analyze", side_effect=reviewed):
            self.invoke("init", terminal="y\nY\n")
        original = files.open_existing

        def bounded(api, path, **options):
            if not path.is_relative_to(self.root):
                raise Problem("file_access_denied", "작업 사본 밖 접근 거절")
            return original(api, path, **options)

        path = self.root / bundle.GIT_SKILLS["pr"]
        content = path.read_bytes()
        with patch.object(files, "open_existing", side_effect=bounded):
            history = [{"work": 1, "heads": {"code": "other"}, "issue": None}]
            with patch("oneploom.github.records.recent", return_value=history) as recent:
                status = self.invoke("git", "status")
                recent.assert_not_called()
                self.assertEqual(status["recent"], [])
                self.assertEqual(self.invoke("git", "status", "--recent")["recent"], history)
                recent.assert_called_once()
            self.assertTrue(status["enabled"])
            self.assertCountEqual(status["available"], bundle.GIT_SKILLS)
            self.invoke("git", "off")
            for role in bundle.GIT_SKILLS:
                self.assertEqual(self.invoke("git", role, "--input", "-", code=3)["reason"], "git_disabled")
        self.assertNotIn("[y/n", self.invoke("init", terminal=""))
        self.assertEqual(path.read_bytes(), content)
        self.invoke("git", "on", terminal="y\n")
        self.assertTrue(self.invoke("git", "status")["enabled"])

    def test_interrupted_addition_requires_confirmation_for_the_current_file_only(self):
        plan = prepare(self.root)
        installation.apply(self.root, plan.reference(), evidence=self.evidence)
        notice = self.root / bundle.NOTICE
        notice.unlink()
        first = self.invoke("git", "on", code=3)
        with patch("oneploom.installation.editing._write_body", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                installation.apply(self.root, installation.read_installation(self.root, git=True).reference(),
                                   evidence=self.evidence, git=True)
        self.assertEqual(notice.read_bytes(), b"")
        current = self.invoke("git", "on", code=3)
        self.assertNotEqual(first["plan"], current["plan"])
        self.assertIn(bundle.NOTICE, current["message"].replace("\\", "/"))
        self.invoke("git", "on", terminal="y\n\n")
        self.assertFalse(self.invoke("git", "status")["enabled"])
        notice.write_bytes(b"local edit")
        self.assertEqual(self.invoke("git", "on", "--apply", current["plan"], code=3)["reason"], "harness_plan_changed")
        self.assertEqual(notice.read_bytes(), b"local edit")
        confirmed = self.invoke("git", "on", code=3)
        self.assertNotIn("local edit", json.dumps(confirmed))
        self.invoke("git", "on", "--apply", confirmed["plan"])
        self.assertEqual(notice.read_bytes(), bundle.notice(None))
        self.assertTrue(self.invoke("git", "status")["enabled"])

    def test_existing_team_file_does_not_grant_consent_and_reuses_without_analysis(self):
        path = self.root / bundle.GIT_SKILLS["pr"]
        path.parent.mkdir(parents=True)
        path.write_bytes(bundle.assets(git=True)[bundle.GIT_SKILLS["pr"]].replace(b"\n", b"\r\n"))
        with patch("oneploom.commands.initialize.analysis.analyze", side_effect=reviewed):
            self.invoke("init", terminal="yes\n\n")
        self.assertFalse(self.invoke("git", "status")["enabled"])
        before = (self.root / "AGENTS.md").read_bytes(), path.read_bytes()
        keyboard = Terminal("y\n")
        with patch("sys.stdin", keyboard), redirect_stdout(StringIO()) as out, patch.object(Path, "cwd", return_value=self.root):
            self.assertEqual(main(["git", "on"]), 3, out.getvalue())
            self.assertEqual(keyboard.tell(), 0)
            self.assertNotIn("[y/n", out.getvalue())
        self.assertFalse(self.invoke("git", "status")["enabled"])
        plan = self.invoke("git", "on", code=3)
        self.assertEqual(set(plan["changes"]), set(bundle.GIT_SKILLS.values()) - {bundle.GIT_SKILLS["pr"]})
        self.invoke("git", "on", "--apply", plan["plan"])
        self.assertEqual(before, ((self.root / "AGENTS.md").read_bytes(), path.read_bytes()))
        self.assertCountEqual(self.invoke("git", "status")["available"], bundle.GIT_SKILLS)
        newer = {key: body + b"\nnew release\n" for key, body in bundle.git_assets().items()}
        with patch.object(bundle, "git_assets", return_value=newer):
            self.assertCountEqual(self.invoke("git", "status")["available"], bundle.GIT_SKILLS)
            self.invoke("git", "off")
            self.assertIn("Git 자동화 사용 중", self.invoke("git", "on", terminal="y\n"))
            path.write_bytes(newer[bundle.GIT_SKILLS["pr"]])
            self.assertCountEqual(self.invoke("git", "status")["available"], ("issue", "commit"))

    def test_missing_remote_support_leaves_local_features_usable(self):
        with patch.dict("sys.modules", {"oneploom.github": None, "oneploom.github.issues": None,
                                        "oneploom.github.sync": None, "oneploom.github.records": None}):
            with patch("oneploom.commands.initialize.analysis.analyze", side_effect=reviewed):
                self.invoke("init", terminal="y\ny\n")
            self.assertTrue(self.invoke("git", "status")["enabled"])
            for args in (("issue", "--input", "-"), ("pr", "--input", "-"), ("status", "--recent")):
                self.assertEqual(self.invoke("git", *args, code=3)["reason"], "github_unavailable")
            self.assertEqual(self.invoke("git", "commit", "--input", "-", code=2)["reason"], "commit_input")
            self.invoke("git", "off")
            self.assertFalse(self.invoke("git", "status")["enabled"])

    def test_shared_roles_need_no_write_or_access_to_other_roles(self):
        for name, data in bundle.git_assets().items():
            path = self.root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
        base = prepare(self.root)
        installation.apply(self.root, base.reference(), evidence={"channel": "terminal", "response": "y"})
        plan = self.invoke("git", "on", code=3)
        self.assertEqual(plan["changes"], [])
        status = self.invoke("git", "on", "--apply", plan["plan"])
        self.assertCountEqual(status["available"], bundle.GIT_SKILLS)
        read = installation._read

        def only_commit(path, **options):
            self.assertEqual(path, self.root / bundle.GIT_SKILLS["commit"])
            return read(path, **options)

        with patch.object(installation, "_read", side_effect=only_commit):
            self.assertEqual(self.invoke("git", "commit", "--input", "-", code=2)["reason"], "commit_input")

    def test_earlier_shared_files_need_both_observed_and_official_content(self):
        for name, body in bundle.git_assets().items():
            path = self.root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(body if name != bundle.GIT_SKILLS["issue"] else b"team")
        base = prepare(self.root)
        installation.apply(self.root, base.reference(), evidence={"channel": "terminal", "response": "y"})
        # 이전 설치는 팀 파일을 처음 확인한 지문만 보존했다.
        with patch.object(bundle, "distribution", return_value={"files": []}):
            plan = self.invoke("git", "on", code=3)
        self.invoke("git", "on", "--apply", plan["plan"])
        name = bundle.GIT_SKILLS["issue"]
        (self.root / name).write_bytes(bundle.git_assets()[name])
        self.assertCountEqual(self.invoke("git", "status")["available"], ("pr", "commit"))

    def test_user_edit_between_plan_and_apply_is_preserved(self):
        base = prepare(self.root)
        installation.apply(self.root, base.reference(), evidence={"channel": "terminal", "response": "y"})
        plan = self.invoke("git", "on", code=3)
        self.assertCountEqual(plan["changes"], bundle.GIT_SKILLS.values())
        path = self.root / bundle.GIT_SKILLS["pr"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"existing")
        self.assertEqual(self.invoke("git", "on", "--apply", plan["plan"], code=3)["reason"], "harness_inputs_changed")
        self.assertFalse(self.invoke("git", "status")["enabled"])
        self.invoke("git", "off")
        fresh = self.invoke("git", "on", code=3)
        status = self.invoke("git", "on", "--apply", fresh["plan"])
        self.assertNotIn("pr", status["available"])
        self.assertIn("commit", status["available"])
        self.assertEqual(self.invoke("git", "pr", "--input", "-", code=3)["reason"], "git_skill_unavailable")
        self.assertEqual(path.read_bytes(), b"existing")
