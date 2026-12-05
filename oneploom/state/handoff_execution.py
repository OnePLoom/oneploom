"""최초 기록을 새 상태 위치로 인계하고, 기록한 단계에서 중단 작업을 재개한다."""

from contextlib import ExitStack
import json
from pathlib import Path
from uuid import uuid4

from ..errors import Problem
from ..plans.validation import is_identifier
from ..platforms.windows import files
from ..platforms.windows.metadata import check_transfer_metadata
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.security import check_private_child, private_directory
from .access import HandoffLocation, HandoffPhase, check_operating_state, connection_location, same_location
from .backup import copy_to_reserved_database
from .database import SCHEMA_VERSION, transaction
from .handoff import observe_handoff_backups, observe_registered_handoff_files, read_handoff_references
from .handoff_copy import _check_no_companions, resume_handoff_copy
from .handoff_files import _inspect_tree, copy_handoff_file_contents
from .handoff_records import (_same_transfer, activate_handoff, handoff_transaction, prepare_handoff_record,
                              read_handoff_record, receive_handoff, release_handoff)
from .inventory import observe_handoff_inventory


def _read_record(path, db_id, handoff_id, *, source):
    with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
        rows = db.execute("SELECT attempt_id FROM handoffs").fetchall()
        if not rows and source:
            if db.execute("SELECT kind,state,cancel_requested_at,unresolved_reason FROM attempts WHERE id=?",
                          (handoff_id,)).fetchone() != ("handoff", "prepared", None, None):
                raise Problem("handoff_not_prepared", "최초 인계 시도를 먼저 준비해야 합니다.", 3)
            if db.execute("SELECT 1 FROM attempts WHERE id<>? AND state<>'ended' LIMIT 1", (handoff_id,)).fetchone():
                raise Problem("handoff_attempts_pending", "다른 실행이 끝나지 않아 인계를 시작하지 않습니다.", 3)
            return None
        if rows != [(handoff_id,)]:
            raise Problem("handoff_record_conflict", "같은 최초 인계의 기록만 이어갈 수 있습니다.", 3)
        record = read_handoff_record(db, handoff_id)
        if not same_location(record.source if source else record.target, connection_location(db)):
            raise Problem("handoff_location_changed", "기록한 실제 인계 위치가 달라졌습니다. 기존 자료를 보존합니다.", 3)
        if not source and record.phase is HandoffPhase.ACTIVE:
            check_operating_state(db)
        return record


def _check_metadata(root, directories, paths, *, private=False):
    check_transfer_metadata(root, directory=True)
    check_transfer_metadata(root / "state.db")
    if private:
        check_private_child(root / "state.db")
    for relative in directories:
        check_transfer_metadata(root / relative, directory=True)
        if private:
            check_private_child(root / relative, directory=True)
    for relative in paths:
        check_transfer_metadata(root / relative)
        if private:
            check_private_child(root / relative)


