"""상태 DB의 새 파일 확보와 기존 DB의 짧은 조회/저장 묶음을 관리한다."""

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import sys

from .errors import Problem
from .platforms.windows.paths import check_local_path, windows_path
from .platforms.windows import files
from .platforms.windows import constants as win32
from .plans.models import TaskPlan
from .plans.store import prepare_task, task_record


SCHEMA_VERSION = 1


@contextmanager
def reserve_database(path: Path):
    """SQLite 초기화/백업에 사용할 새 파일만 확보하고 이름과 부모를 보호한다.

    호출자는 최초 생성의 승인, 위치/소유와 제외 효력을 먼저 확인한다. 부모는
    존재해야 하며 기존 파일은 빈 파일이어도 재사용하지 않는다. 반환한 경로를
    SQLite의 mode=rw로 열고, 모든 연결을 이 문맥 안에서 닫아야 한다.
    읽기/쓰기는 SQLite와 공유한다. 임의 원시 쓰기나 늦은 하드 링크까지 차단하지
    않으며 승인/실행 소유와 SQLite 트랜잭션을 대신하지 않는다.
    이 함수는 스키마/초기 기록을 만들지 않고 오류 뒤 파일을 삭제하지 않는다.
    정상 종료도 DB 초기화 완료가 아니다. 호출자가 실제 기록을 검증해야 한다.
    """
    files.check_file_path(path)
    import msvcrt

    api = files.file_api()
    with files.protected_parents(api, path) as parent:
        access = win32.GENERIC_READ | win32.GENERIC_WRITE | win32.SYNCHRONIZE
        share = win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE
        handle = files.create_handle(parent, path.name, access=access, share=share)
        with files.checked_stream(api, handle, path) as stream:
            yield path
            files.check_handle(api, msvcrt.get_osfhandle(stream.fileno()), path, directory=False)


def state_path(path: Path) -> Path:
    """실제 로컬 파일을 찾는다. 프로젝트 소유와 작업 승인 확인은 호출자의 책임이다."""
    try:
        windows_path(str(path), absolute=True)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise Problem("unsupported_state_file", "상태 DB는 링크가 아닌 단일 일반 파일이어야 합니다.", 5)
        resolved = path.resolve(strict=True)
        check_local_path(resolved)
        return resolved
    except FileNotFoundError as error:
        raise Problem("state_not_found", "기존 상태 DB가 없습니다. 설치 기록과 연결 위치를 확인해 주세요. 빈 DB는 만들지 않습니다.", 3) from error
    except ValueError as error:
        raise Problem("unsupported_state_location", "상태 DB에는 Windows 로컬 파일의 절대 경로가 필요합니다.", 5) from error
    except OSError as error:
        raise Problem("state_access_failed", "상태 DB에 접근하지 못했습니다. 기존 파일과 권한을 확인해 주세요.") from error


def check_identity(connection, db_id: str, schema_version: int) -> None:
    """같은 트랜잭션에서 DB 식별과 호출자가 지원하는 정확한 형식을 대조한다."""
    rows = connection.execute("SELECT singleton, db_id, schema_version FROM metadata").fetchmany(2)
    if (len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1
            or not isinstance(rows[0][1], str) or not rows[0][1].strip()
            or type(rows[0][2]) is not int or rows[0][2] <= 0):
        raise Problem("invalid_state_identity", "상태 DB의 식별 정보가 올바르지 않습니다. 기존 파일을 보존하고 확인해 주세요.")
    if rows[0][1] != db_id:
        raise Problem("state_mismatch", "요청한 상태 DB와 실제 DB의 식별자가 다릅니다. 다른 작업의 기록을 사용하지 않습니다.")
    if rows[0][2] != schema_version:
        raise Problem("unsupported_state_version", "현재 작업이 지원하는 DB 형식과 다릅니다. 자동 변환하지 않습니다.", 5)


@contextmanager
def transaction(path: Path, *, db_id: str, schema_version: int, write: bool = False):
    """검증한 기존 DB를 열고 BEGIN부터 COMMIT/ROLLBACK, 연결 종료까지 관리한다.

    내부 저장 코드만 이 연결을 사용한다. 본문에는 바인딩한 SQL을 두고 파일 변경,
    사용자 대기나 AI 호출, 별도의 트랜잭션 제어/ATTACH를 넣지 않는다.
    이 함수의 성공은 DB 저장의 성공이며 실제 파일 변경의 성공은 아니다.
    """
    _sqlite()
    _check_request(db_id, schema_version, write)
    path = state_path(path)
    with _transaction(path, write=write) as connection:
        check_identity(connection, db_id, schema_version)
        yield connection


