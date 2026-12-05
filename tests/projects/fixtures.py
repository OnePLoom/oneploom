"""연결 계획과 적용 검사가 공유하는 Windows Git/WIKI/제품 DB 준비."""

from dataclasses import replace
from unittest.mock import patch
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from oneploom.errors import Problem
from oneploom.platforms.windows.files import directory_identity
from oneploom.plans.review import read_review
from oneploom.projects.planning import prepare_connection
from oneploom.projects import connect
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


class ConnectionFixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-connect-plan-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "프로젝트"
        self.root.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        self.module = self.root / "oneploom"
        self.module.mkdir()
        self.config = self.module / "project.json"
        self.shared = {"project_id": "project-a", "wiki": {"path": None, "map": "map.json"}}
        self.write_json(self.config, self.shared)
        (self.module / "cli.py").write_text("# 실행하지 않는 합성 설치 진입점\n", encoding="utf8")
        state = self.root / ".oneploom/state"
        state.mkdir(parents=True)
        self.path = state / "state.db"
        initialize_database(self.path, db_id="connection-db", task=task_plan())
        self.old = self.base / "이전 WIKI"
        self.wiki = self.base / "새 WIKI # 10%"
        self.wiki.mkdir()
        self.mapping = self.wiki / "map.json"
        self.mapping.write_text('{"note":"원문 위치표"}\n', encoding="utf8")
        self.args = ["--sandbox", "workspace-write"]
        with self.tx(write=True) as db:
            db.execute("INSERT INTO current_connection VALUES(1,?,?,?,?,?,?,?,?)",
                       ("project-a", str(self.root), 3, str(self.old), "C:/Programs/codex.exe",
                        json.dumps(self.args), "a" * 64, directory_identity(self.root)))

    def write_json(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    def tx(self, *, write=False):
        return transaction(self.path, db_id="connection-db", schema_version=SCHEMA_VERSION, write=write)

    def prepare(self, *, wiki=None, **options):
        with self.tx(write=True) as db:
            return prepare_connection(db, self.root, str(self.wiki) if wiki is None else wiki,
                                      **({"task_id": "connect-task", "plan_id": "connect-plan",
                                          "verification_id": "connect-checks"} | options))

    def review(self):
        with self.tx() as db:
            return read_review(db, ["connect-task"], operation="wiki.connect")

    def files(self):
        return {str(p.relative_to(self.base)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.base.rglob("*") if p.is_file() and ".git" not in p.parts}

    def assert_rejected(self, reason, function):
        before = self.files()
        with self.assertRaises(Problem) as caught:
            function()
        self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn("PRIVATE_VALUE", str(caught.exception))
        self.assertEqual(self.files(), before)


class ConnectRequestFixture(ConnectionFixture):
    def setUp(self):
        with patch("tests.projects.fixtures.task_plan", return_value=replace(task_plan(), request={"operation": "fixture"})):
            super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf8")
        self.old.mkdir()
        (self.old / "map.json").write_text('{}', encoding="utf8")
        self.evidence = {"channel": "terminal", "response": "y"}
        self.local_data = self.base / "사용자 데이터"
        self.local_data.mkdir()
        redirect = patch("oneploom.state.setup.local_app_data", return_value=self.local_data)
        redirect.start()
        self.addCleanup(redirect.stop)

    def initial(self):
        # 이 시험이 만든 자료만 첫 clone 상태로 준비한다.
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.parent.rmdir()
        return connect.prepare_request(self.root, str(self.wiki), initialize_local=True)

    def apply(self, prepared, decision="approved", evidence=None):
        return connect.apply_request(self.root, prepared.reference(), decision=decision,
                                     evidence=self.evidence if evidence is None else evidence)
