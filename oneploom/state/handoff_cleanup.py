"""현재 상태에 필요한 사본을 확인한 뒤 외부 최초 사본의 알려진 항목만 정리한다."""

from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path

from ..errors import Problem
from ..plans.validation import json_object
from ..platforms.windows import files
from ..platforms.windows.ownership import directory_ownership
from .access import HandoffPhase, connection_location, same_location
from .database import SCHEMA_VERSION, inspect_database, transaction
from .handoff_copy import _check_no_companions
from .handoff_format import HandoffCleanupState, HandoffPresence, relative_file
from .handoff_records import _check_frozen_content, _same_transfer, read_handoff_record


def _exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _plan(source, db_id, record):
    """완료된 원본과 실제 사본을 대조한다. 본문은 복제하지 않고 소유 관측만 남긴다."""
    if not _exists(source.parent):
        return {"entries": {}}
    if files.directory_identity(source.parent) != record.source.root_identity:
        raise Problem("handoff_location_changed", "외부 최초 사본의 폴더가 바뀌어 보존합니다.", 3)
    _check_no_companions(source)
    with transaction(source, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
        original = read_handoff_record(db, record.attempt_id)
        _same_transfer(original, record)
        if (original.phase is not HandoffPhase.RELEASED or original.confirmation_json != record.confirmation_json
                or not same_location(original.source, connection_location(db))):
            raise Problem("handoff_pending", "원본의 인계 완료를 확인하지 못해 보존합니다.", 3)
        payload = _check_frozen_content(db, original)
    entries = {}
    received = {item["path"]: item["file"] for item in json.loads(record.receipt_json)["files"]}
    for entry in payload["files"]:
        if entry["presence"] != HandoffPresence.PRESENT:
            continue
        name = entry["path"]
        relative_file(name)
        observed = files.observe_file(source.parent / name)
        if (observed.identity != entry["basis"]["identity"]
                or (observed.sha256, observed.size) != (entry["sha256"], entry["size"])):
            raise Problem("handoff_copy_mismatch", "외부 사본이 바뀌어 보존합니다.", 3)
        entries[name] = {"file": asdict(observed), "target": received[name]}
    # DB는 일반 파일을 정리한 뒤 마지막으로 제거한다. 현용 DB에는 쓰지 않는다.
    entries["state.db"] = {"file": asdict(files.observe_file(source))}
    for name in payload["directories"]:
        relative_file(name)
        entries[name] = {"directory": files.directory_identity(source.parent / name)}
    entries["."] = {"directory": record.source.root_identity}
    return {"entries": entries}


def _observe(target, db_id, identifier, name, state, reason=None):
    state = HandoffCleanupState(state).value
    with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
        previous = db.execute("SELECT state,reason FROM handoff_cleanup_observations WHERE handoff_id=? AND path=? ORDER BY id DESC LIMIT 1",
                              (identifier, name)).fetchone()
        if previous != (state, reason):
            db.execute("INSERT INTO handoff_cleanup_observations(handoff_id,path,state,reason) VALUES(?,?,?,?)",
                       (identifier, name, state, reason))


def _entries(manifest, record):
    """재개 목록도 원래 인계 범위를 벗어난 경로나 새 소유 주장으로 사용하지 않는다."""
    try:
        payload = json.loads(record.payload_json)
        received = {item["path"]: item["file"] for item in json.loads(record.receipt_json)["files"]}
        originals = {item["path"]: item for item in payload["files"] if item["presence"] == HandoffPresence.PRESENT}
        entries = manifest["entries"]
        if set(manifest) != {"entries"} or not isinstance(entries, dict):
            raise ValueError("manifest fields")
        if entries and set(entries) != {".", "state.db", *payload["directories"], *originals}:
            raise ValueError("handoff scope")
        for name, entry in entries.items():
            if name in (".", *payload["directories"]):
                if set(entry) != {"directory"} or not isinstance(entry["directory"], str) or not entry["directory"]:
                    raise ValueError("directory identity")
                if name == "." and entry["directory"] != record.source.root_identity:
                    raise ValueError("source root")
            else:
                expected_fields = {"file"} if name == "state.db" else {"file", "target"}
                if set(entry) != expected_fields:
                    raise ValueError("file fields")
                observed = files.FileObservation(**entry["file"])
                if name == "state.db":
                    if observed.identity != record.source.database_identity:
                        raise ValueError("source database")
                else:
                    relative_file(name)
                    original = originals[name]
                    if (entry["target"] != received[name] or observed.identity != original["basis"]["identity"]
                            or (observed.sha256, observed.size) != (original["sha256"], original["size"])):
                        raise ValueError("source or destination changed")
        return entries
    except (ValueError, KeyError, TypeError) as error:
        raise Problem("handoff_cleanup_changed", "정리 목록과 원래 인계 범위가 달라 자료를 보존합니다.", 3) from error


def _remove(source, name, entry):
    path = source.parent / name
    if not _exists(path):
        return
    if "directory" in entry:
        files.remove_empty_directory(path, expected_identity=entry["directory"])
    else:
        with files.prepared_file_removal(path, expected=files.FileObservation(**entry["file"])) as remove:
            remove()


def _clean(target, db_id, record):
    with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
        saved = db.execute("SELECT manifest_json,completed_at FROM handoff_cleanup WHERE handoff_id=?", (record.attempt_id,)).fetchone()
        if saved is not None and saved[1] is not None:
            return {"status": "complete", "removed": 0, "retained": []}
    source = Path(record.source.path)
    if source.parent == target.parent or source.parent in target.parents or target.parent in source.parents:
        raise Problem("handoff_location_conflict", "현용 상태와 겹치는 원본은 정리하지 않습니다.", 3)
    with ExitStack() as guard:
        if _exists(source.parent):
            guard.enter_context(directory_ownership(source.parent))
            if files.directory_identity(source.parent) != record.source.root_identity:
                raise Problem("handoff_location_changed", "원본 폴더가 교체되어 보존합니다.", 3)
            _check_no_companions(source)
        manifest = json.loads(saved[0]) if saved else _plan(source, db_id, record)
        entries = _entries(manifest, record)
        # 원본을 없애는 동안 필요한 대상 사본의 변경/삭제를 막는다.
        for name, entry in entries.items():
            if "target" in entry:
                relative_file(name)
                guard.enter_context(files.verified_file(target.parent / name, expected=files.FileObservation(**entry["target"])))
        if saved is None:
            with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                db.execute("INSERT INTO handoff_cleanup(handoff_id,manifest_json) VALUES(?,?)",
                           (record.attempt_id, json_object(manifest)))
        with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
            removed = {row[0] for row in db.execute("SELECT path FROM handoff_cleanup_observations WHERE handoff_id=? AND state='removed'", (record.attempt_id,))}
        # 빈 폴더는 마지막에, 루트는 소유 핸들을 반환한 뒤 제거한다.
        names = sorted((name for name in entries if name != "."),
                       key=lambda name: ("directory" in entries[name], name == "state.db", -len(Path(name).parts), name))
        count = 0
        for name in names:
            if name in removed:
                continue
            try:
                _remove(source, name, entries[name])
            except (Problem, OSError) as error:
                reason = error.reason if isinstance(error, Problem) else "cleanup_access_failed"
                _observe(target, db_id, record.attempt_id, name, HandoffCleanupState.RETAINED, reason)
                return {"status": "pending", "removed": count, "retained": [{"path": name, "reason": reason}]}
            _observe(target, db_id, record.attempt_id, name, HandoffCleanupState.REMOVED)
            count += 1
    if "." in entries and "." not in removed:
        try:
            _remove(source, ".", entries["."])
        except (Problem, OSError) as error:
            reason = error.reason if isinstance(error, Problem) else "cleanup_access_failed"
            _observe(target, db_id, record.attempt_id, ".", HandoffCleanupState.RETAINED, reason)
            return {"status": "pending", "removed": count, "retained": [{"path": ".", "reason": reason}]}
        _observe(target, db_id, record.attempt_id, ".", HandoffCleanupState.REMOVED)
        count += 1
    with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
        db.execute("UPDATE handoff_cleanup SET completed_at=? WHERE handoff_id=?",
                   (datetime.now(timezone.utc).isoformat(), record.attempt_id))
    return {"status": "complete", "removed": count, "retained": []}


def cleanup_handoff(target):
    """완료한 인계의 후처리만 수행한다. 실패해도 현용 연결과 사본을 보존한다."""
    source_root = None
    try:
        with directory_ownership(target.parent):
            with inspect_database(target) as db:
                rows = db.execute("SELECT attempt_id FROM handoffs").fetchall()
                if not rows:
                    return {"status": "complete", "removed": 0, "retained": []}
                if len(rows) != 1:
                    raise Problem("handoff_record_conflict", "동일한 최초 인계를 확인하지 못해 원본을 보존합니다.", 3)
                record = read_handoff_record(db, rows[0][0])
                source_root = str(Path(record.source.path).parent)
                if record.phase is not HandoffPhase.ACTIVE or not same_location(record.target, connection_location(db)):
                    raise Problem("handoff_pending", "대상 활성화 전에는 최초 사본을 정리하지 않습니다.", 3)
                db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
            result = _clean(target, db_id, record)
            return result | ({"source_root": source_root} if result["status"] == "pending" else {})
    except (Problem, OSError) as error:
        reason = error.reason if isinstance(error, Problem) else "cleanup_access_failed"
        return {"status": "pending", "removed": 0, "retained": [{"reason": reason}], "source_root": source_root}
