"""고정 분석 응답과 실제 Windows 명령, 작업 사본, 승인 기록을 함께 검사한다."""

from functools import cache
import contextlib
import io
import json
from unittest.mock import patch

from oneploom.cli import main
from oneploom.codex.analysis import Policy
from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.projects import git
from oneploom.wiki import manuscript
from tests.commands.test_reconstruction_plan import CATALOG
from tests.projects.fixtures import ConnectionFixture
from tests.test_cli import Terminal


class RequirementsFixture(ConnectionFixture):
    estimated_test_ms = 8_000

    def setUp(self):
        super().setUp()
        # 한 사례 안에서만 폴더별 Git 실행 환경을 재사용한다. 파일과 제외 규칙은 매번 조회한다.
        environment = cache(git._git_environment)
        for module in ("git", "discovery", "exclusion"):
            self.enterContext(patch(f"oneploom.projects.{module}._git_environment", environment))

        self.connect_wiki(self.wiki, clear_codex=True)
        (self.root / ".gitignore").write_text("/.oneploom/\n")
        src = self.root / "primary"
        src.mkdir()
        self.code = src / "rules.py"
        self.code.write_bytes(b"limit = 100\n")
        (src / "AGENTS.md").write_text("EXCLUDED_TEAM_FORMAT")
        (src / "skip.py").write_text("EXCLUDED_OTHER")
        self.document = self.wiki / "rules.md"
        self.document.write_bytes(b"# Api\n100\n# Extra\nEXCLUDED_SECOND\n")
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", role="requirements", scope=scope, path="rules.md", section=title)
            for scope, title in (("primary", "Api"), ("second", "Extra"))]})
        self.args = ["reconstruct", "--project", str(self.root), "--requirements", "--feature", "primary",
                     "--scope", str(src), "--exclude", str(src / "skip.py"), "--model-id", "simple"]
        for name in ("reconstruct", "requirements"):
            self.enterContext(patch("oneploom.commands." + name + ".read_model_catalog", return_value=CATALOG))
            self.enterContext(patch("oneploom.commands." + name + ".discover_codex", return_value="test"))
        self.policy = self.enterContext(patch("oneploom.codex.analysis.inspect_policy",
                                              return_value=Policy("policy", ("Codex 공통 AGENTS.md",))))
        self.final = self.result([self.page()])
        self.send = self.enterContext(patch("oneploom.codex.analysis.analyze", side_effect=self.respond))

    @staticmethod
    def page(text="# Api\n- 기본 조건\n", *, source=2, scope="primary", role="requirements", parent="", ref=1):
        return {"source": source, "role": role, "scope": scope, "parent": parent, "markdown": text, "detail_roles": [],
                "evidence": [{"source": ref, "line": 1}]}

    @staticmethod
    def result(pages, *, questions=(), remaining=(), outside=()):
        return {"pages": pages, "questions": list(questions), "review": "선택한 근거와 대조했습니다.",
                "review_evidence": [], "limitations": [],
                "remaining": list(remaining), "outside": list(outside)}

    def respond(self, installation, options, directory, choice, schema, prompt):
        if schema == manuscript.REPORT:
            body = json.loads(prompt[prompt.index(b'{"allow_features"'):])
            result = {"findings": "분석한 조건", "evidence": [
                {"source": s["source"], "line": s["first"]} for s in body["sources"] if s["text"].strip()]}
        else:
            self.assertEqual(schema, manuscript.MANUSCRIPT)
            result = self.final
        return result, {"input_tokens": 45, "output_tokens": 15}

    def analyze(self):
        return self.query("--approve-analysis", self.query()["analysis_ref"], code=0)

    def correct(self, review, changed, *, mode="--review", code=0, withdraw=()):
        data = {"review_ref": review["review_ref"], "manuscript": changed}
        if withdraw:
            data["withdraw_pages"] = list(withdraw)
        return self.query(mode, str(review["record"]["id"]), "--input", "-", code=code, body=json.dumps(data))

    def approve_plan(self, plan, *, code=0):
        body = {"plan_ref": plan["plan_ref"], "decision": "continue" if plan.get("continue_batch") else "approved"}
        if not plan.get("continue_batch"):
            body["evidence"] = {"channel": "agent", "response": "y"}
        return self.query("--draft", str(plan["record"]), "--apply", "--input", "-", body=json.dumps(body), code=code)

    def workspace_only(self):
        """Codex가 허용한 프로젝트와 WIKI 밖의 상위 폴더는 열 수 없다."""
        open_existing = files.open_existing

        def bounded(api, path, **kwargs):
            if not path.is_relative_to(self.root) and not path.is_relative_to(self.wiki):
                raise Problem("file_access_denied", "상위 폴더 접근 거부")
            return open_existing(api, path, **kwargs)

        return patch.object(files, "open_existing", bounded)

    def query(self, *flags, code=3, terminal=None, body=""):
        output = Terminal() if terminal is not None else io.StringIO()
        args = self.args + list(flags) + ([] if terminal is not None else ["--json"])
        with patch("sys.stdin", terminal or io.StringIO(body)), contextlib.redirect_stdout(output):
            status = main(args)
        text = output.getvalue()
        self.assertEqual(status, code, text)
        for hidden in ("EXCLUDED_", "limit = 100", str(self.base)):
            self.assertNotIn(hidden, text)
        return text if terminal is not None else json.loads(text)

    def use_local_review(self):
        self.args = self.args[:3] + self.args[4:self.args.index("--model-id")] + ["--review"]
        for action in ("discover_codex", "read_model_catalog"):
            self.enterContext(patch("oneploom.commands.reconstruct." + action, side_effect=AssertionError(action)))
        self.policy.side_effect = AssertionError("local review must not inspect a Codex policy")