def initialize_database(path: Path, *, db_id: str, task: TaskPlan) -> None:
    """없는 파일에 구조와 첫 작업/계획을 함께 저장하고 재연결해 확인한다.

    호출자가 상태 위치의 소유, 제외와 최초 생성 허용을 확인한 뒤 사용한다.
    이미 있는 파일은 비어 있어도 열지 않는다. 오류 뒤 파일/보조 파일을 보존하며,
    재시도는 초기화를 반복하기 전에 기존 기록을 조회해야 한다.
    """
    _sqlite()
    _check_request(db_id, SCHEMA_VERSION, True)
    if not isinstance(task, TaskPlan):
        raise Problem("invalid_task_request", "첫 작업과 계획 입력을 확인해 주세요.", 2)
    expected = task_record(task)
    try:
        schema = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
                           for name in ("schema.sql", "connection.sql", "plan_decisions.sql"))
    except (OSError, UnicodeError) as error:
        raise Problem("state_schema_unavailable", "DB 구조 정의를 읽지 못했습니다. 배포 파일을 확인해 주세요.", 3) from error

    with reserve_database(path):
        with _transaction(path, write=True) as db:
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None:
                raise Problem("state_initialization_conflict", "새 DB 파일에 다른 구조가 있습니다. 덮거나 합치지 않습니다.")
            # autocommit=True이므로 executescript가 기존 BEGIN을 암묵적으로 COMMIT하지 않는다.
            # 배포 SQL에는 트랜잭션 제어를 넣지 않는다. 사용자 값은 아래에서 바인딩한다.
            db.executescript(schema)
            if not db.in_transaction:
                raise Problem("state_transaction_ended", "DB 구조 생성 중 트랜잭션이 종료됐습니다. 남은 파일을 확인해 주세요.")
            db.execute("INSERT INTO metadata(singleton, schema_version, db_id) VALUES(1, ?, ?)",
                       (SCHEMA_VERSION, db_id))
            prepare_task(db, task)
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise Problem("state_constraint_failed", "초기 기록의 참조가 올바르지 않아 저장하지 않습니다.")
            check_identity(db, db_id, SCHEMA_VERSION)
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
            actual = db.execute(
                "SELECT t.id, t.target_json, t.request_json, p.id, p.reason, p.context_json, p.details_json "
                "FROM tasks t JOIN plans p ON p.task_id = t.id WHERE t.id = ? AND p.id = ?",
                (task.task_id, task.plan_id),
            ).fetchone()
            if actual != expected:
                raise Problem("state_initialization_conflict", "저장 뒤 첫 작업/계획이 준비한 내용과 다릅니다. 남은 기록을 확인해 주세요.")


def _sqlite():
    """파일을 만들거나 열기 전에 필요한 실행 환경을 확인한다."""
    if os.name != "nt":
        raise Problem("unsupported_platform", "현재 상태 저장 구현의 지원 대상은 Windows입니다.", 5)
    if sys.version_info < (3, 12):
        raise Problem("sqlite_unavailable", "명시적 트랜잭션 제어를 위해 sqlite3를 포함한 Python 3.12 이상이 필요합니다.", 3)
    try:
        import sqlite3
    except ImportError as error:
        raise Problem("sqlite_unavailable", "현재 Python에 sqlite3가 없습니다. sqlite3를 포함한 Python을 준비해 주세요.", 3) from error
    return sqlite3


def _check_request(db_id, schema_version, write):
    if (not isinstance(db_id, str) or not db_id.strip()
            or type(schema_version) is not int or not 0 < schema_version < 2**63
            or type(write) is not bool):
        raise Problem("invalid_state_request", "DB 식별자, 지원 형식 번호와 조회/쓰기 구분을 확인해 주세요.", 2)
    try:
        db_id.encode("utf-8")
    except UnicodeError as error:
        raise Problem("invalid_state_request", "DB 식별자는 UTF-8로 표현 가능해야 합니다.", 2) from error


@contextmanager
def _transaction(path: Path, *, write: bool):
    """확인한 기존 파일 또는 직접 확보한 새 파일의 공통 SQL 수명을 관리한다."""
    sqlite3 = _sqlite()
    # as_uri가 경로의 #, %와 공백 등을 인코딩한다. URI 옵션을 입력 문자열에 붙이지 않는다.
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    connection = None
    committing = False
    try:
        # 잠금은 즉시 보고한다. 숨은 반복이나 실행 중인 다른 프로세스의 종료는 하지 않는다.
        connection = sqlite3.connect(uri, uri=True, autocommit=True, timeout=0)
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise Problem("unsupported_state_settings", "SQLite 외래키 검사를 활성화할 수 없습니다.", 5)
        if write:
            if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise Problem("unsupported_state_settings", "기존 DB의 journal 방식이 지원하는 DELETE와 다릅니다. 자동 변경하지 않습니다.", 5)
            connection.execute("PRAGMA synchronous = EXTRA")
            if connection.execute("PRAGMA synchronous").fetchone() != (3,):
                raise Problem("unsupported_state_settings", "SQLite 저장 동기화 설정을 확인할 수 없습니다.", 5)
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield connection
            if not connection.in_transaction:
                raise Problem("state_transaction_ended", "저장 코드가 트랜잭션을 먼저 종료했습니다. 작업 식별자로 실제 기록을 다시 확인해야 합니다.")
            committing = True
            connection.execute("COMMIT")
        except BaseException:
            # KeyboardInterrupt/SystemExit도 앞선 SQL만 남기지 않고 호출자에게 전달한다.
            if connection.in_transaction:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error as error:
                    raise Problem("state_rollback_failed", "DB 취소를 확인하지 못했습니다. 재적용 전에 같은 작업 식별자로 기록을 확인해 주세요.") from error
            raise
    except sqlite3.Error as error:
        if committing:
            raise Problem("state_commit_failed", "DB 저장 완료를 확인하지 못했습니다. 같은 작업 식별자로 기록을 조회한 뒤 재개해 주세요.") from error
        code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise Problem("state_busy", "다른 작업이 상태 DB를 사용 중입니다. 그 작업이 끝난 뒤 다시 시도해 주세요.") from error
        if code == sqlite3.SQLITE_CONSTRAINT:
            raise Problem("state_constraint_failed", "저장 기록의 참조 또는 제약조건이 맞지 않아 이번 묶음을 저장하지 못했습니다.") from error
        raise Problem("state_database_failed", "상태 DB 작업에 실패했습니다. 원본을 보존하고 DB 형식, 접근과 복구 상태를 확인해 주세요.") from error
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error as error:
                raise Problem("state_close_failed", "DB 연결 종료를 확인하지 못했습니다. 새 쓰기 전에 같은 작업 기록을 확인해 주세요.") from error
