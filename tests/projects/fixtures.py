"""연결 계획과 적용 검사가 공유하는 Windows Git/WIKI/제품 DB 준비."""

from dataclasses import replace
from unittest.mock import patch
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

from oneploom.errors import Problem
from oneploom.platforms.windows.files import directory_identity
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import read_review, save_review
from oneploom.projects.changes import apply_connection
from oneploom.projects.planning import prepare_connection
from oneploom.projects import connect
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.state.test_initialization import task_plan


def bind_wiki(db, root, wiki):
    """준비 데이터도 실제 계획, 승인, 완료 기록을 갖춘다. 준비 중 Git 루트 재탐색만 생략한다."""
    key = str(uuid4())
    with patch("oneploom.projects.discovery._git_root", return_value=root):
        review = prepare_connection(db, root, str(wiki), task_id=key, plan_id="plan-" + key,
                                    verification_id="checks-" + key)
        request = DecisionRequest("decision-" + key, key, "plan-" + key)
        save_review(db, review, [request], decision="approved", evidence={"channel": "terminal", "response": "y"})
        apply_connection(db, root, review, decision_id=request.id, attempt_id="apply-" + key)


class ConnectionFixture:
    estimated_test_ms = 1_600

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oneploom-connect-plan-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "프로젝트"
        self.root.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        state = self.root / ".oneploom/state"
        state.mkdir(parents=True)
        self.path = state / "state.db"
        initialize_database(self.path, db_id="connection-db", task=task_plan())
        self.old = self.base / "이전 WIKI"
        self.wiki = self.base / "새 WIKI # 10%"
        self.wiki.mkdir()
        self.mapping = self.wiki / "map.json"
        self.mapping.write_text('{"note":"원문 위치표"}\n', encoding="utf8")
        with self.tx(write=True) as db:
            db.execute("INSERT INTO current_connection VALUES(1,?,?,?,?,?,?)",
                       ("project-a", str(self.root), 3, str(self.old), "C:/Programs/codex.exe",
                        directory_identity(self.root)))

    def write_json(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    def connect_wiki(self, wiki, *, clear_codex=False):
        with self.tx(write=True) as db:
            if clear_codex:
                db.execute("UPDATE current_connection SET codex_path=NULL")
            bind_wiki(db, self.root, wiki)

    def wiki_target(self, wiki):
        with self.tx() as db:
            revision, = db.execute("SELECT revision FROM current_connection").fetchone()
        return {"project_id": "project-a", "project_root": str(self.root), "wiki_root": str(wiki),
                "wiki_identity": directory_identity(wiki), "connection_revision": revision}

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


class ConnectedFixture(ConnectionFixture):
    def setUp(self):
        super().setUp()
        self.old.mkdir()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=NULL,revision=2")
            bind_wiki(db, self.root, self.old)


class ConnectRequestFixture(ConnectedFixture):
    def setUp(self):
        with patch("tests.projects.fixtures.task_plan", return_value=replace(task_plan(), request={"operation": "fixture"})):
            super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf8")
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
