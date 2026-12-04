"""DB 파일의 물리 배치와 분리해 스키마와 모든 행의 내용 기준을 만든다."""

from contextlib import closing
import json

from ..errors import Problem


def iter_database_content(db, *, handoff_id=None):
    """같은 트랜잭션의 main 스키마와 행을 형식/경계가 있는 바이트로 순회한다.

    기본은 전체 내용이다. 인계 지문에서는 준비된 인계 시도 하나의 handoffs 행만
    제외한다. 그 행의 입력/단계 검증은 호출자가 맡으며 attempts와 다른 이력은
    제외하지 않는다. 쓰기 동결, 파일 목록/소유 확인과 활성화는 수행하지 않는다.
    """
    _check_reader(db)
    if handoff_id is not None:
        rows = db.execute("SELECT 1 FROM main.attempts WHERE id=? AND kind='handoff' AND state='prepared'",
                          (handoff_id,)).fetchall()
        if rows != [(1,)]:
            raise Problem("handoff_not_prepared", "준비된 인계 시도를 확인하지 못했습니다. 기존 기록을 보존해 주세요.", 3)

    # 이 내부 연결에서만 사용하는 정렬 함수다. DB에 저장하지 않으며 순회 종료 때 해제한다.
    function = "_oneploom_content_value"
    db.create_function(function, 1, lambda value: _row_bytes((value,)), deterministic=True)
    try:
        yield _row_bytes(("format", "oneploom.sqlite-content/1"))
        schema = db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY type,name").fetchall()
        for row in schema:
            yield _row_bytes(("schema", *row))
        for kind, name, _, _ in schema:
            if kind != "table":
                continue
            _check_reader(db)
            # xinfo에는 일반/생성 열이 모두 있다. virtual의 숨은 열은 제외한다.
            columns = db.execute("SELECT name FROM pragma_table_xinfo(?, 'main') WHERE hidden<>1 ORDER BY cid",
                                 (name,)).fetchall()
            if not columns:
                raise Problem("invalid_state_content", "내용 대조에 필요한 DB 열을 확인하지 못했습니다.", 3)
            names = [column for column, in columns]
            # 값과 자료형을 함께 인코딩한 BLOB으로 정렬해 NULL, NOCASE, 실수 부호의 동률을 피한다.
            order = ",".join(f"{function}({_identifier(column)})" for column in names)
            selected = ",".join(_identifier(column) for column in names)
            statement = f"SELECT {selected} FROM main.{_identifier(name)}"
            parameters = ()
            if handoff_id is not None and name == "handoffs":
                statement += " WHERE attempt_id IS NOT ? COLLATE BINARY"
                parameters = (handoff_id,)
            yield _row_bytes(("table", name, *names))
            with closing(db.execute(statement + " ORDER BY " + order, parameters)) as rows:
                for row in rows:
                    yield _row_bytes(("row", *row))
            yield _row_bytes(("end", name))
        _check_reader(db)
    finally:
        db.create_function(function, 1, None)


def _check_reader(db):
    if not db.in_transaction:
        raise Problem("state_transaction_required", "DB 내용 대조는 같은 조회 트랜잭션 안에서 끝내야 합니다.", 3)
    if db.row_factory is not None or db.text_factory is not str:
        raise Problem("invalid_state_reader", "값을 변환하지 않는 기본 SQLite 조회 연결이 필요합니다.", 3)


def _identifier(value):
    # 값 바인딩과 달리 SQL 식별자는 직접 인용해야 한다. main 한정으로 TEMP 가림도 피한다.
    return '"' + value.replace('"', '""') + '"'


def _row_bytes(row):
    values = []
    for value in row:
        if value is None:
            values.append(["null"])
        elif type(value) is int:
            values.append(["integer", str(value)])
        elif type(value) is float:
            values.append(["real", value.hex()])
        elif type(value) is str:
            values.append(["text", value])
        elif type(value) is bytes:
            values.append(["blob", value.hex()])
        else:
            raise Problem("invalid_state_content", "SQLite 원래 값의 종류를 확인하지 못했습니다.", 3)
    # JSON 이스케이프와 줄바꿈으로 행/값 경계를 보존한다. BLOB과 REAL도 손실 없이 구분한다.
    try:
        return (json.dumps(values, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf8")
    except UnicodeError as error:
        raise Problem("invalid_state_content", "DB 문자를 UTF-8 내용 기준으로 표현하지 못했습니다.", 3) from error
