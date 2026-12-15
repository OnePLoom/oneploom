"""확인한 작업 사본의 위치 변경. 최초 인계와 이전 계획은 원래 위치의 기록으로 보존한다."""

from dataclasses import dataclass
from pathlib import Path

from ..errors import Problem
from ..plans.models import PlanDecision
from ..plans.store import read_current_decision
from ..platforms.windows.files import directory_identity, protected_directory
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import catalog_path, windows_path
from ..state.database import SCHEMA_VERSION, inspect_database, move_transaction, transaction
from . import catalog
from .changes import record_move
from .config import parse_settings
from .connection import resolve_connection
from .exclusion import protected_state_exclusion
from .layout import LOCAL_DIRECTORY
from .loading import find_state_database, load_connection
from .planning import check_project
from .store import pending_connection_tasks, read_move_source, read_settings


CATALOG_PENDING = ("WIKI 재연결은 저장됐습니다. 목록 파일과 사용 중인 창을 확인한 뒤 새 위치에서 "
                   "oneploom projects reconnect --project . 을 다시 실행하면 목록만 마무리합니다.")


@dataclass(frozen=True)
class Relocation:
    db_id: str
    revision: int
    project_id: str
    previous: Path
    root: Path
    previous_wiki: Path
    wiki: Path
    wiki_identity: str
    codex: str | None
    registered: bool


def _check_pending(db):
    for (plan_id,) in db.execute("SELECT plan_id FROM harness_installations WHERE completed_at IS NULL"):
        decision = read_current_decision(db, plan_id)
        if not decision or decision[3] != PlanDecision.CANCELLED:
            raise Problem("harness_plan_pending", "이전 위치에서 준비 중이던 하네스가 있습니다. 원래 위치에서 준비를 마치거나 취소한 뒤 옮겨 주세요.", 3)
    if next(pending_connection_tasks(db), None) is not None:
        raise Problem("connection_plan_pending", "이전 위치의 WIKI 변경이 남았습니다. 원래 위치에서 oneploom connect로 마치거나 --cancel로 취소한 뒤 옮겨 주세요.", 3)
    if db.execute("SELECT 1 FROM project_moves WHERE catalog_pending=1 LIMIT 1").fetchone():
        raise Problem("catalog_move_pending", "앞선 이동의 목록 처리가 남았습니다. 직전 위치에서 oneploom을 실행해 마친 뒤 다시 옮겨 주세요.", 3)


def _destination(root, previous, wiki, settings, requested):
    internal = wiki.is_relative_to(previous)
    candidate = root / wiki.relative_to(previous) if internal else wiki
    if requested is not None:
        try:
            candidate = root / windows_path(requested)
        except ValueError as error:
            raise Problem("invalid_input", "옮긴 WIKI의 실제 폴더 경로를 지정해 주세요.", 2) from error
    try:
        resolved = resolve_connection(root, settings | {"wiki_path": str(candidate)}).wiki_root
    except Problem as error:
        raise Problem(error.reason, "연결했던 WIKI가 필요합니다. 폴더와 접근 권한을 확인하세요. 함께 옮겼다면 oneploom projects reconnect --project . --wiki PATH로 위치를 지정하세요.", error.code) from error
    if resolved.is_relative_to(root) != internal:
        raise Problem("wiki_scope_changed", "내부와 외부 WIKI를 전환할 수 없습니다. 원래 방식으로 같은 WIKI를 지정해 주세요.", 3)
    return resolved


def _plan(db, root, requested):
    saved, previous = read_move_source(db, root)
    if previous == root:
        return None
    _check_pending(db)
    wiki, _ = parse_settings(saved.values)
    if wiki is None or saved.revision == 2**63 - 1:
        raise Problem("invalid_connection_state", "이전 연결의 위치와 변경 번호를 확인할 수 없습니다. 기존 자료를 보존해 주세요.", 3)
    target = _destination(root, previous, wiki, saved.values, requested)
    identity = directory_identity(target)
    # 직전 변경이 connect였든 위치 이동이었든 당시 확인한 바로 그 WIKI여야 한다.
    observations = db.execute(
        "SELECT json_extract(c.after_json,'$.wiki_path'), json_extract(p.context_json,'$.wiki_identity') "
        "FROM attempt_connections c JOIN attempts a ON a.id=c.attempt_id JOIN plans p ON p.id=a.plan_id "
        "WHERE c.after_revision=? AND a.state='ended'", (saved.revision,)).fetchall()
    if observations != [(str(wiki), identity)]:
        raise Problem("wiki_changed", "기존 WIKI와 같은 폴더인지 확인할 수 없습니다. 복사본으로 바꾸지 않습니다. --wiki PATH로 원래 WIKI를 지정해 주세요.", 3)
    db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
    try:
        registered = any(Path(value).as_posix() == previous.as_posix() for value in catalog.read_catalog(catalog_path()))
    except Problem:
        # 목록 문제로 직접 시작을 막지 않는다. 이후에도 옛 항목이 있을 때만 옮긴다.
        registered = True
    return Relocation(db_id, saved.revision, saved.project_id, previous, root, wiki, target, identity,
                      saved.values.get("codex_path"), registered)


