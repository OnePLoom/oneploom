"""백업 요청과 완성 목록의 참조만 현용 DB에 기록한다."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from uuid import uuid4

from ..errors import Problem
from ..plans.validation import json_object
from ..state.content import iter_database_content


@dataclass(frozen=True)
class Request:
    id: str
    created: str
    directory: str
    sources: str

    @property
    def manifest_path(self):
        return f"backups/{self.id}/manifest.json"


def fingerprint(db):
    digest = hashlib.sha256()
    with closing(iter_database_content(db)) as rows:
        for row in rows:
            digest.update(row)
    return digest.hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def begin(db, identifier, directory, sources):
    now = _now()
    task, plan = uuid4().hex, uuid4().hex
    target = db.execute("SELECT project_id,revision FROM current_connection").fetchone()
    request = json_object({"operation": "project_backup"})
    details = json_object({"directory": directory, "sources": sources})
    db.execute("INSERT INTO tasks(id,target_json,request_json,created_at) VALUES(?,?,?,?)",
               (task, json_object({"project_id": target[0], "revision": target[1]}), request, now))
    db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
               "VALUES(?,?,'maintenance','프로젝트 복구 자료 백업','{}',?,?)", (plan, task, request, now))
    db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
               "VALUES(?,?,?,'backup',1,?,'prepared','복구 자료와 원본 대조',?)",
               (identifier, task, plan, details, now))
    return Request(identifier, now, directory, sources)


def _request(identifier, created, raw):
    try:
        data = json.loads(raw)
        if (not re.fullmatch("[0-9a-f]{32}", identifier) or set(data) != {"directory", "sources"}
                or not all(re.fullmatch("[0-9a-f]{64}", v) for v in data.values())):
            raise ValueError
        return Request(identifier, created, **data)
    except (ValueError, TypeError, AttributeError) as error:
        raise Problem("invalid_backup_request", "백업 준비 기록을 읽을 수 없습니다. 기존 자료를 보존해 주세요.", 3) from error


def pending(db):
    rows = db.execute(
        "SELECT a.id,a.created_at,a.input_json,a.cancel_requested_at FROM attempts a "
        "JOIN tasks t ON t.id=a.task_id WHERE a.kind='backup' AND a.state='prepared' "
        "AND t.request_json=?", (json_object({"operation": "project_backup"}),)
    ).fetchmany(2)
    if not rows:
        return None
    if len(rows) != 1 or rows[0][3] is not None:
        raise Problem("backup_conflict", "중단된 백업 요청이 모호합니다. 기존 기록을 확인해 주세요.", 3)
    return _request(*rows[0][:3])


def register(db, request, expected, digest):
    if pending(db) != request or fingerprint(db) != expected:
        raise Problem("backup_changed", "백업하는 동안 작업 기록이 변경됐습니다. 작업이 끝난 뒤 다시 백업하세요.", 3)
    now = _now()
    db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 WHERE id=?", (now, request.id))
    db.execute("INSERT INTO backups(id,attempt_id,manifest_path,manifest_sha256,observed_at) VALUES(?,?,?,?,?)",
               (request.id, request.id, request.manifest_path, digest, now))


def interrupt(db, request, reason):
    db.execute("UPDATE attempts SET state='unknown',unresolved_reason=?,revision=revision+1 "
               "WHERE id=? AND kind='backup' AND state='prepared'", (reason, request.id))


def unconfirmed(db, identifier=None):
    """준비를 재개할 수도, 복원본으로 쓸 수도 없는 시도만 찾는다."""
    rows = db.execute(
        "SELECT a.id,a.created_at,a.input_json,a.unresolved_reason FROM attempts a "
        "JOIN tasks t ON t.id=a.task_id WHERE a.kind='backup' AND a.state='unknown' "
        "AND t.request_json=? AND (? IS NULL OR a.id=?) ORDER BY a.rowid DESC",
        (json_object({"operation": "project_backup"}), identifier, identifier))
    for key, created, raw, reason in rows:
        request = _request(key, created, raw)
        # 실패 원문이나 경로를 출력하지 않는다.
        yield {"id": request.id, "reason": reason if reason in ("backup_changed", "backup_replaced")
               else "backup_unconfirmed"}


def registered(db, identifier=None, *, include_retired=False):
    rows = db.execute(
        "SELECT b.id,a.created_at,a.input_json,b.manifest_path,b.manifest_sha256 FROM backups b "
        "JOIN attempts a ON a.id=b.attempt_id JOIN tasks t ON t.id=a.task_id "
        "WHERE b.id=a.id AND a.state='ended' AND a.kind='backup' AND t.request_json=? "
        "AND (? OR NOT EXISTS (SELECT 1 FROM retired_backups r WHERE r.id=b.id)) "
        "AND (? IS NULL OR b.id=?) ORDER BY b.rowid DESC",
        (json_object({"operation": "project_backup"}), include_retired, identifier, identifier))
    for key, created, raw, path, digest in rows:
        request = _request(key, created, raw)
        if path != request.manifest_path:
            raise Problem("invalid_backup_path", "등록된 백업 목록의 위치가 일치하지 않습니다. 보관본을 확인하세요.", 3)
        yield request, digest


def snapshot(db, request):
    """백업 자신의 완료 등록 이전 시점이다. 상태 DB의 다른 백업 파일은 따라가지 않는다."""
    if (db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise Problem("backup_mismatch", "DB 사본의 구조나 참조가 올바르지 않습니다. 다른 보관본을 확인하세요.", 3)
    if pending(db) != request:
        raise Problem("backup_mismatch", "사본과 백업 시도가 다릅니다. 다른 보관본을 확인하세요.", 3)
    database, version = db.execute("SELECT db_id,schema_version FROM metadata").fetchone()
    project, identity, revision = db.execute(
        "SELECT project_id,project_identity,revision FROM current_connection").fetchone()
    source = {"db_id": database, "schema_version": version, "project_id": project,
              "project_identity": identity, "connection_revision": revision}
    scope = {"content_sha256": fingerprint(db), "records": "project", "files": "followup_and_retained_state"}
    unresolved = [{"attempt_id": key, "state": state} for key, state in db.execute(
        "SELECT id,state FROM attempts WHERE id<>? AND (state<>'ended' OR unresolved_reason IS NOT NULL) "
        "ORDER BY id", (request.id,))]
    return {"source": source, "scope": scope, "unresolved": unresolved}
