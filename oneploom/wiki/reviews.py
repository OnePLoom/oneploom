"""문서 검토를 마친 범위의 비교 기준을 프로젝트 DB에 유지한다."""

from hashlib import sha256
import json
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import directory_identity, observe_file
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database
from ..projects.privacy import private_source_reason
from ..projects.store import read_settings, resolve_saved_connection
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from .review_changes import ReviewChanges, code_paths


def _digest(*values):
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _changed():
    return Problem("document_review_changed", "확인한 코드, 문서 또는 연결이 달라졌습니다. "
                   "같은 범위로 --changes를 다시 조회하고 달라진 부분을 검토하세요.", 3)


def _previous(db, selection):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='document_reviews'").fetchone():
        raise Problem("document_review_unavailable", "이 프로젝트 DB에는 문서 검토 기준이 없습니다. "
                      "기존 자료를 보존하고 역할과 범위만 지정해 원문 위치를 조회한 뒤 직접 대조하세요.", 3)
    return db.execute("SELECT context_hash, head_oid, pending_hash, documents_hash "
                      "FROM document_reviews WHERE selection=?", (selection,)).fetchone()


def _document_hash(entries, root, wiki):
    # 선택한 연결과 실제 원문만 비교한다. 다른 기능의 위치표 순번 변경은 무시한다.
    documents = {}
    for entry in entries:
        path = Path(entry["path"])
        owner = wiki if path.is_relative_to(wiki) else root
        if private_source_reason(path.relative_to(owner)):
            raise Problem("invalid_document_scope", "비공개 파일이 연결돼 있습니다. 문서 위치표를 확인하세요.", 3)
        observed = observe_file(path)
        for ref in entry["references"]:
            key = _digest(ref["root"], ref["path"], ref["role"], ref["scope"], ref.get("section"))
            documents[key] = (path.relative_to(owner).as_posix(), observed.sha256)
    return _digest(documents)


def review_documents(root, connection, entries, *, roles, scope, paths, files, record):
    wiki = connection.wiki_root
    paths = code_paths(root, wiki, paths, files)
    selection = _digest(scope, sorted(set(roles)), paths)
    database = find_state_database(root)
    if database is None:
        raise _changed()
    with inspect_database(database) as db:
        settings = read_settings(db, root=root)
        if resolve_saved_connection(db, root, settings) != connection:
            raise _changed()
        db_id, = db.execute("SELECT db_id FROM metadata").fetchone()
        previous = _previous(db, selection)

    # Git과 원문 조회 중에는 DB 잠금을 유지하지 않는다.
    changes = ReviewChanges(root, wiki, paths)
    work = changes.working()
    context = _digest(settings.revision, directory_identity(wiki), work.branch)
    current = (context, work.head, work.pending_hash, _document_hash(entries, root, wiki))
    same_context = previous is not None and previous[0] == context
    committed = changes.committed(previous[1], work.head) if same_context else None
    comparable = committed is not None
    pending_changed = previous[2] != current[2] if comparable else None
    documents_changed = previous[3] != current[3] if comparable else None
    # 다른 경로의 커밋으로 HEAD만 바뀌거나 이미 검토한 편집이 그대로면 재검토하지 않는다.
    needs_review = not comparable or bool(committed) or pending_changed or documents_changed
    token = _digest(db_id, selection, previous, current, committed)
    if record is not None:
        if token != record:
            raise _changed()
        if not needs_review:
            return {"recorded": False, "head": previous[1]}
        with protected_state_exclusion(root), transaction(
                database, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            saved = read_settings(db, root=root, project_id=settings.project_id)
            if saved != settings or _previous(db, selection) != previous:
                raise _changed()
            db.execute("INSERT INTO document_reviews(selection,context_hash,head_oid,pending_hash,documents_hash) "
                       "VALUES(?,?,?,?,?) ON CONFLICT(selection) DO UPDATE SET "
                       "context_hash=excluded.context_hash, head_oid=excluded.head_oid, "
                       "pending_hash=excluded.pending_hash, documents_hash=excluded.documents_hash",
                       (selection, *current))
            if _previous(db, selection) != current:
                raise _changed()
        return {"recorded": True, "head": work.head}

    baseline = "comparable" if comparable else "invalidated"
    return {
        "baseline": "missing" if previous is None else baseline,
        "needs_review": needs_review,
        "since": previous[1] if comparable else None, "head": work.head,
        "committed": committed, "staged": work.staged, "unstaged": work.unstaged, "untracked": work.untracked,
        "pending_changed": pending_changed, "documents_changed": documents_changed,
        "review_token": token,
    }
