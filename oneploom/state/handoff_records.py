"""최초 인계의 준비/수신/원본 확인/활성화를 같은 DB 계약으로 연결한다.

파일 검사와 복사는 호출자가 DB 트랜잭션 밖에서 수행한다. 이 모듈은 그 관측과
실제 SQLite 연결 위치, 내용 지문을 대조하며 임의의 파일/프로세스를 조작하지 않는다.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import PureWindowsPath
import re

from ..errors import Problem
from ..plans.validation import is_identifier, json_object
from ..platforms.windows.files import FileObservation
from .database import SCHEMA_VERSION, _validated_transaction
from .access import HandoffPhase, HandoffLocation, connection_location, same_location, validate_location
from .handoff import HandoffFileObservation, database_fingerprint, read_handoff_references
from .inventory import HandoffInventory
from .handoff_manifest import build_file_manifest
from .handoff_format import (HandoffPresence, confirmation_json, relative_file,
                             validate_copy_progress, validate_file_manifest, validate_receipt)


@dataclass(frozen=True)
class HandoffRecord:
    attempt_id: str
    phase: HandoffPhase
    source: HandoffLocation
    target: HandoffLocation
    payload_json: str
    payload_sha256: str
    receipt_id: str | None
    receipt_json: str | None
    confirmation_json: str | None
    activated_at: str | None
    copy_progress_json: str | None = None


def _at_location(db, expected, observed):
    if not db.in_transaction:
        raise Problem("state_transaction_required", "인계 기록은 같은 DB 트랜잭션에서 처리해야 합니다.", 3)
    validate_location(expected)
    validate_location(observed)
    if not same_location(expected, observed):
        raise Problem("handoff_location_changed", "현재 확인한 폴더/DB 식별이 인계 준비와 다릅니다.", 3)
    rows = [path for _, name, path in db.execute("PRAGMA database_list") if name == "main"]
    if len(rows) != 1 or PureWindowsPath(rows[0]) != PureWindowsPath(expected.path):
        raise Problem("handoff_wrong_database", "인계 단계에 맞는 실제 DB 연결이 아닙니다.", 3)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _same_transfer(left, right):
    if not isinstance(right, HandoffRecord) or (
            left.attempt_id, left.source, left.target, left.payload_json, left.payload_sha256) != (
            right.attempt_id, right.source, right.target, right.payload_json, right.payload_sha256):
        raise Problem("handoff_record_conflict", "원본과 대상이 같은 인계/위치/내용을 가리키지 않습니다.", 3)


def _matching_record(db, expected):
    if not isinstance(expected, HandoffRecord):
        raise Problem("invalid_handoff_record", "다른 단계에서 확인한 인계 기록이 필요합니다.", 2)
    current = read_handoff_record(db, expected.attempt_id)
    _same_transfer(current, expected)
    return current


def _confirmation(record):
    try:
        return confirmation_json(payload_json=record.payload_json, payload_sha256=record.payload_sha256,
                                 receipt_id=record.receipt_id, receipt_json=record.receipt_json,
                                 target=asdict(record.target))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("invalid_handoff_record", "수신 기록과 확정한 인계 파일 목록이 일치하지 않습니다.", 3) from error


def _payload(db, record):
    try:
        value = json.loads(record.payload_json)
        if (value.keys() != {"db_id", "schema_version", "database_sha256", "files", "directories"}
                or json_object(value) != record.payload_json or _digest(record.payload_json) != record.payload_sha256):
            raise ValueError("payload changed")
        if db.execute("SELECT db_id,schema_version FROM metadata WHERE singleton=1").fetchone() != (
                value["db_id"], value["schema_version"]):
            raise ValueError("database identity changed")
        if (type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION
                or not is_identifier(value["db_id"]) or not isinstance(value["database_sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", value["database_sha256"]) is None):
            raise ValueError("unsupported payload")
        validate_file_manifest(value["files"])
        if not isinstance(value["directories"], list):
            raise ValueError("directories required")
        seen = {tuple(part.casefold() for part in relative_file(item["path"]).parts) for item in value["files"]}
        directories = set()
        for directory in value["directories"]:
            key = tuple(part.casefold() for part in relative_file(directory).parts)
            if key in directories or key in seen:
                raise ValueError("directory conflicts")
            directories.add(key)
        for parts in seen | directories:
            if any(parts[:length] not in directories for length in range(1, len(parts))):
                raise ValueError("parent directory missing")
        return value
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("invalid_handoff_payload", "확정한 인계 파일 목록과 DB 내용 기준을 읽지 못했습니다.", 3) from error


def read_handoff_record(db, attempt_id):
    if not db.in_transaction:
        raise Problem("state_transaction_required", "인계 기록은 같은 DB 조회 안에서 확인해야 합니다.", 3)
    row = db.execute("SELECT state,source_json,target_json,payload_json,payload_sha256,receipt_id,receipt_json,"
                     "source_confirmation_json,activated_at,copy_progress_json FROM handoffs WHERE attempt_id=?", (attempt_id,)).fetchone()
    if row is None:
        raise Problem("handoff_not_prepared", "확정한 인계 준비가 없습니다.", 3)
    try:
        source = validate_location(HandoffLocation(**json.loads(row[1])))
        target = validate_location(HandoffLocation(**json.loads(row[2])))
        if (row[1] != json_object(asdict(source)) or row[2] != json_object(asdict(target))
                or PureWindowsPath(source.path) == PureWindowsPath(target.path)
                or source.root_identity == target.root_identity
                or source.database_identity == target.database_identity):
            raise ValueError("source and target must differ")
        record = HandoffRecord(attempt_id, HandoffPhase(row[0]), source, target, *row[3:])
        if not is_identifier(attempt_id):
            raise ValueError("handoff identity required")
        if record.phase is HandoffPhase.PREPARED:
            if record.receipt_id is not None or record.receipt_json is not None:
                raise ValueError("receipt before reception")
        elif not is_identifier(record.receipt_id):
            raise ValueError("receipt required")
        else:
            validate_receipt(json.loads(record.payload_json)["files"], record.receipt_json)
        if record.phase in (HandoffPhase.RELEASED, HandoffPhase.ACTIVE):
            if record.confirmation_json != _confirmation(record):
                raise ValueError("source confirmation mismatch")
        elif record.confirmation_json is not None:
            raise ValueError("confirmation before source release")
        if record.phase is HandoffPhase.ACTIVE:
            if not is_identifier(record.activated_at):
                raise ValueError("activation time required")
        elif record.activated_at is not None:
            raise ValueError("time before activation")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("invalid_handoff_record", "인계의 위치/단계 기록을 확인하지 못했습니다.", 3) from error
    payload = _payload(db, record)
    if record.copy_progress_json is not None:
        try:
            validate_copy_progress(payload, record.copy_progress_json, receipt_json=record.receipt_json)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            raise Problem("invalid_handoff_progress", "파일 복사 진행 기록과 확정 목록/수신이 맞지 않습니다.", 3) from error
    attempt = db.execute("SELECT kind,state,cancel_requested_at,unresolved_reason FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    expected_state = "ended" if record.phase is HandoffPhase.ACTIVE else "prepared"
    if attempt != ("handoff", expected_state, None, None):
        raise Problem("handoff_attempt_changed", "인계 시도의 단계/취소 상태가 현재 기록과 다릅니다.", 3)
    return record


@contextmanager
def handoff_transaction(path, *, db_id, handoff_id):
    """인계 기록만 전환하는 저장 진입. 일반 기능은 database.transaction을 사용한다.

    준비 전에는 같은 인계 시도가 필요하다. 준비 뒤에는 기록에 맞는 실제 원본 또는
    대상에서만 연다. 파일 복사/사용자 대기를 넣지 않으며 호출자는 해당 기록 API만 사용한다.
    """
    with _validated_transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
        rows = db.execute("SELECT attempt_id FROM handoffs").fetchall()
        if rows:
            if rows != [(handoff_id,)]:
                raise Problem("handoff_record_conflict", "같은 최초 인계의 기록만 이어갈 수 있습니다.", 3)
            record = read_handoff_record(db, handoff_id)
            actual = connection_location(db)
            allowed = ((record.source, record.target) if record.phase is HandoffPhase.PREPARED else
                       (record.source,) if record.phase is HandoffPhase.RELEASED else (record.target,))
            if not any(same_location(location, actual) for location in allowed):
                raise Problem("handoff_location_changed", "현재 인계 단계의 실제 위치가 아닙니다.", 3)
        elif db.execute("SELECT kind,state,cancel_requested_at,unresolved_reason FROM attempts WHERE id=?",
                        (handoff_id,)).fetchone() != ("handoff", "prepared", None, None):
            raise Problem("handoff_not_prepared", "진행할 최초 인계 시도를 먼저 준비해야 합니다.", 3)
        yield db


def prepare_handoff_record(db, *, handoff_id, source, target, inventory):
    """실제 원본에서 내용과 새 대상 식별을 확정한다. 이후 일반 쓰기는 중단해야 한다."""
    _at_location(db, source, source)
    validate_location(target)
    if (PureWindowsPath(source.path) == PureWindowsPath(target.path)
            or source.root_identity == target.root_identity or source.database_identity == target.database_identity):
        raise Problem("handoff_location_conflict", "인계 원본과 새 대상은 다른 실제 폴더/파일이어야 합니다.", 3)
    if not isinstance(inventory, HandoffInventory) or inventory.registered.references.handoff_id != handoff_id:
        raise Problem("invalid_handoff_inventory", "같은 인계에서 확인한 전체 파일 관측이 필요합니다.", 2)
    if (inventory.registered.root_identity != source.root_identity or inventory.database_entries != ("state.db",)
            or not isinstance(inventory.files, tuple)
            or not all(isinstance(item, HandoffFileObservation) and item.root_identity == source.root_identity
                       for item in inventory.files)):
        raise Problem("handoff_source_not_ready", "원본 위치 또는 DB 보조 파일을 먼저 확인해야 합니다.", 3)
    metadata = db.execute("SELECT db_id,schema_version FROM metadata WHERE singleton=1").fetchone()
    data = {"db_id": metadata[0], "schema_version": metadata[1],
            "database_sha256": inventory.registered.references.database_sha256,
            "files": build_file_manifest(inventory),
            "directories": list(inventory.directories)}
    payload = json_object(data)
    existing = db.execute("SELECT 1 FROM handoffs WHERE attempt_id=?", (handoff_id,)).fetchone()
    expected = HandoffRecord(handoff_id, HandoffPhase.PREPARED, source, target, payload, _digest(payload), None, None, None, None)
    _payload(db, expected)
    if db.execute("SELECT kind,state,cancel_requested_at,unresolved_reason FROM attempts WHERE id=?",
                  (handoff_id,)).fetchone() != ("handoff", "prepared", None, None):
        raise Problem("handoff_attempt_changed", "진행 가능한 인계 시도가 아닙니다.", 3)
    if existing:
        current = read_handoff_record(db, handoff_id)
        _same_transfer(current, expected)
        return current
    if read_handoff_references(db, handoff_id=handoff_id) != inventory.registered.references:
        raise Problem("handoff_input_changed", "전체 목록의 DB 내용 또는 원래 파일 참조가 현재 기록과 다릅니다.", 3)
    if db.execute("SELECT 1 FROM attempts WHERE id<>? AND state<>'ended' LIMIT 1", (handoff_id,)).fetchone():
        raise Problem("handoff_attempts_pending", "진행 중인 다른 실행이 있어 인계 내용을 고정할 수 없습니다.", 3)
    db.execute("INSERT INTO handoffs(attempt_id,state,source_json,target_json,payload_json,payload_sha256) "
               "VALUES(?,'prepared',?,?,?,?)", (handoff_id, json_object(asdict(source)), json_object(asdict(target)), payload, expected.payload_sha256))
    return read_handoff_record(db, handoff_id)


def _check_frozen_content(db, record):
    payload = _payload(db, record)
    if database_fingerprint(db, handoff_id=record.attempt_id) != payload["database_sha256"]:
        raise Problem("handoff_input_changed", "인계 준비 뒤 DB의 구조 또는 기록이 달라졌습니다.", 3)
    return payload


def _observed_receipt(payload, files, *, root_identity, source=False):
    """최신 파일 관측을 목록과 대조한다. 원본은 준비 당시의 물리 식별도 일치해야 한다."""
    if not isinstance(files, tuple) or not all(isinstance(item, HandoffFileObservation)
                                             and isinstance(item.file, FileObservation) for item in files):
        raise Problem("invalid_handoff_inventory", "실제로 확인한 전체 파일 관측이 필요합니다.", 2)
    expected = {entry["path"]: entry for entry in payload["files"] if entry["presence"] == HandoffPresence.PRESENT}
    actual = {item.path: item for item in files}
    if (len(actual) != len(files) or actual.keys() != expected.keys()
            or any(item.root_identity != root_identity for item in files)):
        raise Problem("handoff_copy_mismatch", "파일 범위 또는 확인한 상태 폴더가 다릅니다.", 3)
    result = []
    for entry in payload["files"]:
        observed = actual.get(entry["path"])
        if source and observed is not None and observed.file.identity != entry["basis"]["identity"]:
            raise Problem("handoff_copy_mismatch", "준비한 원본과 현재 파일의 식별이 다릅니다.", 3)
        result.append({"path": entry["path"], "file": asdict(observed.file) if observed is not None else None})
    try:
        text = json_object({"files": result})
        validate_receipt(payload["files"], text)
        return text
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("handoff_copy_mismatch", "파일의 식별/내용과 확정한 목록을 대조하지 못했습니다.", 3) from error


def receive_handoff(db, expected, *, location, files, receipt_id):
    """대상 DB의 실제 연결과 전체 사본 관측을 대조하고 수신을 한 번 기록한다."""
    current = _matching_record(db, expected)
    _at_location(db, current.target, location)
    if not is_identifier(receipt_id):
        raise Problem("invalid_handoff_receipt", "대상이 발급한 수신 식별자가 필요합니다.", 2)
    if current.phase is HandoffPhase.RECEIVED:
        if current.receipt_id != receipt_id:
            raise Problem("handoff_receipt_conflict", "기존 수신 식별자를 바꾸지 않습니다.", 3)
    elif current.phase is not HandoffPhase.PREPARED:
        raise Problem("handoff_wrong_phase", "수신을 기록할 대상의 단계가 아닙니다.", 3)
    payload = _check_frozen_content(db, current)
    receipt = _observed_receipt(payload, files, root_identity=current.target.root_identity)
    if current.copy_progress_json is not None:
        try:
            validate_copy_progress(payload, current.copy_progress_json, receipt_json=receipt)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            raise Problem("handoff_copy_incomplete", "대상 파일의 복사 확인이 끝나지 않았거나 수신 관측과 다릅니다.", 3) from error
    if current.phase is HandoffPhase.RECEIVED and receipt != current.receipt_json:
        raise Problem("handoff_receipt_conflict", "수신 당시 확인한 파일과 현재 대상이 다릅니다. 기존 수신 기록을 덮지 않습니다.", 3)
    if current.phase is HandoffPhase.PREPARED:
        db.execute("UPDATE handoffs SET state='received',receipt_id=?,receipt_json=? WHERE attempt_id=?",
                   (receipt_id, receipt, current.attempt_id))
    return read_handoff_record(db, current.attempt_id)


def release_handoff(db, received, *, location, source_files, target_files):
    """실제 원본에서 같은 대상의 수신을 확인해 원본을 보존 위치로 남긴다."""
    current = _matching_record(db, received)
    _at_location(db, current.source, location)
    if received.phase is not HandoffPhase.RECEIVED or not is_identifier(received.receipt_id):
        raise Problem("handoff_not_received", "대상에서 확인한 수신 기록이 필요합니다.", 3)
    payload = _check_frozen_content(db, current)
    _observed_receipt(payload, source_files, root_identity=current.source.root_identity, source=True)
    target_receipt = _observed_receipt(payload, target_files, root_identity=current.target.root_identity)
    if target_receipt != received.receipt_json:
        raise Problem("handoff_receipt_conflict", "수신 뒤 대상 파일이 바뀌었습니다. 원본 확인을 진행하지 않습니다.", 3)
    confirmation = _confirmation(received)
    if current.phase is HandoffPhase.RELEASED:
        if current.receipt_id != received.receipt_id or current.confirmation_json != confirmation:
            raise Problem("handoff_receipt_conflict", "이전에 확인한 수신/대상과 다릅니다.", 3)
    elif current.phase is not HandoffPhase.PREPARED:
        raise Problem("handoff_wrong_phase", "원본 확인을 기록할 단계가 아닙니다.", 3)
    if current.phase is HandoffPhase.PREPARED:
        db.execute("UPDATE handoffs SET state='released',receipt_id=?,receipt_json=?,source_confirmation_json=? WHERE attempt_id=?",
                   (received.receipt_id, received.receipt_json, confirmation, current.attempt_id))
    return read_handoff_record(db, current.attempt_id)


def activate_handoff(db, released, *, location, files):
    """대상에서 원본 확인과 같은 수신/내용을 대조해 시도 종료와 활성화를 함께 저장한다."""
    current = _matching_record(db, released)
    _at_location(db, current.target, location)
    if current.phase not in (HandoffPhase.RECEIVED, HandoffPhase.ACTIVE):
        raise Problem("handoff_wrong_phase", "수신한 대상에서만 활성화할 수 있습니다.", 3)
    expected_confirmation = _confirmation(current)
    if (released.phase is not HandoffPhase.RELEASED or not is_identifier(current.receipt_id)
            or released.receipt_id != current.receipt_id or released.receipt_json != current.receipt_json
            or released.confirmation_json != expected_confirmation):
        raise Problem("handoff_not_released", "현재 대상의 수신에 대응하는 원본 확인이 필요합니다.", 3)
    if current.phase is HandoffPhase.ACTIVE:
        if current.confirmation_json != expected_confirmation:
            raise Problem("handoff_receipt_conflict", "활성화한 대상의 원본 확인이 다릅니다.", 3)
        return current
    payload = _check_frozen_content(db, current)
    if _observed_receipt(payload, files, root_identity=current.target.root_identity) != current.receipt_json:
        raise Problem("handoff_receipt_conflict", "활성화 직전 파일이 수신 당시와 다릅니다. 대상 사용을 시작하지 않습니다.", 3)
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 WHERE id=?", (now, current.attempt_id))
    db.execute("UPDATE handoffs SET state='active',source_confirmation_json=?,activated_at=? WHERE attempt_id=?",
               (released.confirmation_json, now, current.attempt_id))
    return read_handoff_record(db, current.attempt_id)
