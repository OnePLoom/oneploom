from dataclasses import replace
from unittest.mock import patch

from oneploom.harness import bundle, installation
from oneploom.installation.release import Release
from tests.harness.fixtures import reviewed
from tests.projects.fixtures import ConnectedFixture, task_plan


DOCS = ".agents/skills/oneploom-docs/SKILL.md"
VERIFY = ".agents/skills/oneploom-verify/SKILL.md"
EVIDENCE = {"channel": "terminal", "response": "y"}


class UpdateFixture(ConnectedFixture):
    estimated_test_ms = 3_000

    def setUp(self):
        with patch("tests.projects.fixtures.task_plan", return_value=replace(task_plan(), request={"operation": "fixture"})):
            super().setUp()
        # 실제 빌드 버전과 관계없이 이전 설치본에서 새 배포본으로 갱신한다.
        self.enterContext(patch.object(installation, "__version__", "0.9.0"))
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf8")
        (self.root / "AGENTS.md").write_bytes(b"# Team\r\n")
        self.release = Release(self.base, self.base / "test.whl", "a" * 64, "1.0.0")
        self.original = bundle.assets(explainers=True, git=True)

    def install(self, *, explainers=False):
        plan = installation.prepare(self.root, reviewed=reviewed(self.root), explainers=explainers)
        installation.apply(self.root, plan.reference(), evidence=EVIDENCE, explainers=explainers)

    def distribution(self, changed):
        assets = bundle.assets

        def selected(**options):
            return {k: changed.get(k, v) for k, v in assets(**options).items()}

        return patch.object(bundle, "assets", side_effect=selected)
