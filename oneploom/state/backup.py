"""동결할 원본의 전체 DB 사본을 새 후보에 만들고 다시 읽어 대조한다."""

from itertools import zip_longest
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import reserve_database
from .database import (SCHEMA_VERSION, _check_identity, _check_request, _check_runtime,
                       _connect, inspect_database, transaction)


def backup_database(source: Path, destination: Path, *, db_id: str) -> None:
    """새 후보만 복사/검증한다. 기존 대상은 비어 있어도 덮거나 다시 사용하지 않는다.

    호출자는 현재 프로젝트, 실행 소유, 새 후보 생성 허가와 제외 효력, 인계의 준비
    기록을 먼저 확인해야 한다. 원본은 이 호출 동안 읽기 보호하며 실패/중단 뒤 후보도
    보존한다. 일반 파일/보안 정보 복사와 수신/원본 확인/활성화는 별도 책임이다.
    성공은 같은 DB 내용의 사본 확인이며 그 위치를 운영 DB로 허가하지 않는다.
    """
    sqlite3 = _check_runtime()
    _check_request(db_id, SCHEMA_VERSION, True)
    if not isinstance(source, Path) or not isinstance(destination, Path):
        raise Problem("invalid_state_request", "원본과 새 후보 DB에는 확인한 경로를 사용해 주세요.", 2)

    def progress(status, remaining, total):
        # Python backup은 BUSY/LOCKED를 반복하므로 callback에서 즉시 반환한다.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise Problem("state_busy", "DB 사본을 준비할 파일이 사용 중입니다. 남은 후보를 보존하고 상태를 확인해 주세요.", 3)

    with inspect_database(source) as original:
        _check_identity(original, db_id, SCHEMA_VERSION)
        with reserve_database(destination):
            try:
                # Backup API가 대상 트랜잭션을 소유한다. BEGIN을 먼저 실행하지 않는다.
                with _connect(destination, write=True) as target:
                    original.backup(target, progress=progress, sleep=0)
                # 쓰기 가능한 새 사본을 재연결해 CHECK까지 검사한다. 원본은 읽기 전용이다.
                with transaction(destination, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as target:
                    _check_copy(original, target)
            except sqlite3.Error as error:
                raise Problem("state_backup_failed", "DB 사본 생성을 확인하지 못했습니다. 원본과 남은 후보를 보존하고 복구 상태를 확인해 주세요.") from error


def _check_copy(source, target):
    """구조/참조와 전체 스키마/행을 대조한다. 데이터를 재등록하거나 정규화하지 않는다."""
    if (target.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]
            or target.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise Problem("invalid_backup_state", "DB 사본의 구조, 값 또는 참조 검사를 통과하지 못했습니다. 후보를 활성화하지 않습니다.", 3)
    schema_sql = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
    schema = source.execute(schema_sql).fetchall()
    if target.execute(schema_sql).fetchall() != schema:
        raise Problem("backup_mismatch", "원본과 사본의 DB 구조가 다릅니다. 자료를 보존해 주세요.", 3)
    for kind, name, _, _ in schema:
        if kind != "table":
            continue
        # 이름은 sqlite_schema의 값이지만 SQL 식별자로 다시 인용한다.
        table = '"' + name.replace('"', '""') + '"'
        keys = source.execute("SELECT name FROM pragma_table_info(?) WHERE pk>0 ORDER BY pk", (name,)).fetchall()
        order = ",".join('"' + key.replace('"', '""') + '"' for key, in keys) if keys else "rowid"
        statement = f"SELECT * FROM {table} ORDER BY {order}"
        # 한 행씩 비교해 큰 이력을 전부 메모리에 올리지 않는다. 끝이 다른 경우도 실패다.
        for left, right in zip_longest(source.execute(statement), target.execute(statement)):
            if (left is None or right is None or left != right
                    or any(type(a) is not type(b) for a, b in zip(left, right))):
                raise Problem("backup_mismatch", "원본과 사본의 기록이 다릅니다. 일부 행의 일치로 완료하지 않습니다.", 3)
