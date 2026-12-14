"""브랜치 삭제 뒤에도 두 저장소의 실제 PR을 확인할 수 있는 로컬 연결."""

import json

from ..errors import Problem
from ..projects.store import read_settings
from ..state.database import SCHEMA_VERSION, inspect_database, transaction


def reserve(root, installation, targets, issue, existing):
    encoded = json.dumps(targets, sort_keys=True, separators=(",", ":"))
    with transaction(installation.state_path, db_id=installation.review.db_id,
                     schema_version=SCHEMA_VERSION, write=True) as db:
        read_settings(db, root=root)
        if db.execute("SELECT enabled FROM git_settings WHERE singleton=1").fetchone() != (1,):
            raise Problem("git_disabled", "이 작업 사본의 Git 자동화가 꺼져 있습니다.", 3)
        db.execute("INSERT INTO pr_work(targets) VALUES(?) ON CONFLICT(targets) DO NOTHING", (encoded,))
        work, previous, code, wiki = db.execute(
            "SELECT id,issue_ref,code_number,wiki_number FROM pr_work WHERE targets=?", (encoded,)
        ).fetchone()
        for role, number in (("code", code), ("wiki", wiki)):
            if number and existing.get(role, {}).get("number") != number:
                raise Problem("pr_number_changed", "저장한 PR 번호와 현재 조회 결과가 다릅니다. "
                              f"추가 게시 전에 oneploom git pr --check {work}로 확인하세요.", 3)
        if previous and json.loads(previous) != issue:
            raise Problem("pr_issue_changed", "같은 제출 버전에 연결된 기존 이슈를 확인하세요.", 3)
        if issue and not previous:
            db.execute("UPDATE pr_work SET issue_ref=? WHERE id=?", (json.dumps(issue), work))
        return work


def connect(installation, work, role, number):
    column = {"code": "code_number", "wiki": "wiki_number"}[role]
    with transaction(installation.state_path, db_id=installation.review.db_id,
                     schema_version=SCHEMA_VERSION, write=True) as db:
        updated = db.execute(f"UPDATE pr_work SET {column}=? WHERE id=? AND ({column} IS NULL OR {column}=?)",
                             (number, work, number))
        if updated.rowcount != 1:
            raise Problem("pr_number_changed", "기존 작업과 다른 PR입니다. 두 요청을 별개로 확인하세요.", 3)


def read(installation, work):
    with transaction(installation.state_path, db_id=installation.review.db_id, schema_version=SCHEMA_VERSION) as db:
        row = db.execute("SELECT targets,code_number,wiki_number,issue_ref FROM pr_work WHERE id=?", (work,)).fetchone()
    if not row:
        raise Problem("pr_work_missing", "이 작업 사본의 PR 작업 번호를 확인하세요.", 3)
    return json.loads(row[0]), {"code": row[1], "wiki": row[2]}, json.loads(row[3]) if row[3] else None


def recent(installation):
    """대화가 종료돼도 로컬에 남은 작업을 브랜치와 번호로 찾는다."""
    with inspect_database(installation.state_path) as db:
        rows = db.execute("SELECT id,targets,code_number,wiki_number,issue_ref FROM pr_work ORDER BY id DESC LIMIT 10")
        return [{"work": work, "heads": {role: t["head"] for role, t in json.loads(targets).items()},
                 "code": code, "wiki": wiki, "issue": json.loads(issue)["url"] if issue else None}
                for work, targets, code, wiki, issue in rows]


def issue_number(installation, key):
    """없음과 원격 등록 응답을 기다리는 (None,)을 구분한다."""
    with transaction(installation.state_path, db_id=installation.review.db_id, schema_version=SCHEMA_VERSION) as db:
        return db.execute("SELECT number FROM issue_requests WHERE fingerprint=?", (key,)).fetchone()


def reserve_issue(installation, key):
    with transaction(installation.state_path, db_id=installation.review.db_id,
                     schema_version=SCHEMA_VERSION, write=True) as db:
        if db.execute("SELECT enabled FROM git_settings WHERE singleton=1").fetchone() != (1,):
            raise Problem("git_disabled", "이 작업 사본의 Git 자동화가 꺼져 있습니다.", 3)
        result = db.execute("INSERT INTO issue_requests(fingerprint) VALUES(?) ON CONFLICT DO NOTHING", (key,))
        if not result.rowcount:
            raise Problem("issue_pending", "이전 이슈 생성 요청의 결과를 먼저 확인하세요.", 3)


def save_issue(installation, key, number):
    with transaction(installation.state_path, db_id=installation.review.db_id,
                     schema_version=SCHEMA_VERSION, write=True) as db:
        db.execute("UPDATE issue_requests SET number=? WHERE fingerprint=? AND number IS NULL", (number, key))
