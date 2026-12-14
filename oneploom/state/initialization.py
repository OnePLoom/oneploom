"""상태 DB의 구조와 첫 작업 생성을 한 저장 묶음으로 조합한다."""

from importlib.resources import files
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import reserve_database
from ..plans.models import TaskPlan
from ..plans.store import prepare_task, task_record
from .database import (SCHEMA_VERSION, _check_identity, _check_request, _check_runtime,
                       _open_transaction, transaction)


def initialize_database(path: Path, *, db_id: str, task: TaskPlan, prepare=None):
    """없는 파일에 구조와 첫 작업/계획을 함께 저장하고 재연결해 확인한다.

    호출자가 상태 위치의 소유, 제외와 최초 생성 허용을 확인한 뒤 사용한다.
    이미 있는 파일은 비어 있어도 열지 않는다. 오류 뒤 파일/보조 파일을 보존하며,
    재시도는 초기화를 반복하기 전에 기존 기록을 조회해야 한다. prepare는 제품 내부의
    동기 준비 함수이며 같은 연결에서 추가 기록을 만든다. 파일 변경, 사용자 대기,
    트랜잭션 제어를 넣지 않는다. 그 반환값은 COMMIT과 첫 기록 재조회 뒤 전달한다.
    """
    _check_runtime()
    _check_request(db_id, SCHEMA_VERSION, True)
    if not isinstance(task, TaskPlan):
        raise Problem("invalid_task_request", "첫 작업과 계획 입력을 확인해 주세요.", 2)
    if prepare is not None and not callable(prepare):
        raise Problem("invalid_task_request", "최초 준비에는 제품 내부의 동기 함수를 사용해야 합니다.", 2)
    expected = task_record(task)
    try:
        schema_root = files(__package__).joinpath("sql")
        schema = "\n".join(schema_root.joinpath(name).read_text(encoding="utf-8")
                           for name in ("schema.sql", "connection.sql", "plan_decisions.sql", "repair.sql",
                                        "registration.sql", "file_edits.sql", "harness.sql", "handoff_cleanup.sql",
                                        "reconstruction.sql", "document_reviews.sql"))
    except (OSError, UnicodeError) as error:
        raise Problem("state_schema_unavailable", "DB 구조 정의를 읽지 못했습니다. 배포 파일을 확인해 주세요.", 3) from error

    with reserve_database(path) as reserved:
        with _open_transaction(reserved.claim_empty(), write=True) as db:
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
            result = prepare(db) if prepare is not None else None
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise Problem("state_constraint_failed", "초기 기록의 참조가 올바르지 않아 저장하지 않습니다.")
            _check_identity(db, db_id, SCHEMA_VERSION)
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION) as db:
            actual = db.execute(
                "SELECT t.id, t.target_json, t.request_json, p.id, p.reason, p.context_json, p.details_json "
                "FROM tasks t JOIN plans p ON p.task_id = t.id WHERE t.id = ? AND p.id = ?",
                (task.task_id, task.plan_id),
            ).fetchone()
            if actual != expected:
                raise Problem("state_initialization_conflict", "저장 뒤 첫 작업/계획이 준비한 내용과 다릅니다. 남은 기록을 확인해 주세요.")
        return result
