"""한 연결에서 사용자가 허용한 요청과 Codex가 제출한 검토본을 보관한다."""

from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from hashlib import sha256
import json
import secrets
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import protected_root
from ..platforms.windows.ownership import analysis_ownership
from ..projects.config import parse_json
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database
from ..projects.store import read_settings, resolve_saved_connection
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from .manuscript import Edition, validate
from .resumption import ReviewScope, review_changed


def _changed():
    return Problem("connection_changed", "복원 준비 중 연결 또는 상태 DB가 변경됐습니다. "
                   "현재 프로젝트와 WIKI를 확인한 뒤 범위를 다시 선택하세요.", 3)


def _pending():
    return Problem("analysis_pending", "아직 제출된 원고가 없습니다. --resume에서 기록을 확인하고 "
                   "Codex 대화에서 이어가세요.", 3)


def _invalid():
    return Problem("invalid_analysis_record", "보관한 후보를 확인할 수 없습니다. 상태 DB와 백업을 확인하세요. "
                   "기존 결과를 덮거나 같은 요청을 반복하지 않습니다.", 3)


@dataclass(frozen=True)
class AnalysisRecord:
    id: int
    input_ref: str
    source_ref: str
    model_id: str
    name: str
    effort: str | None
    attempts: int
    received: bool
    recheck_of: int | None
    documents_requested: bool = False

    def __post_init__(self):
        labels = (self.model_id, self.name) if self.effort is None else (self.model_id, self.name, self.effort)
        if (any(not isinstance(item, str) or not item.strip() or not item.isprintable() for item in labels)
                or type(self.attempts) is not int or self.attempts < 1
                or self.recheck_of is not None and (type(self.recheck_of) is not int or not 0 < self.recheck_of < self.id)):
            raise _invalid()

    def summary(self):
        return {"id": self.id, "model_id": self.model_id, "name": self.name, "effort": self.effort,
                "attempts": self.attempts, "received": bool(self.received), "recheck_of": self.recheck_of}

    def digest(self, text):
        # 같은 DB의 다른 분석에서 가져온 결과나 모델 정보를 현재 후보로 표시하지 않는다.
        bound = [self.input_ref, self.source_ref, self.model_id, self.name, self.effort, self.attempts,
                 self.recheck_of, bool(self.documents_requested), text]
        return sha256(json.dumps(bound).encode()).hexdigest()


_RECORD_FIELDS = ("analysis_id,input_ref,source_ref,model_id,model_name,effort,attempts,"
                  "candidate IS NOT NULL, recheck_of,documents_requested")
_RECORD = f"SELECT {_RECORD_FIELDS} FROM requirement_analyses "
_RESULT_FIELDS = "candidate,result_sha256,review_revision,feedback,review_ref"


@dataclass(frozen=True)
class Chat:
    key: str
    approved_policy: str | None


@dataclass(frozen=True)
class PendingReview:
    record: AnalysisRecord
    scope: ReviewScope
    remaining: list[int]
    reference: str
    write_pending: bool
    analysis_pending: bool
    full: bool = False


def _unfinished_writes(db):
    rows = db.execute(
        "SELECT json_extract(t.request_json,'$.analysis_id'),json_extract(t.request_json,'$.analysis_ref') "
        "FROM file_edits f JOIN attempts a ON a.id=f.attempt_id JOIN tasks t ON t.id=a.task_id "
        "WHERE f.result_json IS NULL AND json_extract(t.request_json,'$.operation')='wiki.reconstruct'")
    return set(rows)


def _check_unfinished(db, number, ref):
    if (number, ref) in _unfinished_writes(db):
        raise Problem("document_write_pending", "작성 중이던 문서가 있습니다. "
                      f"oneploom reconstruct --draft {number}로 저장 상태부터 확인하세요.", 3)


