"""백업 복구의 준비와 후보 관측을 같은 운영 DB에 보존한다. 파일 I/O는 하지 않는다."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import StrEnum, unique
import hashlib
import json
import re

from ..errors import Problem
from ..plans.validation import is_identifier, json_object
from ..platforms.windows.files import FileObservation
from ..platforms.windows.paths import windows_path
from .handoff import database_fingerprint
from .repair import BackupRecoveryAssessment, BackupReplacement


@unique
class RepairPhase(StrEnum):
    CREATED = "created"
    VERIFIED = "verified"
    PLACED = "placed"
    RETAINED = "retained"


@dataclass(frozen=True)
class RepairCandidate:
    id: str
    sequence: int
    path: str
    observation_id: str | None
    phase: RepairPhase | None
    observation: FileObservation | None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _transaction(db):
    if not db.in_transaction:
        raise Problem("state_transaction_required", "복구 기록은 확인한 DB 트랜잭션 안에서 처리해야 합니다.", 3)


def _relative(value):
    try:
        path = windows_path(value, relative=True)
        if any(part in ("", ".", "..") for part in value.replace("\\", "/").split("/")):
            raise ValueError("축약한 경로")
        return path
    except (ValueError, TypeError) as error:
        raise Problem("invalid_repair_request", "복구할 상태 영역의 상대 파일 경로를 확인해 주세요.", 2) from error


def _observation(value):
    if (not isinstance(value, FileObservation) or not is_identifier(value.identity) or not is_identifier(value.file_id)
            or not isinstance(value.sha256, str) or re.fullmatch(r"[0-9a-f]{64}", value.sha256) is None
            or type(value.size) is not int or value.size < 0):
        raise Problem("invalid_repair_observation", "실제로 확인한 파일 식별, SHA-256과 크기가 필요합니다.", 2)
    return value


def _hold_ids(attempt_id):
    return (attempt_id + ":repair-target", attempt_id + ":repair-source")


def check_repair_window(db, handoff_id):
    """인계 내용이 고정된 뒤 복구 기록을 추가해 원본/사본을 갈라놓지 않는다."""
    _transaction(db)
    if db.execute("SELECT 1 FROM handoffs WHERE attempt_id=?", (handoff_id,)).fetchone() is not None:
        raise Problem("handoff_frozen", "인계 내용이 이미 고정됐습니다. 인계 재개를 먼저 확인하고 백업 복구 쓰기는 진행하지 않습니다.", 3)


def _request(assessment, replacement):
    if (not isinstance(assessment, BackupRecoveryAssessment) or not isinstance(replacement, BackupReplacement)
            or replacement not in assessment.replacements):
        raise Problem("invalid_repair_request", "같은 진단에서 확인한 복구 대응이 필요합니다.", 2)
    by_id = {item.manifest.id: item for item in assessment.backups}
    target = by_id.get(replacement.backup_id)
    source = by_id.get(replacement.source_backup_id)
    if target is None or source is None:
        raise Problem("invalid_repair_request", "대상과 출처의 등록 백업 관측이 필요합니다.", 2)
    if replacement.source not in source.files or replacement.missing not in target.missing:
        raise Problem("invalid_repair_request", "복구 대응이 원래 사본 관측과 다릅니다.", 2)
    member = replacement.missing.member
    if (target.observation.root_identity != source.observation.root_identity
            or replacement.source.root_identity != source.observation.root_identity
            or (replacement.source.file.sha256, replacement.source.file.size) != (member.sha256, member.size)):
        raise Problem("invalid_repair_request", "복구 출처의 상태 영역 또는 내용이 다릅니다.", 2)
    return _validate_request({
        "backup_id": replacement.backup_id, "source_backup_id": replacement.source_backup_id,
        "target_path": _relative(replacement.missing.path).as_posix(),
        "source_path": _relative(replacement.source.path).as_posix(),
        "target_manifest_sha256": target.observation.file.sha256,
        "source_manifest_sha256": source.observation.file.sha256,
        "root_identity": target.observation.root_identity,
        "source": asdict(_observation(replacement.source.file)),
        "expected_sha256": member.sha256, "expected_size": member.size,
        "handoff_id": assessment.references.handoff_id,
        "database_sha256": assessment.references.database_sha256,
    })


def _validate_request(value):
    keys = {"backup_id", "source_backup_id", "target_path", "source_path", "target_manifest_sha256",
            "source_manifest_sha256", "root_identity", "source", "expected_sha256", "expected_size",
            "handoff_id", "database_sha256"}
    if not isinstance(value, dict) or value.keys() != keys:
        raise Problem("invalid_repair_record", "복구 준비 필드가 현재 계약과 다릅니다.", 3)
    if not all(is_identifier(value[key]) for key in ("backup_id", "source_backup_id", "root_identity", "handoff_id")):
        raise Problem("invalid_repair_record", "복구 준비 식별자가 올바르지 않습니다.", 3)
    if any(not isinstance(value[key], str) or re.fullmatch(r"[0-9a-f]{64}", value[key]) is None
           for key in ("expected_sha256", "target_manifest_sha256", "source_manifest_sha256", "database_sha256")):
        raise Problem("invalid_repair_record", "복구 준비의 내용 지문이 올바르지 않습니다.", 3)
    try:
        observed = _observation(FileObservation(**value["source"]))
    except TypeError as error:
        raise Problem("invalid_repair_record", "복구 원본 관측을 읽지 못했습니다.", 3) from error
    if (type(value["expected_size"]) is not int or value["expected_size"] < 0
            or (observed.sha256, observed.size) != (value["expected_sha256"], value["expected_size"])):
        raise Problem("invalid_repair_record", "원본과 대상의 내용 기준이 다릅니다.", 3)
    if _relative(value["target_path"]) == _relative(value["source_path"]):
        raise Problem("invalid_repair_record", "복구 원본과 대상이 같은 경로입니다.", 3)
    return value


def prepare_backup_repair(db, assessment, replacement, *, task_id, plan_id, attempt_id):
    """새 복구 준비와 두 백업의 사용 의존을 한 트랜잭션에 기록한다.

    실행 소유/사용 허가와 실제 파일 재대조는 호출자가 확인한다. 반환은 COMMIT 전이며
    기존 인계 지문이 달라지면 준비하지 않는다. 같은 시도의 재전달은 기록만 대조한다.
    """
    _transaction(db)
    if not all(is_identifier(value) for value in (task_id, plan_id, attempt_id)):
        raise Problem("invalid_repair_request", "복구의 작업, 계획과 시도 식별자가 필요합니다.", 2)
    request = _request(assessment, replacement)
    check_repair_window(db, request["handoff_id"])
    encoded = json_object(request)
    previous = db.execute("SELECT a.task_id,a.plan_id,a.kind,r.request_json FROM attempts a "
                          "LEFT JOIN backup_repairs r ON r.attempt_id=a.id WHERE a.id=?", (attempt_id,)).fetchone()
    if previous is not None:
        if previous != (task_id, plan_id, "repair", encoded):
            raise Problem("repair_attempt_conflict", "같은 복구 시도의 준비 내용이 다릅니다.", 3)
        return
    if database_fingerprint(db, handoff_id=request["handoff_id"]) != request["database_sha256"]:
        raise Problem("repair_input_changed", "진단 뒤 DB 기록이 달라졌습니다. 같은 범위를 다시 확인해 주세요.", 3)
    if db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is None:
        raise Problem("invalid_repair_request", "복구를 연결할 기존 작업이 없습니다.", 2)
    now = _now()
    db.execute("INSERT INTO plans(id,task_id,kind,reason,context_json,details_json,created_at) "
               "VALUES(?,?,'maintenance',?,'{}',?,?)",
               (plan_id, task_id, "유실된 백업 사본의 동일 내용 복구", encoded, now))
    sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM attempts WHERE task_id=?", (task_id,)).fetchone()[0]
    db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
               "VALUES(?,?,?,'repair',?,?,'prepared',?,?)",
               (attempt_id, task_id, plan_id, sequence, encoded, "백업 사본 복구 준비", now))
    db.execute("INSERT INTO backup_repairs VALUES(?,?,?,?,?)",
               (attempt_id, request["backup_id"], request["source_backup_id"], encoded, now))
    for identifier, backup in zip(_hold_ids(attempt_id), (request["backup_id"], request["source_backup_id"])):
        db.execute("INSERT INTO resource_holds(id,task_id,backup_id,reason,created_at) VALUES(?,?,?,?,?)",
                   (identifier, task_id, backup, "미완료 백업 복구의 대상과 출처", now))


def read_repair_request(db, attempt_id):
    _transaction(db)
    row = db.execute("SELECT request_json FROM backup_repairs WHERE attempt_id=?", (attempt_id,)).fetchone()
    if row is None:
        raise Problem("repair_not_prepared", "기록된 백업 복구 준비가 없습니다.", 3)
    try:
        request = json.loads(row[0])
        if json_object(request) != row[0]:
            raise ValueError("원래 저장 형식과 다름")
        return _validate_request(request)
    except (ValueError, TypeError) as error:
        raise Problem("invalid_repair_record", "복구 준비 기록을 읽지 못했습니다. 원문을 보존해 주세요.", 3) from error


def prepare_repair_candidate(db, *, attempt_id, candidate_id, path):
    """없는 파일을 만들기 전에 같은 부모의 후보 경로를 기록한다. 파일 존재를 추정하지 않는다."""
    _transaction(db)
    if not is_identifier(candidate_id):
        raise Problem("invalid_repair_request", "후보 식별자가 필요합니다.", 2)
    request = read_repair_request(db, attempt_id)
    check_repair_window(db, request["handoff_id"])
    relative = _relative(path)
    target = _relative(request["target_path"])
    source = _relative(request["source_path"])
    if relative.parent != target.parent or relative in (target, source):
        raise Problem("invalid_repair_request", "후보는 대상과 같은 부모의 별도 이름이어야 합니다.", 2)
    existing = db.execute("SELECT attempt_id,path FROM repair_candidates WHERE id=?", (candidate_id,)).fetchone()
    if existing is not None:
        if existing != (attempt_id, relative.as_posix()):
            raise Problem("repair_candidate_conflict", "같은 후보의 준비 내용이 다릅니다.", 3)
        return
    sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM repair_candidates WHERE attempt_id=?", (attempt_id,)).fetchone()[0]
    db.execute("INSERT INTO repair_candidates VALUES(?,?,?,?,?)", (candidate_id, attempt_id, sequence, relative.as_posix(), _now()))


def read_repair_candidates(db, attempt_id):
    _transaction(db)
    rows = db.execute("SELECT c.id,c.sequence,c.path,o.id,o.phase,o.file_json FROM repair_candidates c "
                      "LEFT JOIN repair_observations o ON o.candidate_id=c.id AND NOT EXISTS "
                      "(SELECT 1 FROM repair_observations n WHERE n.previous_id=o.id) "
                      "WHERE c.attempt_id=? ORDER BY c.sequence", (attempt_id,)).fetchall()
    result = []
    for identifier, sequence, path, observation_id, phase, encoded in rows:
        try:
            value = _observation(FileObservation(**json.loads(encoded))) if encoded is not None else None
            result.append(RepairCandidate(identifier, sequence, path, observation_id, RepairPhase(phase) if phase else None, value))
        except (ValueError, TypeError) as error:
            raise Problem("invalid_repair_record", "후보의 관측 기록을 읽지 못했습니다. 자료를 보존해 주세요.", 3) from error
    return tuple(result)


def record_repair_observation(db, *, observation_id, candidate_id, phase, observed):
    """현재 파일 관측을 덮지 않고 후속 단계로 추가한다. 실제 I/O는 호출자가 수행한다."""
    _transaction(db)
    if not is_identifier(observation_id):
        raise Problem("invalid_repair_observation", "관측 식별자가 필요합니다.", 2)
    try:
        phase = RepairPhase(phase)
    except (ValueError, TypeError) as error:
        raise Problem("invalid_repair_observation", "지원하는 후보 관측 단계가 필요합니다.", 2) from error
    value = _observation(observed)
    encoded = json_object(asdict(value))
    existing = db.execute("SELECT candidate_id,phase,file_json FROM repair_observations WHERE id=?", (observation_id,)).fetchone()
    if existing is not None:
        if existing != (candidate_id, phase, encoded):
            raise Problem("repair_observation_conflict", "같은 관측의 대상/단계/내용이 다릅니다.", 3)
        return
    row = db.execute("SELECT attempt_id FROM repair_candidates WHERE id=?", (candidate_id,)).fetchone()
    if row is None:
        raise Problem("repair_candidate_missing", "생성 전 후보 준비가 없습니다.", 3)
    request = read_repair_request(db, row[0])
    check_repair_window(db, request["handoff_id"])
    current = next(item for item in read_repair_candidates(db, row[0]) if item.id == candidate_id)
    if phase is RepairPhase.CREATED:
        if (value.sha256, value.size) != (hashlib.sha256(b"").hexdigest(), 0):
            raise Problem("invalid_repair_observation", "새 후보는 본문 저장 전의 빈 파일로 관측해야 합니다.", 3)
    else:
        if (current.observation is None or value.file_id != current.observation.file_id
                or (phase is not RepairPhase.PLACED and value.identity != current.observation.identity)):
            raise Problem("repair_candidate_changed", "생성한 후보와 현재 파일 식별이 다릅니다.", 3)
        if phase in (RepairPhase.VERIFIED, RepairPhase.PLACED):
            if (value.sha256, value.size) != (request["expected_sha256"], request["expected_size"]):
                raise Problem("repair_content_mismatch", "후보 내용이 복구할 원문과 다릅니다.", 3)
    db.execute("INSERT INTO repair_observations VALUES(?,?,?,?,?,?)",
               (observation_id, candidate_id, current.observation_id, phase, encoded, _now()))
    if phase is RepairPhase.CREATED:
        db.execute("UPDATE attempts SET state='running',revision=revision+1 WHERE id=? AND state='prepared'", (row[0],))


def finish_backup_repair(db, attempt_id):
    """배치 관측 뒤 시도 완료와 두 백업의 사용 의존 해제를 함께 저장한다."""
    _transaction(db)
    request = read_repair_request(db, attempt_id)
    check_repair_window(db, request["handoff_id"])
    if not any(item.phase is RepairPhase.PLACED for item in read_repair_candidates(db, attempt_id)):
        raise Problem("repair_not_placed", "배치 결과가 확인되지 않아 복구를 완료할 수 없습니다.", 3)
    row = db.execute("SELECT state,cancel_requested_at FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if row[1] is not None:
        raise Problem("repair_cancelled", "취소된 복구의 완료를 새로 기록하지 않습니다.", 3)
    if row[0] == "ended":
        return
    now = _now()
    db.execute("UPDATE attempts SET state='ended',ended_at=?,unresolved_reason=NULL,revision=revision+1 WHERE id=?", (now, attempt_id))
    for identifier in _hold_ids(attempt_id):
        db.execute("UPDATE resource_holds SET released_at=?,release_reason=? WHERE id=? AND released_at IS NULL",
                   (now, "백업 사본 배치 확인", identifier))