def preview(root, requested=None, *, inspect_only=False):
    """프로젝트와 기존 WIKI만 확인한다. 확인 대기에는 잠금이나 쓰기 트랜잭션을 남기지 않는다."""
    check_project(root)
    path = find_state_database(root)
    if path is None:
        raise Problem("connection_setup_required", "이전 연결이 없습니다. 새 작업 사본은 oneploom으로 준비해 주세요.", 3)
    with directory_ownership(root), inspect_database(path) as db:
        plan = _plan(db, root, requested)
        if not plan and inspect_only and pending_catalog(db, root):
            raise Problem("catalog_move_pending", CATALOG_PENDING, 3)
        return plan


def pending_catalog(db, root):
    row = db.execute("SELECT revision,state_path,catalog_pending FROM project_moves ORDER BY revision DESC LIMIT 1").fetchone()
    if row and row[2]:
        saved = read_settings(db, root=root)
        source = db.execute("SELECT json_extract(before_json,'$.project_root'),json_extract(after_json,'$.project_root') "
                            "FROM attempt_connections WHERE after_revision=?", (row[0],)).fetchone()
        if (not source or source[1] != str(root) or saved.revision < row[0]
                or Path(row[1]) != root / LOCAL_DIRECTORY / "state/state.db"):
            raise Problem("state_mismatch", "목록 변경 대상이 현재 연결과 다릅니다. 현재 위치와 등록 목록을 확인해 주세요.", 3)
        try:
            previous = Path(windows_path(source[0], absolute=True))
        except ValueError as error:
            raise Problem("state_mismatch", "이전 등록 경로가 올바르지 않습니다. 현재 목록을 보존합니다.", 3) from error
        return db.execute("SELECT db_id FROM metadata").fetchone()[0], row[0], previous


def finish_catalog(root, path, pending):
    """프로젝트 실행 소유 안에서 목록을 먼저 대조하고 성공했을 때만 후처리 표시를 내린다."""
    db_id, revision, previous = pending
    try:
        catalog.move(catalog_path(), previous, root)
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            if pending_catalog(db, root) != pending:
                raise Problem("state_mismatch", "목록 변경의 기준이 달라졌습니다.", 3)
            db.execute("UPDATE project_moves SET catalog_pending=0 WHERE revision=?", (revision,))
    except Problem as error:
        raise Problem("catalog_move_pending", CATALOG_PENDING) from error


def apply(root, plan, *, evidence=None):
    """확인 직후 실제 대상과 변경 번호를 재검사한다. 목록 교체는 DB 커밋 뒤에만 수행한다."""
    check_project(root)
    with directory_ownership(root), protected_state_exclusion(root):
        path = find_state_database(root)
        if path is None:
            raise Problem("state_mismatch", "기존 DB가 없습니다. 원래 작업 폴더와 상태 파일을 확인해 주세요.", 3)
        if plan:
            previous_path = plan.previous / LOCAL_DIRECTORY / "state/state.db"
            with protected_directory(plan.wiki), move_transaction(path, db_id=plan.db_id, previous_path=previous_path) as db:
                if _plan(db, root, str(plan.wiki)) != plan:
                    raise Problem("connection_changed", "확인한 연결 또는 등록이 바뀌었습니다. 새 위치를 다시 확인해 주세요.", 3)
                record_move(db, plan, evidence=evidence)
                db.execute("INSERT INTO project_moves(revision,state_path,catalog_pending) VALUES (?,?,?)",
                           (plan.revision + 1, str(path), plan.registered))
        with inspect_database(path) as db:
            pending = pending_catalog(db, root)
        if pending:
            finish_catalog(root, path, pending)
        return load_connection(root)