def _prepare(source, target, db_id, handoff_id):
    with transaction(source, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
        references = read_handoff_references(db, handoff_id=handoff_id)
        location = connection_location(db)
    inventory = observe_handoff_inventory(source.parent,
        observe_registered_handoff_files(source.parent, references),
        observe_handoff_backups(source.parent, references))
    _check_metadata(source.parent, inventory.directories, (item.path for item in inventory.files))
    # 기존 폴더/빈 파일은 소유한 후보로 추정하지 않는다. 실패 잔여물도 삭제하지 않는다.
    with private_directory(target.parent), directory_ownership(target.parent):
        with files.reserve_database(target) as reserved:
            destination = HandoffLocation(str(target), files.directory_identity(target.parent), reserved.identity)
            with handoff_transaction(source, db_id=db_id, handoff_id=handoff_id) as db:
                record = prepare_handoff_record(db, handoff_id=handoff_id, source=location,
                                                 target=destination, inventory=inventory)
            copy_to_reserved_database(source, reserved, db_id=db_id)
        return record


def _finish(source, target, original, copied, db_id, handoff_id):
    payload = json.loads(original.payload_json)
    source_files = _inspect_tree(source.parent, original, payload, source=True)
    target_files = _inspect_tree(target.parent, copied, payload, source=False)
    _check_metadata(source.parent, payload["directories"], source_files)
    _check_metadata(target.parent, payload["directories"], target_files, private=True)
    # 관측한 본문을 기록 전환 동안 고정한다. DB는 별도 짧은 트랜잭션으로 저장한다.
    with ExitStack() as guard:
        for root, observed in ((source.parent, source_files), (target.parent, target_files)):
            for relative in payload["directories"]:
                guard.enter_context(files.protected_directory(root / relative))
            for item in observed.values():
                guard.enter_context(files.verified_file(root / item.path, expected=item.file))
        if copied.phase is HandoffPhase.PREPARED:
            with handoff_transaction(target, db_id=db_id, handoff_id=handoff_id) as db:
                copied = receive_handoff(db, copied, location=connection_location(db),
                                         files=tuple(target_files.values()), receipt_id=str(uuid4()))
        with handoff_transaction(source, db_id=db_id, handoff_id=handoff_id) as db:
            released = release_handoff(db, copied, location=connection_location(db),
                                       source_files=tuple(source_files.values()), target_files=tuple(target_files.values()))
        with handoff_transaction(target, db_id=db_id, handoff_id=handoff_id) as db:
            return activate_handoff(db, released, location=connection_location(db), files=tuple(target_files.values()))


def handoff_state(source: Path, target: Path, *, db_id: str, handoff_id: str):
    """같은 인계의 준비부터 실제 운영 활성화까지 완료하거나 기록/원본을 보존한다.

    프로젝트 업무의 승인, 대상 선택과 Git 제외는 호출자가 먼저 확인해야 한다.
    이 함수는 두 상태 위치만 다루며 원본 삭제/이전 버전 마이그레이션을 하지 않는다.
    이미 활성화한 대상은 초기 복사본의 내용으로 되돌리거나 다시 덮지 않는다.
    """
    if (not isinstance(source, Path) or not isinstance(target, Path)
            or not is_identifier(db_id) or not is_identifier(handoff_id)):
        raise Problem("invalid_state_request", "확인한 두 DB 경로와 같은 인계 식별자가 필요합니다.", 2)
    files.check_file_path(source)
    files.check_file_path(target)
    if (source.name != "state.db" or target.name != "state.db" or source == target
            or source.parent in target.parents or target.parent in source.parents):
        raise Problem("handoff_location_conflict", "서로 포함하지 않는 별도 상태 폴더의 state.db를 지정해야 합니다.", 2)
    with directory_ownership(source.parent):
        _check_no_companions(source)
        original = _read_record(source, db_id, handoff_id, source=True)
        if original is None:
            original = _prepare(source, target, db_id, handoff_id)
        if Path(original.target.path) != target:
            raise Problem("handoff_location_changed", "준비한 인계 대상을 다른 경로로 바꾸지 않습니다.", 3)
        with directory_ownership(target.parent), files.protected_database(target) as identity:
            if (identity != original.target.database_identity
                    or files.directory_identity(target.parent) != original.target.root_identity):
                raise Problem("handoff_location_changed", "준비한 대상의 실제 폴더/파일이 달라졌습니다.", 3)
            _check_no_companions(target)
            # 빈 후보는 기록한 식별이 맞을 때만 재개한다. 임의의 부분 DB는 보존한다.
            if original.phase is HandoffPhase.PREPARED:
                copied = resume_handoff_copy(source, db_id=db_id, handoff_id=handoff_id)
            else:
                copied = _read_record(target, db_id, handoff_id, source=False)
            _same_transfer(original, copied)
            if copied.phase is HandoffPhase.ACTIVE:
                if (original.phase is not HandoffPhase.RELEASED
                        or original.confirmation_json != copied.confirmation_json):
                    raise Problem("handoff_record_conflict", "활성화한 대상과 원본 확인이 다릅니다.", 3)
                return copied
            with private_directory(target.parent, create=False):
                if copied.phase is HandoffPhase.PREPARED:
                    copy_handoff_file_contents(source, db_id=db_id, handoff_id=handoff_id)
                    copied = _read_record(target, db_id, handoff_id, source=False)
                return _finish(source, target, original, copied, db_id, handoff_id)
