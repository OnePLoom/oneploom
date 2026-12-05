"""동결할 원본의 전체 DB 사본을 새 후보에 만들고 다시 읽어 대조한다."""

from contextlib import closing
from itertools import zip_longest
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import ReservedDatabase, reserve_database
from .content import iter_database_content
from .database import (SCHEMA_VERSION, _check_identity, _check_request, _check_runtime,
                       _connect, _validated_transaction, inspect_database)


def backup_database(source: Path, destination: Path, *, db_id: str) -> None:
    """새 후보만 복사/검증한다. 기존 대상은 비어 있어도 덮거나 다시 사용하지 않는다.

    호출자는 현재 프로젝트, 실행 소유, 새 후보 생성 허가와 제외 효력, 인계의 준비
    조건을 먼저 확인해야 한다. 대상 식별을 준비 기록에 넣어야 하는 인계에는
    copy_to_reserved_database를 사용한다. 원본은 이 호출 동안 읽기 보호하며 실패/중단 뒤 후보도
    보존한다. 일반 파일/보안 정보 복사와 수신/원본 확인/활성화는 별도 책임이다.
    성공은 같은 DB 내용의 사본 확인이며 그 위치를 운영 DB로 허가하지 않는다.
    """
    _check_runtime()
    _check_request(db_id, SCHEMA_VERSION, True)
    if not isinstance(source, Path) or not isinstance(destination, Path):
        raise Problem("invalid_state_request", "원본과 새 후보 DB에는 확인한 경로를 사용해 주세요.", 2)

    with inspect_database(source) as original:
        _check_identity(original, db_id, SCHEMA_VERSION)
        with reserve_database(destination) as reserved:
            _copy_database(original, reserved.claim_empty(), db_id=db_id)


def copy_to_reserved_database(source: Path, reserved: ReservedDatabase, *, db_id: str) -> None:
    """현재 보호 문맥의 빈 대상에 준비 기록을 포함한 DB 전체를 복사한다.

    호출자가 reserve_database 문맥에서 대상 식별을 원본에 기록한 뒤 사용한다.
    복사 전에 원본의 준비 트랜잭션을 끝내야 한다. 기존 경로나 닫힌 대상을 받아
    다시 열지 않으며 보호의 종료는 호출자가 맡는다. 중단 뒤 같은 빈 후보를 다시
    보호할 수 있는지는 상위 handoff_copy가 실제 준비 기록과 현재 파일로 판단한다.
    소비한 ReservedDatabase 객체 자체를 재사용하지 않는다.
    """
    _check_runtime()
    _check_request(db_id, SCHEMA_VERSION, True)
    if not isinstance(source, Path) or not isinstance(reserved, ReservedDatabase):
        raise Problem("invalid_state_request", "원본 경로와 현재 문맥에서 보호한 빈 DB 대상을 전달해 주세요.", 2)
    destination = reserved.claim_empty()
    with inspect_database(source) as original:
        _check_identity(original, db_id, SCHEMA_VERSION)
        _copy_database(original, destination, db_id=db_id)


def _copy_database(original, destination, *, db_id):
    """호출부가 소비한 새 대상에 복사하고 기존과 같은 전체 검사를 수행한다."""
    sqlite3 = _check_runtime()

    def progress(status, remaining, total):
        # Python backup은 BUSY/LOCKED를 반복하므로 callback에서 즉시 반환한다.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise Problem("state_busy", "DB 사본을 준비할 파일이 사용 중입니다. 남은 후보를 보존하고 상태를 확인해 주세요.", 3)

    try:
        # Backup API가 대상 트랜잭션을 소유한다. BEGIN을 먼저 실행하지 않는다.
        with _connect(destination, write=True) as target:
            original.backup(target, progress=progress, sleep=0)
        # 쓰기 가능한 새 사본을 재연결해 CHECK까지 검사한다. 원본은 읽기 전용이다.
        # 새 사본의 검사는 일반 운영 쓰기가 아니다. 준비 상태도 원문 그대로 대조한다.
        with _validated_transaction(destination, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as target:
            _check_copy(original, target)
    except sqlite3.Error as error:
        raise Problem("state_backup_failed", "DB 사본 생성을 확인하지 못했습니다. 원본과 남은 후보를 보존하고 복구 상태를 확인해 주세요.") from error


def _check_copy(source, target):
    """구조/참조와 전체 스키마/행을 대조한다. 데이터를 재등록하거나 정규화하지 않는다."""
    if (target.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]
            or target.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise Problem("invalid_backup_state", "DB 사본의 구조, 값 또는 참조 검사를 통과하지 못했습니다. 후보를 활성화하지 않습니다.", 3)
    # 복사 직후에는 인계 행도 포함해 전체 내용을 직접 비교한다. 해시 일치로 대신하지 않는다.
    with closing(iter_database_content(source)) as original, closing(iter_database_content(target)) as candidate:
        for left, right in zip_longest(original, candidate):
            if left != right:
                raise Problem("backup_mismatch", "원본과 사본의 구조 또는 기록이 다릅니다. 일부 일치로 완료하지 않습니다.", 3)
