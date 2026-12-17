"""프로젝트 또는 연결된 WIKI의 승인 범위, 중단 위치와 실제 파일 관측을 연결한다."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import StrEnum, unique
import json
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from ..errors import Problem
from ..plans.models import PlanDecision, PlanReview
from ..plans.review import read_review
from ..plans.store import read_current_decision
from ..plans.validation import json_object
from ..platforms.windows.files import FileObservation, directory_identity
from ..platforms.windows.ownership import directory_ownership
from ..projects.connection import resolve_connection
from ..projects.exclusion import protected_state_exclusion
from ..state.database import SCHEMA_VERSION, transaction
from ..wiki.documents import check_document_target
from ..wiki.registration import (FEATURE_DETAILS, MAP_CHANGE, MAP_PATH, REQUIREMENTS_PATH,
                                 binding, feature_requirement)
from ..wiki.mapping import Role


@unique
class EditPhase(StrEnum):
    PREPARING = "preparing"
    READY = "ready"
    WRITING = "writing"
    RESTORING = "restoring"
    APPLIED = "applied"
    RESTORED = "restored"


def observation(value):
    """DB에서 읽은 파일 관측을 검사한다. 문자열 경로만으로 소유를 인정하지 않는다."""
    try:
        if not isinstance(value, dict) or set(value) != {"identity", "file_id", "sha256", "size"}:
            raise ValueError("observation fields")
        if (type(value["size"]) is not int or value["size"] < 0
                or any(not isinstance(value[k], str) or len(value[k]) != 64
                       or any(c not in "0123456789abcdef" for c in value[k])
                       for k in ("identity", "file_id", "sha256"))):
            raise ValueError("observation values")
        return FileObservation(**value)
    except (ValueError, TypeError) as error:
        raise Problem("invalid_edit_record", "파일 저장의 관측 형식이 올바르지 않습니다. 기록을 보존해 주세요.", 3) from error


def pending_copies(db, target):
    """완료한 저장의 미정리 항목만 얻는다. 파일 목록을 탐색하지 않는다."""
    return tuple(db.execute(
        "SELECT attempt_id,change_id FROM file_edits WHERE result_json IS NOT NULL "
        "AND json_type(progress_json,'$.after')='object' AND json_type(progress_json,'$.after_removed') IS NULL "
        "AND json_extract(intent_json,'$.target')=?", (target,)))


def _relative(value):
    path = PureWindowsPath(value) if isinstance(value, str) else None
    if (path is None or not path.parts or path.is_absolute() or path.drive or path.root
            or any(p in (".", "..") or ":" in p for p in path.parts)
            or any(p.casefold() in (".git", ".oneploom") for p in path.parts)):
        raise Problem("invalid_edit_target", "프로젝트 자산의 상대 경로가 필요합니다. Git과 개인 상태는 편집 대상이 아닙니다.", 2)
    return path


def _edit_target(db, root, target, operation):
    """승인한 대상과 현용 연결을 함께 확인한다. 임의 출력 루트를 받지 않는다."""
    connection = db.execute("SELECT project_id,project_root,project_identity,wiki_path,revision "
                            "FROM current_connection WHERE singleton=1").fetchone()
    if connection is None or connection[1:3] != (str(root), directory_identity(root)):
        raise Problem("project_mismatch", "계획과 실제 프로젝트의 연결이 다릅니다. 기존 파일을 보존합니다.", 3)
    expected = {"project_id": connection[0], "project_root": str(root)}
    if operation == "project.install":
        kind, folder, identity = "code", root, connection[2]
    elif operation == "wiki.reconstruct":
        folder = resolve_connection(root, {"wiki_path": connection[3]}).wiki_root
        kind, identity = "wiki", directory_identity(folder)
        # 같은 폴더로 돌아와도 이전 연결에서 승인한 저장을 다시 실행하지 않는다.
        expected.update(wiki_root=str(folder), wiki_identity=identity, connection_revision=connection[4])
    else:
        raise Problem("invalid_edit_request", "프로젝트 설치 또는 연결된 WIKI의 파일 변경 계획이 필요합니다.", 2)
    if target != expected:
        raise Problem("edit_connection_changed", "승인 대상과 현재 연결이 다릅니다. 기존 파일을 보존하고 "
                      "현재 프로젝트와 WIKI에서 변경 계획을 다시 확인해 주세요.", 3)
    return kind, folder, identity, connection[2]


def _check_map(root, wiki, scope, change):
    """위치표 변경은 같은 승인에서 실제로 만드는 WIKI 본문에만 연결한다."""
    def invalid():
        return Problem("invalid_wiki_registration", "같이 승인한 새 문서의 위치 연결만 저장할 수 있습니다.", 3)

    details = change["details"]
    if details["role"] != Role.INDEX or details["path"] != MAP_PATH or scope["changes"][-1] != change:
        raise invalid()
    documents = scope["changes"][:-1]
    request = scope["request"]
    entries = request.get("registrations")
    if entries is None:
        if (len(documents) != 1 or documents[0]["id"] != "requirements"
                or request.get("registration") != binding()):
            raise invalid()
        entries = [binding()]
    if not isinstance(entries, list) or not entries:
        raise invalid()
    pending = {}
    for doc in documents:
        if doc["target"] != "file" or doc["unit_id"] != change["unit_id"]:
            raise invalid()
        name, role = doc["details"].get("path"), doc["details"].get("role")
        check_document_target(root, wiki, name, role)
        if doc["action"] == "create":
            pending[name] = role
    connected = set()
    owners = {e["path"]: e for e in entries if isinstance(e, dict) and isinstance(e.get("path"), str)
              and e.get("role") == Role.REQUIREMENTS}
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) - {"section", "context"} != {"scope", "role", "root", "path"}
                or entry["root"] != "wiki" or not isinstance(entry["path"], str) or entry["path"] not in pending
                or not isinstance(entry["scope"], str) or not entry["scope"].strip()
                or not entry["scope"].isprintable() or entry["role"] not in list(Role) or entry["role"] == Role.INDEX
                or entry["path"] == REQUIREMENTS_PATH and entry != binding()):
            raise invalid()
        if "section" in entry:
            owner = owners.get(entry["path"], {})
            context = owner.get("context", [])
            if not isinstance(context, list) or len(context) > 1:
                raise invalid()
            feature = feature_requirement(entry["scope"], *context)
            if (owner != feature or pending[entry["path"]] != Role.REQUIREMENTS
                    or entry != owner and (entry["role"] == Role.REQUIREMENTS or "context" in entry
                                           or entry["section"] != FEATURE_DETAILS)):
                raise invalid()
        elif "context" in entry or entry["role"] == Role.REQUIREMENTS and entry != binding():
            raise invalid()
        if entry["role"] == pending[entry["path"]]:
            connected.add(entry["path"])
    if connected != set(pending):
        raise invalid()


def _file_intent(db, root, scope, operation, change_id):
    """생성·수정과 중단 재개에서 같은 승인 항목을 해석한다."""
    kind, folder, identity, project_identity = _edit_target(db, root, scope["target"], operation)
    change = next((item for item in scope["changes"] if item["id"] == change_id), None)
    if not change or change["action"] not in ("create", "modify") or change["target"] != "file":
        raise Problem("invalid_edit_request", "프로젝트 파일의 생성 또는 수정 계획이 필요합니다.", 2)
    details = change["details"]
    expected = {"path", "before", "after_sha256", "after_size"}
    if kind == "wiki":
        expected.add("role")
    if set(details) != expected:
        raise Problem("invalid_edit_request", "파일 경로, 수정 전후의 관측과 WIKI 문서의 역할을 확인하세요.", 2)
    relative = _relative(details["path"])
    if kind == "wiki" and change_id == MAP_CHANGE:
        _check_map(root, folder, scope, change)
    elif kind == "wiki":
        check_document_target(root, folder, relative, details["role"])
    creating = change["action"] == "create"
    if creating and details["before"] is not None:
        raise Problem("invalid_edit_request", "생성 계획은 기존 파일이 없는 범위만 지정해야 합니다.", 2)
    before = None if creating else observation(details["before"])
    observation({"identity": "0" * 64, "file_id": "0" * 64,
                 "sha256": details["after_sha256"], "size": details["after_size"]})
    intent = {"project_root": str(root), "project_identity": project_identity,
              "target": kind, "target_root": str(folder), "target_identity": identity,
              "path": str(relative), "before": asdict(before) if before else None,
              "after_sha256": details["after_sha256"], "after_size": details["after_size"]}
    if kind == "wiki":
        intent["role"] = details["role"]
    return change["unit_id"], intent


@dataclass(frozen=True)
class FileEditJournal:
    """같은 승인 계획의 파일 하나. 파일 성공을 설치 단위 전체의 성공으로 확정하지 않는다."""

    state_root: Path
    db_id: str
    attempt_id: str
    change_id: str

    def transaction(self, *, write=False):
        return transaction(self.state_root / "state.db", db_id=self.db_id,
                           schema_version=SCHEMA_VERSION, write=write)

    @classmethod
    def start(cls, state_root, root, review, *, decision_id, change_id):
        """실행 소유와 Git 제외를 확인한다. 같은 승인 변경은 기존 기록을 재사용한다."""
        state_root = Path(state_root)
        root = Path(root)
        if (state_root != root / ".oneploom" / "state" or not isinstance(review, PlanReview)
                or review.operation not in ("project.install", "wiki.reconstruct") or len(review.plans) != 1):
            raise Problem("invalid_edit_request", "프로젝트 현용 상태와 단일 파일 변경 계획이 필요합니다.", 2)
        with directory_ownership(root), protected_state_exclusion(root), transaction(
                state_root / "state.db", db_id=review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            return cls.start_in_transaction(db, root, review, decision_id=decision_id, change_id=change_id)

    @classmethod
    def start_in_transaction(cls, db, root, review, *, decision_id, change_id):
        """실행 소유와 제외를 확인한 같은 트랜잭션에서 승인한 파일마다 중단 기록을 준비한다."""
        state_root = root / ".oneploom" / "state"
        ref, = review.plans
        current = read_review(db, [ref.task_id], operation=review.operation)
        if current.scope_json != review.scope_json or current.db_id != review.db_id:
            raise Problem("plan_changed", "확인한 파일 변경 계획이 달라졌습니다. 현재 계획을 다시 확인해 주세요.", 3)
        decision = read_current_decision(db, ref.plan_id)
        if decision is None or (decision[0], decision[3], decision[4]) != (decision_id, PlanDecision.APPROVED, review.sha256):
            raise Problem("edit_not_approved", "현재 파일 변경 계획의 확인이 없습니다. 파일을 수정하지 않습니다.", 3)
        scope = json.loads(current.scope_json)["plans"][0]
        if scope["request"].get("operation") != review.operation:
            raise Problem("invalid_edit_request", "변경 계획과 요청의 작업 종류가 다릅니다.", 2)
        unit_id, intent = _file_intent(db, root, scope, review.operation, change_id)
        creating = intent["before"] is None
        rows = db.execute("SELECT f.attempt_id,f.intent_json,f.result_json FROM file_edits f JOIN attempts a ON a.id=f.attempt_id "
                          "WHERE a.plan_id=? AND f.change_id=? ORDER BY a.sequence DESC", (ref.plan_id, change_id)).fetchall()
        retry = False
        if rows:
            if any(json.loads(row[1]) != intent for row in rows):
                raise Problem("edit_record_conflict", "같은 파일 변경의 기존 기록이 다릅니다. 새 사본을 늘리지 않습니다.", 3)
            result = json.loads(rows[0][2]) if rows[0][2] else None
            retry = result is not None and result["status"] == EditPhase.RESTORED
            if not retry:
                return cls(state_root, review.db_id, rows[0][0], change_id)
            db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 WHERE id=? AND state='prepared'",
                       (datetime.now(timezone.utc).isoformat(), rows[0][0]))
        existing = db.execute("SELECT id,state FROM attempts WHERE plan_id=? AND unit_id=? AND kind='apply' AND state='prepared'",
                              (ref.plan_id, unit_id)).fetchall()
        if existing:
            if len(existing) != 1 or existing[0][1] != "prepared":
                raise Problem("edit_attempt_conflict", "같은 단위의 적용 상태를 먼저 확인해 주세요.", 3)
            attempt_id = existing[0][0]
        else:
            attempt_id = str(uuid4())
            sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM attempts WHERE task_id=?", (ref.task_id,)).fetchone()[0]
            now = datetime.now(timezone.utc).isoformat()
            db.execute("INSERT INTO attempts(id,task_id,plan_id,unit_id,kind,sequence,input_json,state,reason,created_at) "
                       "VALUES(?,?,?,?,'apply',?,?,'prepared','프로젝트 자산 저장',?)",
                       (attempt_id, ref.task_id, ref.plan_id, unit_id, sequence,
                        json_object({"scope_hash": review.sha256, "decision_id": decision_id}), now))
        db.execute("INSERT INTO attempt_changes VALUES(?,?,?,?)", (attempt_id, ref.plan_id, unit_id, change_id))
        progress = {"phase": EditPhase.PREPARING.value}
        if not creating:
            progress["directory"] = "edit-" + str(uuid4())
        db.execute("INSERT INTO file_edits VALUES(?,?,?,?,NULL)",
                   (attempt_id, change_id, json_object(intent), json_object(progress)))
        if creating:
            order = db.execute("SELECT coalesce(max(write_order),0)+1 FROM attempt_files WHERE task_id=?", (ref.task_id,)).fetchone()[0]
            db.execute("INSERT INTO attempt_files(attempt_id,change_id,slot,task_id,write_order,root,path,before_presence,"
                       "after_presence,after_sha256,observation) VALUES(?,?,'target',?,?,?,?,'missing','file',?,'pending')",
                       (attempt_id, change_id, ref.task_id, order, intent["target"], intent["path"], intent["after_sha256"]))
        return cls(state_root, review.db_id, attempt_id, change_id)

    def record(self):
        with self.transaction() as db:
            row = db.execute("SELECT intent_json,progress_json,result_json FROM file_edits WHERE attempt_id=? AND change_id=?",
                             (self.attempt_id, self.change_id)).fetchone()
            if row is None:
                raise Problem("edit_record_missing", "파일 저장 기록이 없습니다. 신규 파일로 처리하지 않습니다.", 3)
            return tuple(json.loads(v) if v is not None else None for v in row)

    def check_current(self, root, intent):
        """재개 때도 현용 계획/승인/프로젝트를 확인한다. 취소된 허가를 되살리지 않는다."""
        if self.state_root != root / ".oneploom" / "state":
            raise Problem("edit_state_mismatch", "이 프로젝트의 현용 상태 위치가 아닙니다.", 3)
        with self.transaction() as db:
            self.check_approval(db, root, intent)

    def check_approval(self, db, root, intent):
        """실제 쓰기와 과거 승인분 조회 모두 같은 DB 시점에서 허가와 내용을 확인한다."""
        row = db.execute("SELECT a.task_id,a.plan_id,a.input_json,t.current_change_plan_id,t.request_json "
                         "FROM attempts a JOIN tasks t ON t.id=a.task_id WHERE a.id=?", (self.attempt_id,)).fetchone()
        if row is None or row[1] != row[3]:
            raise Problem("plan_changed", "파일 저장의 현용 변경 계획을 확인하지 못했습니다.", 3)
        operation = json.loads(row[4]).get("operation")
        if operation not in ("project.install", "wiki.reconstruct"):
            raise Problem("plan_changed", "파일 저장의 작업 종류를 확인하지 못했습니다.", 3)
        current = read_review(db, [row[0]], operation=operation)
        incoming = json.loads(row[2])
        decision = read_current_decision(db, row[1])
        if (decision is None or decision[0] != incoming.get("decision_id")
                or decision[3] != PlanDecision.APPROVED
                or decision[4] != incoming.get("scope_hash") or current.sha256 != decision[4]):
            raise Problem("edit_not_approved", "기존 저장 계획의 확인이 취소되거나 달라졌습니다. 현재 범위를 확인해 주세요.", 3)
        scope = json.loads(current.scope_json)["plans"][0]
        _, approved = _file_intent(db, root, scope, operation, self.change_id)
        if intent != approved:
            raise Problem("edit_record_conflict", "승인한 경로, 역할 또는 수정 전후 정보가 중단 기록과 다릅니다. "
                          "기존 파일을 보존하고 변경 계획을 다시 확인하세요.", 3)
        return scope

    def save(self, progress, *, result=None, backup=None):
        """파일 입출력 사이의 짧은 COMMIT. 완료 관측은 실제 재읽기 뒤에만 전달한다."""
        with self.transaction(write=True) as db:
            row = db.execute("SELECT intent_json,result_json FROM file_edits WHERE attempt_id=? AND change_id=?",
                             (self.attempt_id, self.change_id)).fetchone()
            if row is None or row[1] is not None and result is not None and row[1] != json_object(result):
                raise Problem("edit_record_conflict", "확정된 파일 저장 결과를 바꿀 수 없습니다.", 3)
            intent = json.loads(row[0])
            if backup is not None:
                self._register_backup(db, intent, progress, backup)
            if result is not None:
                matched = result["status"] == EditPhase.APPLIED
                db.execute("UPDATE attempt_files SET observation=?,observation_json=? WHERE attempt_id=? AND change_id=?",
                           ("matched" if matched else "different", json_object(result), self.attempt_id, self.change_id))
            db.execute("UPDATE file_edits SET progress_json=?,result_json=coalesce(result_json,?) WHERE attempt_id=? AND change_id=?",
                       (json_object(progress), json_object(result) if result else None, self.attempt_id, self.change_id))

    def _register_backup(self, db, intent, progress, backup):
        artifact_id = self.attempt_id + ":before:" + self.change_id
        before = observation(intent["before"])
        if (backup.sha256, backup.size) != (before.sha256, before.size):
            raise Problem("edit_backup_mismatch", "수정 직전 사본이 원래 본문과 다릅니다. 파일을 수정하지 않습니다.", 3)
        attempt = db.execute("SELECT task_id,plan_id FROM attempts WHERE id=?", (self.attempt_id,)).fetchone()
        path = progress["directory"] + "/before"
        existing = db.execute("SELECT sha256,path FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        if existing:
            if existing != (backup.sha256, path):
                raise Problem("edit_backup_mismatch", "기록된 수정 직전 사본이 다릅니다.", 3)
            return
        db.execute("INSERT INTO artifacts VALUES(?,?,?,'before_image','state',?,?)",
                   (artifact_id, attempt[1], self.attempt_id, path, backup.sha256))
        # 설치 시점의 원문과 WIKI 분석 원문은 파일 저장을 마친 뒤에도 다시 읽는다.
        purpose = "하네스 해제 원본" if intent["target"] == "code" else "WIKI 복원 원문"
        db.execute("INSERT INTO resource_holds(id,task_id,artifact_id,reason,created_at) VALUES(?,?,?,?,?)",
                   ("edit:" + artifact_id, attempt[0], artifact_id, purpose, datetime.now(timezone.utc).isoformat()))
        order = db.execute("SELECT coalesce(max(write_order),0)+1 FROM attempt_files WHERE task_id=?", (attempt[0],)).fetchone()[0]
        db.execute("INSERT INTO attempt_files(attempt_id,change_id,slot,task_id,write_order,root,path,before_presence,"
                   "before_artifact_id,after_presence,after_sha256,observation) VALUES(?,?,'target',?,?,?,?,'file',?,'file',?,'pending')",
                   (self.attempt_id, self.change_id, attempt[0], order, intent["target"], intent["path"], artifact_id, intent["after_sha256"]))
