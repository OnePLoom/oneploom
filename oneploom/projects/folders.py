"""첫 연결에서 승인받은 WIKI 한 폴더의 생성과 중단 후 재확인."""

from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_directory, protected_parent, protected_root
from ..state.database import SCHEMA_VERSION, transaction
from .layout import LOCAL_DIRECTORY


def check_destination(root, path):
    if (path == root or not path.name or
            {part.casefold() for part in path.parts} & {".git", ".codex", ".agents", LOCAL_DIRECTORY}):
        raise Problem("invalid_wiki", "프로젝트 루트와 설정·상태 폴더는 WIKI로 쓰지 않습니다. "
                      "문서를 관리할 다른 폴더를 선택해 주세요.", 3)


def require_new_copy(root):
    """DB가 없더라도 기존 로컬 자료가 남았으면 새 사본으로 간주하지 않는다."""
    try:
        entries = (root / LOCAL_DIRECTORY).iterdir()
        if any(entry.name != ".gitignore" for entry in entries):
            raise Problem("state_recovery_required", "기존 로컬 자료가 남아 있습니다. 빈 WIKI나 DB를 만들지 않습니다. "
                          "이 작업 사본의 원래 상태 DB와 백업을 확인해 주세요.", 3)
    except FileNotFoundError:
        return
    except OSError as error:
        raise Problem("state_access_failed", "로컬 자료를 확인할 수 없습니다. 접근 권한을 확인해 주세요.", 3) from error


def _changed():
    return Problem("connection_changed", "확인한 위치가 바뀌었거나 새 폴더의 출처 또는 내용을 확인할 수 없습니다. "
                   "파일은 보존합니다. oneploom connect --cancel로 미적용 계획을 취소한 뒤 "
                   "oneploom connect에서 지금 사용할 폴더를 다시 확인해 주세요.", 3)


def _require_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise Problem("wiki_access_failed", "WIKI 위치를 확인할 수 없습니다. 상위 폴더의 접근 권한을 확인해 주세요.", 3) from error
    raise _changed()


def inspect_parent(root, path):
    check_destination(root, path)
    boundary = protected_root(root) if path.is_relative_to(root) else nullcontext()
    try:
        with boundary, protected_parent(path) as identity:
            _require_absent(path)
            return identity
    except Problem as error:
        if error.reason == "file_not_found":
            raise Problem("wiki_parent_missing", "상위 폴더가 없습니다. 이미 있는 폴더 바로 아래의 위치를 지정해 주세요.", 3) from error
        raise


def _empty_identity(path):
    try:
        if any(path.iterdir()):
            raise _changed()
        return directory_identity(path, operating_root=True)
    except OSError as error:
        raise _changed() from error


def check_created_folder(db, plan_id, decision_id, path, parent_identity):
    record = db.execute("SELECT wiki_identity FROM wiki_creations WHERE plan_id=? AND decision_id=?",
                        (plan_id, decision_id)).fetchone()
    with protected_parent(path) as parent:
        if parent != parent_identity or not record or record[0] != _empty_identity(path):
            raise _changed()


@contextmanager
def create_or_resume(database, review, decision_id, plan, recorded):
    """부모와 대상의 핸들을 연결 저장까지 유지한다. 이름만 같은 폴더를 인수하지 않는다."""
    path = Path(plan["request"]["wiki_path"])
    check_destination(Path(plan["target"]["project_root"]), path)
    plan_id = review.plans[0].plan_id
    with ExitStack() as handles:
        try:
            parent = handles.enter_context(protected_parent(path))
            if parent != plan["change"]["context"]["wiki_parent_identity"]:
                raise _changed()
            if recorded is None:
                _require_absent(path)
            handles.enter_context(protected_directory(path, create=recorded is None, exclusive=recorded is None))
        except Problem as error:
            if error.reason in ("file_not_found", "file_destination_exists", "file_path_changed", "unsupported_file"):
                raise _changed() from error
            if error.reason == "file_access_denied":
                raise Problem("wiki_access_failed", "폴더 준비가 거부됐습니다. 기존 권한을 확인한 뒤 다시 실행하거나 "
                              "oneploom connect --cancel로 계획을 취소하고 다른 위치를 선택해 주세요.", 3) from error
            raise
        identity = _empty_identity(path)
        if recorded is None:
            # 연결 반영이 끊겨도 같은 승인으로 만든 폴더임을 증명할 수 있게 먼저 확정한다.
            with transaction(database, db_id=review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                db.execute("INSERT INTO wiki_creations(plan_id,decision_id,wiki_identity) VALUES(?,?,?)",
                           (plan_id, decision_id, identity))
        elif recorded != (decision_id, identity):
            raise _changed()
        yield
