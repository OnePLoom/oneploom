"""사용자가 선택한 복구 자료의 승인, 재대조와 파일별 관측을 저장한다."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from uuid import uuid4

from ..errors import Problem
from ..plans.validation import json_object
from ..platforms.windows.files import candidate_file, observe_file, protected_directory, verified_file
from ..projects.store import read_settings
from .database import SCHEMA_VERSION, transaction


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def digest(value):
    return hashlib.sha256(json_object(value).encode()).hexdigest()


@dataclass(frozen=True)
class Progress:
    plan_id: str
    task_id: str
    decision_id: str
    attempt_id: str
    sequence: int
    completed: frozenset[str]


def completed(db, plan_id):
    rows = db.execute("SELECT item_id FROM cleanup_observations WHERE plan_id=? "
                      "AND observation IN ('removed','absent')", (plan_id,))
    return frozenset(name for name, in rows)


@contextmanager
def write(path, plan):
    with transaction(path, db_id=plan.context["database"], schema_version=SCHEMA_VERSION, write=True) as db:
        read_settings(db, root=path.parent.parent.parent, project_id=plan.context["project"])
        yield db


@contextmanager
def assessment(state, plan, details):
    """한 시도의 재대조 근거만 보존한다. 원문이나 대화는 포함하지 않는다."""
    attempt = uuid4().hex
    body = json_object({"plan_ref": plan.reference, "dependencies": "not_required", **details}).encode()
    folder = state / "runs" / attempt
    path = folder / "assessment.json"
    with protected_directory(folder.parent, create=True), protected_directory(folder, create=True, exclusive=True):
        with candidate_file(path) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        saved = observe_file(path)
        if saved.sha256 != hashlib.sha256(body).hexdigest():
            raise Problem("assessment_changed", "정리 근거를 확인하지 못했습니다. 자료를 보존합니다.", 3)
    with verified_file(path, expected=saved):
        yield attempt, saved.sha256


def approve(db, plan, channel, *, target, operation, reason, context, items):
    task, plan_id, decision = (uuid4().hex for _ in range(3))
    now = _now()
    db.execute("INSERT INTO tasks(id,target_json,request_json,created_at) VALUES(?,?,?,?)",
               (task, json_object(target), json_object({"operation": operation}), now))
    db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
               "VALUES(?,?,'maintenance',?,?,?,?)",
               (plan_id, task, reason, json_object(context), json_object({"plan_ref": plan.reference}), now))
    db.execute("INSERT INTO cleanup_plans VALUES(?,?,?,?)",
               (plan_id, plan.manifest_hash, plan.impact_hash, len(items)))
    for name, path, file, artifact, backup, impact in items:
        identity = json_object({"identity": file.identity, "file_id": file.file_id})
        db.execute("INSERT INTO cleanup_items VALUES(?,?,'state',?,?,?,?,?,?,?)",
                   (plan_id, name, path, identity, file.sha256, file.size, artifact, backup, json_object(impact)))
    db.execute("INSERT INTO cleanup_decisions VALUES(?,?,NULL,?,?,'approved',?,?)",
               (decision, plan_id, plan.manifest_hash, plan.impact_hash, json_object({"channel": channel}), now))
    return Progress(plan_id, task, decision, "", 0, frozenset())


def begin(db, plan, current, attempt, evidence):
    """첫 확정과 재시도를 구별한다. 재시도에서 승인 목록을 늘리지 않는다."""
    now = _now()
    if current.attempt_id:
        end(db, current)
    db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,previous_id,sequence,input_json,state,reason,created_at) "
               "VALUES(?,?,?,'cleanup',?,?,?,'prepared','승인 범위와 현재 보호 자료 대조',?)",
               (attempt, current.task_id, current.plan_id, current.attempt_id or None,
                current.sequence + 1, json_object({"plan_ref": plan.reference}), now))
    db.execute("INSERT INTO artifacts VALUES(?,?,?,'assessment','state',?,?)",
               (attempt, current.plan_id, attempt, f"runs/{attempt}/assessment.json", evidence))
    if not current.attempt_id:
        db.execute("INSERT INTO cleanup_claims SELECT plan_id,item_id,?,?,?,? FROM cleanup_items WHERE plan_id=?",
                   (current.decision_id, attempt, attempt, now, current.plan_id))
    return Progress(current.plan_id, current.task_id, current.decision_id, attempt,
                    current.sequence + 1, current.completed)


def observe(db, progress, name, result):
    prior = db.execute("SELECT id FROM cleanup_observations WHERE plan_id=? AND item_id=? ORDER BY rowid DESC LIMIT 1",
                       (progress.plan_id, name)).fetchone()
    db.execute("INSERT INTO cleanup_observations VALUES(?,?,?,?,?,?,?,?)",
               (uuid4().hex, progress.plan_id, name, progress.attempt_id, prior[0] if prior else None, result,
                json_object({"assessment": progress.attempt_id}), _now()))


def cancel(db, progress, manifest, impact):
    db.execute("INSERT INTO cleanup_decisions VALUES(?,?,?,?,?,'cancelled',?,?)",
               (uuid4().hex, progress.plan_id, progress.decision_id, manifest, impact,
                json_object({"channel": "command"}), _now()))


def end(db, progress):
    updated = db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 "
                         "WHERE id=? AND state='prepared' AND plan_id=?",
                         (_now(), progress.attempt_id, progress.plan_id))
    if updated.rowcount != 1:
        raise Problem("cleanup_changed", "정리 기록이 달라졌습니다. 현재 진행 상태를 확인하세요.", 3)


def remove(path, plan, progress, name, target, prepared):
    """검증한 핸들을 닫고 부재를 대조한다. 중단 후 발견한 부재는 직접 제거와 구별한다."""
    result = "absent"
    if prepared:
        request_removal, handle = prepared
        try:
            request_removal()
            handle.close()
        except (OSError, Problem):
            with write(path, plan) as db:
                observe(db, progress, name, "blocked")
            raise
        result = "removed"
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        with write(path, plan) as db:
            observe(db, progress, name, "changed")
        raise Problem("cleanup_changed", "정리한 위치에 다른 파일이 생겼습니다. 현재 파일을 보존합니다.", 3)
    with write(path, plan) as db:
        observe(db, progress, name, result)
