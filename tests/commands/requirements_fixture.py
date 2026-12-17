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
from oneploom.wiki import details, requirements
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
        self.candidate = {"source_checks": [], "items": [{"basis": "observed", "statement": "시간을 100으로 설정합니다.",
                                     "evidence": [{"source": 1, "line": 1, "quote": "limit = 100"}]}]}
        self.send = self.enterContext(patch("oneploom.codex.analysis.analyze",
                                            return_value=(self.candidate, {"input_tokens": 135})))

    def assert_document_request(self, schema, prompt):
        # 문서별 실제 전송 범위에 맞는 응답 형식을 골랐는지 대조한다.
        data = json.loads(prompt[prompt.index(b'{"targets":'):])
        self.assertEqual(schema, requirements.evidence_schema(details.DOCUMENT, data["sources"]))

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

    def reviewed_fixture(self):
        code = self.candidate["items"][0]["evidence"][0]
        wiki = {"source": 2, "line": 2, "quote": "100"}
        self.candidate["items"].extend([
            {"basis": "documented", "statement": "기본 시간은 100밀리초입니다.", "evidence": [wiki]},
            {"basis": "unknown", "statement": "지연 시간은 미확인입니다.", "evidence": [code]},
            {"basis": "inferred", "statement": "보정 적용 전 시간으로 보입니다.", "evidence": [code]},
        ])
        first = self.query("--approve-analysis", self.query()["analysis_ref"], code=0)
        self.use_local_review()
        return first