@dataclass(frozen=True)
class AnalysisStore:
    root: Path
    db_id: str
    project_id: str
    revision: int

    @classmethod
    def open(cls, root, connection):
        path = find_state_database(root)
        if path is None:
            raise _changed()
        with protected_root(root), inspect_database(path) as db:
            saved = read_settings(db, root=root)
            if resolve_saved_connection(db, root, saved) != connection:
                raise _changed()
            columns = {row[1] for row in db.execute("PRAGMA table_info(requirement_analyses)")}
            expected = {"source_ref", "analysis_id", "attempts", "model_id", "model_name", "effort",
                        "review_revision", "feedback", "review_ref", "recheck_of", "workspace",
                        "pending_scope", "scope_sha256", "review_open", "documents_requested"}
            if not expected <= columns:
                raise Problem("analysis_store_missing", "현재 상태 DB에서 복원 기록 구조를 확인하지 못했습니다. "
                              "기존 자료를 보존하고 설치본과 상태 DB를 확인하세요.", 3)
            identifier, = db.execute("SELECT db_id FROM metadata").fetchone()
            return cls(root, identifier, saved.project_id, saved.revision)

    @contextmanager
    def _write(self):
        with protected_root(self.root), protected_state_exclusion(self.root):
            path = find_state_database(self.root)
            if path is None:
                raise _changed()
            with transaction(path, db_id=self.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                settings = read_settings(db, root=self.root, project_id=self.project_id)
                if settings.revision != self.revision:
                    raise _changed()
                yield db

    @contextmanager
    def _read(self):
        path = find_state_database(self.root)
        if path is None:
            raise _changed()
        with protected_root(self.root), inspect_database(path) as db:
            saved = read_settings(db, root=self.root, project_id=self.project_id)
            if (saved.revision != self.revision or
                    db.execute("SELECT db_id FROM metadata").fetchone()[0] != self.db_id):
                raise _changed()
            yield db

    def _permission(self, db, key):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='reconstruction_chats'").fetchone():
            raise Problem("chat_unavailable", "이 DB에서는 대화별 동의를 기록할 수 없습니다. 기존 기록을 유지하고 "
                          "터미널에서 이번 복원을 요청하세요.", 3)
        row = db.execute("SELECT approved_policy FROM reconstruction_chats WHERE thread_key=? AND revision=?",
                         (key, self.revision)).fetchone()
        return row[0] if row else None

    def chat(self, thread_key):
        key = sha256(f"{self.db_id}/{self.project_id}/{thread_key}".encode()).hexdigest()
        with self._read() as db:
            return Chat(key, self._permission(db, key))

    def records(self, source_ref):
        with self._read() as db:
            rows = db.execute(_RECORD + "WHERE source_ref=? ORDER BY analysis_id DESC", (source_ref,))
            return [AnalysisRecord(*row) for row in rows]

    def latest_publication(self, scope, full):
        """같은 선택으로 실제 저장을 시작한 최근 기록을 찾는다. 착수량은 대상 범위를 바꾸지 않는다."""
        query = (f"SELECT {_RECORD_FIELDS}, json_extract(candidate,'$.scope') FROM requirement_analyses "
                 "WHERE workspace=? AND (? IS NULL OR (documents_requested=? AND recheck_of IS NULL)) "
                 "AND json_valid(candidate) "
                 "AND analysis_id IN (SELECT json_extract(request_json,'$.analysis_id') FROM tasks "
                 "WHERE json_extract(request_json,'$.operation')='wiki.reconstruct' "
                 "AND json_extract(request_json,'$.document_batch') IS NOT NULL) ORDER BY analysis_id DESC")
        with self._read() as db:
            for row in db.execute(query, (scope.workspace, full, full)):
                if row[-1] is None:
                    continue
                try:
                    saved = ReviewScope.restore(parse_json(row[-1]))
                except (TypeError, ValueError, KeyError, RecursionError) as error:
                    raise _invalid() from error
                # 번호 없이 조회할 때는 Git 이력이 없으면 이력 선택도 생략된다.
                limit = saved.change_limit if full is None and scope.change_limit is None else scope.change_limit
                if replace(scope, max_documents=saved.max_documents, change_limit=limit) == saved:
                    return AnalysisRecord(*row[:-1]), saved

    def history_options(self, scope):
        """같은 연결과 범위에서 저장된 번호와 선택만 읽는다. 본문과 사용자 답변은 열지 않는다."""
        query = ("SELECT analysis_id,json_extract(coalesce(candidate,pending_scope),'$.scope') "
                 "FROM requirement_analyses WHERE workspace=? AND json_valid(coalesce(candidate,pending_scope)) "
                 "ORDER BY analysis_id DESC")
        options = {}
        with self._read() as db:
            for number, raw in db.execute(query, (scope.workspace,)):
                try:
                    saved = ReviewScope.restore(parse_json(raw))
                except (TypeError, ValueError, KeyError, RecursionError) as error:
                    raise _invalid() from error
                if replace(saved, change_limit=None, max_documents=None) == scope:
                    options.setdefault(saved.change_limit, []).append(number)
        return options

    def load(self, entry):
        with self._read() as db:
            row = db.execute(f"SELECT {_RESULT_FIELDS} FROM requirement_analyses "
                             "WHERE analysis_id=? AND input_ref=? AND source_ref=? AND attempts=?",
                             (entry.id, entry.input_ref, entry.source_ref, entry.attempts)).fetchone()
        if not row:
            raise _changed()
        return self._decode(entry, row)

    @staticmethod
    def _decode(entry, row):
        text, digest, revision, body, ref = row
        if text is None:
            raise _pending()
        try:
            if not isinstance(text, str) or entry.digest(text) != digest:
                raise ValueError
            result = parse_json(text)
            if not isinstance(result, dict):
                raise ValueError
            draft = result.get("manuscript")
            if ("manuscript" not in result and "items" in result
                    or isinstance(draft, dict) and draft.keys() == {"pages", "questions", "review", "outside", "remaining"}):
                raise Problem("old_analysis", "이전 방식의 기록은 보존했습니다. 새 복원에서 사용하려면 "
                              "같은 범위의 분석을 새로 요청하세요. 자동으로 전송하지 않습니다.", 3)
            scope = ReviewScope.restore(result.pop("scope"))
            if result.keys() - {"usage"} != {"manuscript"} or type(revision) is not int or revision < 0:
                raise ValueError
            current = parse_json(body) if revision else result["manuscript"]
            validate(current)
            edition = Edition(digest, revision, current)
            if (edition.reference if revision else None) != ref or not revision and body is not None:
                raise ValueError
            return {**result, "scope": scope, "feedback": edition}
        except (ValueError, TypeError, KeyError, RecursionError) as error:
            raise _invalid() from error

    def reviews(self, workspace, number, *, pending_only):
        """한 조회 시점의 검토 범위를 찾는다. 번호 조회에는 다른 후보를 읽지 않는다."""
        query = (f"SELECT {_RECORD_FIELDS},{_RESULT_FIELDS},review_open,pending_scope,scope_sha256 "
                 "FROM requirement_analyses WHERE workspace=?")
        params = [workspace]
        if number is not None:
            query += " AND analysis_id=?"
            params.append(number)
        if number is None:
            query += " AND (candidate IS NULL OR NOT json_valid(candidate) OR json_type(candidate,'$.items') IS NULL)"
        tasks = []
        record_size = len(fields(AnalysisRecord))
        with self._read() as db:
            unfinished = _unfinished_writes(db)
            if pending_only and number is None:
                # 완료된 후보 본문과 답변을 매번 역직렬화하지 않는다.
                active = sorted(n for n, _ in unfinished)
                query += " AND (review_open=1 OR candidate IS NULL"
                if active:
                    query += " OR analysis_id IN (SELECT value FROM json_each(?))"
                    params.append(json.dumps(active))
                query += ")"
            for row in db.execute(query + " ORDER BY analysis_id", params):
                entry = AnalysisRecord(*row[:record_size])
                if not entry.received:
                    raw, digest = row[-2:]
                    if raw is None:
                        continue
                    if entry.digest(raw) != digest:
                        raise _invalid()
                    try:
                        request = parse_json(raw)
                        scope = ReviewScope.restore(request["scope"])
                        if scope.workspace != workspace or type(request["full"]) is not bool:
                            raise ValueError
                    except (ValueError, KeyError, TypeError, RecursionError) as error:
                        raise _invalid() from error
                    tasks.append(PendingReview(entry, scope, [], digest, False, True, request["full"]))
                    continue
                try:
                    saved = self._decode(entry, row[record_size:-3])
                except Problem as error:
                    if number is None and error.reason == "old_analysis" and (entry.id, entry.input_ref) not in unfinished:
                        continue
                    raise
                scope = saved["scope"]
                if scope is None or scope.workspace != workspace:
                    continue
                feedback = saved["feedback"]
                remaining = feedback.remaining
                writing = (entry.id, entry.input_ref) in unfinished
                if remaining or writing or row[-3] or not pending_only:
                    tasks.append(PendingReview(entry, scope, remaining, feedback.reference,
                                               writing, bool(feedback.manuscript["remaining"]), entry.documents_requested))
        return tasks

    def save_feedback(self, entry, before, after, *, unpublished):
        with analysis_ownership(entry.source_ref), self._write() as db:
            _check_unfinished(db, entry.id, entry.input_ref)
            cursor = db.execute(
                "UPDATE requirement_analyses SET review_revision=?,feedback=?,review_ref=?,review_open=? "
                "WHERE analysis_id=? AND input_ref=? AND result_sha256=? AND review_revision=? AND review_ref IS ?",
                (after.revision, json.dumps(after.values(), ensure_ascii=False), after.reference,
                 bool(unpublished or after.remaining or after.manuscript["remaining"]),
                 entry.id, entry.input_ref, before.candidate_hash, before.revision,
                 before.reference if before.revision else None))
            if cursor.rowcount != 1:
                raise review_changed()

    def authorize_notes(self, entry, positions):
        """터미널에서 사용자가 고른 줄의 위치만 한 번 열 수 있도록 보관한다."""
        key = secrets.token_hex(16)
        text = json.dumps(positions, separators=(",", ":"))
        digest = entry.digest(key + text)
        with self._write() as db:
            _check_unfinished(db, entry.id, entry.input_ref)
            db.execute("INSERT INTO document_analyses(analysis_id,unit,input_ref,candidate,result_sha256,received_at) "
                       "SELECT ?,coalesce(max(unit),0)+1,?,?,?,CURRENT_TIMESTAMP FROM document_analyses "
                       "WHERE analysis_id=?", (entry.id, sha256(key.encode()).hexdigest(), text, digest, entry.id))
        return key

    def close_notes(self, entry, key):
        with self._write() as db:
            db.execute("DELETE FROM document_analyses WHERE analysis_id=? AND input_ref=? AND unit>0",
                       (entry.id, sha256(key.encode()).hexdigest()))

    def take_notes(self, entry, key):
        with self._write() as db:
            row = db.execute("DELETE FROM document_analyses WHERE analysis_id=? AND input_ref=? AND unit>0 "
                             "RETURNING candidate,result_sha256",
                             (entry.id, sha256(key.encode()).hexdigest())).fetchone()
            if row is None or row[0] is None or entry.digest(key + row[0]) != row[1]:
                raise review_changed()
            return parse_json(row[0])

    @contextmanager
    def document_transaction(self, request):
        """승인 기록과 같은 쓰기 트랜잭션에서 분석과 검토 개정을 다시 대조한다."""
        with self._write() as db:
            _check_unfinished(db, request["analysis_id"], request["analysis_ref"])
            row = db.execute(f"SELECT {_RECORD_FIELDS},{_RESULT_FIELDS} FROM requirement_analyses "
                             "WHERE analysis_id=? AND input_ref=?",
                             (request["analysis_id"], request["analysis_ref"])).fetchone()
            size = len(fields(AnalysisRecord))
            if not row:
                raise review_changed()
            saved = self._decode(AnalysisRecord(*row[:size]), row[size:])
            review = saved["feedback"]
            if review.reference != request.get("review_ref") or review.reference != request.get("document_batch"):
                raise review_changed()
            # 승인과 저장 시작을 함께 기록한다. 도중에 끊긴 쓰기는 file_edits에서 찾는다.
            db.execute("UPDATE requirement_analyses SET review_open=? WHERE analysis_id=?",
                       (bool(review.remaining or review.manuscript["remaining"]), request["analysis_id"]))
            yield db

    def open_request(self, ref, source_ref, choice, *, scope, full, parent, existing, chat, permission):
        """같은 원고를 다시 여는 경우에도 이번 대화의 첫 동의는 기록한다."""
        if existing and not chat:
            return existing
        with self._write() as db:
            if chat:
                if self._permission(db, chat.key) != chat.approved_policy:
                    raise Problem("chat_changed", "다른 요청으로 복원 동의가 바뀌었습니다. 범위를 다시 확인하세요.", 3)
                db.execute("INSERT INTO reconstruction_chats(thread_key,revision,approved_policy) VALUES(?,?,?) "
                           "ON CONFLICT(thread_key) DO UPDATE SET revision=excluded.revision, "
                           "approved_policy=excluded.approved_policy", (chat.key, self.revision, permission))
            if existing:
                return existing
            if parent is not None:
                # 승인해 저장한 문서는 현재 전송할 자료와 기준 기록의 지문이 다를 수 있다.
                row = db.execute(_RECORD + "WHERE analysis_id=? AND source_ref=? AND workspace=?",
                                 (parent.id, parent.source_ref, scope["workspace"])).fetchone()
                if not row or not parent.received or AnalysisRecord(*row) != parent:
                    raise _changed()
            labels = (choice["model_id"], choice["name"], choice["effort"])
            recheck_of = parent.id if parent else None
            cursor = db.execute("INSERT INTO requirement_analyses"
                                "(input_ref,source_ref,model_id,model_name,effort,recheck_of,documents_requested) "
                                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(input_ref) DO NOTHING",
                                (ref, source_ref, *labels, recheck_of, full))
            if cursor.rowcount != 1:
                raise _pending()
            entry = AnalysisRecord(*db.execute(_RECORD + "WHERE input_ref=?", (ref,)).fetchone())
            raw = json.dumps({"scope": scope, "full": full}, ensure_ascii=False, separators=(",", ":"))
            db.execute("UPDATE requirement_analyses SET workspace=?,pending_scope=?,scope_sha256=? "
                       "WHERE analysis_id=?", (scope["workspace"], raw, entry.digest(raw), entry.id))
            return entry

    def save_first(self, entry, result, *, unpublished):
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        pending = bool(unpublished or result["manuscript"]["questions"] or result["manuscript"]["remaining"])
        with self._write() as db:
            cursor = db.execute("UPDATE requirement_analyses SET candidate=?, result_sha256=?, received_at=CURRENT_TIMESTAMP, "
                                "pending_scope=NULL, scope_sha256=NULL, review_open=? "
                                "WHERE input_ref=? AND source_ref=? AND attempts=? AND recheck_of IS ? AND candidate IS NULL",
                                (text, entry.digest(text), pending, entry.input_ref, entry.source_ref,
                                 entry.attempts, entry.recheck_of))
            if cursor.rowcount != 1:
                raise _pending()
            return AnalysisRecord(*db.execute(_RECORD + "WHERE analysis_id=?", (entry.id,)).fetchone())
