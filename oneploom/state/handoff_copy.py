"""준비 기록에 고정한 DB 후보의 복사 중단을 재개한다. 파일 인계/활성화는 별도다."""

from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_database, reopen_empty_database
from ..platforms.windows.ownership import directory_ownership
from .access import HandoffPhase, connection_location, same_location
from .backup import copy_to_reserved_database
from .database import SCHEMA_VERSION, transaction
from .handoff_records import _check_frozen_content, _same_transfer, read_handoff_record


def resume_handoff_copy(source: Path, *, db_id: str, handoff_id: str):
    """같은 준비의 빈 후보만 복사하고, 이미 완성한 DB는 읽어 대조한다.

    호출자는 프로젝트의 실행 소유와 최초 인계 허가, Git 제외를 유지해야 한다.
    이 함수도 원본/대상 상태 폴더의 실행을 조정한다. 소유자 종료 관측은 파일을
    쓰는 허가가 아니며 저장된 준비/현재 실제 파일/내용을 모두 다시 확인한다.
    후보 부재, 바뀐 식별과 손상/다른 내용은 보존 후 오류다. 새 대상을 고르거나
    준비 기록을 바꾸지 않으며 반환은 DB 사본 확인일 뿐 파일 수신/활성화가 아니다.
    """
    if not isinstance(source, Path):
        raise Problem("invalid_state_request", "기존 인계 원본의 확인한 DB 경로가 필요합니다.", 2)
    with directory_ownership(source.parent):
        _check_no_companions(source)
        # 같은 조회를 유지해 SQLite를 통한 원본 변경과 준비 대조/복사 사이의 틈을 막는다.
        with transaction(source, db_id=db_id, schema_version=SCHEMA_VERSION) as original:
            prepared = read_handoff_record(original, handoff_id)
            if prepared.phase is not HandoffPhase.PREPARED:
                raise Problem("handoff_copy_not_pending", "DB 복사 준비 단계가 아닙니다. 현재 인계 단계에서 이어가야 합니다.", 3)
            if not same_location(prepared.source, connection_location(original)):
                raise Problem("handoff_location_changed", "준비 기록의 실제 원본 DB와 현재 위치가 다릅니다.", 3)
            _check_frozen_content(original, prepared)
            target = Path(prepared.target.path)
            with directory_ownership(target.parent):
                if directory_identity(target.parent) != prepared.target.root_identity:
                    raise Problem("handoff_location_changed", "준비한 대상 상태 폴더가 달라졌습니다. 후보를 보존합니다.", 3)
                _check_no_companions(target)
                with protected_database(target) as identity:
                    if identity != prepared.target.database_identity:
                        raise Problem("handoff_location_changed", "준비한 대상 DB와 현재 파일의 식별이 다릅니다. 내용을 덮지 않습니다.", 3)
                    try:
                        empty = target.stat().st_size == 0
                    except OSError as error:
                        raise Problem("state_access_failed", "인계 후보의 빈 상태를 확인하지 못했습니다.") from error
                    if empty:
                        with reopen_empty_database(target, expected_identity=identity) as reserved:
                            copy_to_reserved_database(source, reserved, db_id=db_id)
                    with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION) as copied:
                        record = read_handoff_record(copied, handoff_id)
                        _same_transfer(prepared, record)
                        if record.phase not in (HandoffPhase.PREPARED, HandoffPhase.RECEIVED):
                            raise Problem("handoff_record_conflict", "원본의 준비와 대상의 인계 단계가 맞지 않습니다.", 3)
                        if not same_location(record.target, connection_location(copied)):
                            raise Problem("handoff_location_changed", "사본 확인 중 대상 위치 또는 식별이 달라졌습니다.", 3)
                        _check_frozen_content(copied, record)
                        return record


def _check_no_companions(path):
    """남은 journal/WAL 등을 빈 후보나 완료 사본으로 취급하지 않는다."""
    try:
        if any(entry.name.casefold().startswith(path.name.casefold() + "-") for entry in path.parent.iterdir()):
            raise Problem("handoff_database_companions", "인계 DB의 보조 파일이 남아 있습니다. 자동 복사하지 않고 복구 상태를 확인해야 합니다.", 3)
    except OSError as error:
        raise Problem("state_access_failed", "인계 DB의 보조 파일 여부를 확인하지 못했습니다.") from error
