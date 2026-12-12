"""동의한 복원 분석 한 건을 같은 연결에서만 시작하고, 결과가 확인된 후보를 다시 읽는다."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from ..errors import Problem
from ..projects.config import parse_json
from ..projects.connection import resolve_connection
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database
from ..projects.store import read_settings
from ..state.database import SCHEMA_VERSION, inspect_database, transaction


def _changed():
    return Problem("connection_changed", "복원 준비 중 연결 또는 상태 DB가 변경됐습니다. "
                   "현재 프로젝트와 WIKI를 확인한 뒤 범위를 다시 선택하세요.", 3)


def _pending():
    return Problem("analysis_pending", "같은 입력에 대한 분석을 이미 요청했거나 전송 직전에 중단됐습니다. "
                   "사용량과 응답을 확인할 때까지 같은 원문을 다시 보내지 않습니다.", 3)


@dataclass(frozen=True)
class ChatSettings:
    model_id: str | None = None
    model: str | None = None
    effort: str | None = None
    approved_policy: str | None = None


@dataclass(frozen=True)
class Chat:
    key: str
    settings: ChatSettings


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
        with inspect_database(path) as db:
            saved = read_settings(db, root=root)
            if resolve_connection(root, saved.values) != connection:
                raise _changed()
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='requirement_analyses'").fetchone():
                raise Problem("analysis_store_missing", "현재 상태 DB에서 복원 기록 구조를 확인하지 못했습니다. "
                              "기존 자료를 보존하고 설치본과 상태 DB를 확인하세요.", 3)
            identifier, = db.execute("SELECT db_id FROM metadata").fetchone()
            return cls(root, identifier, saved.project_id, saved.revision)

    @contextmanager
    def _write(self):
        with protected_state_exclusion(self.root):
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
        with inspect_database(path) as db:
            saved = read_settings(db, root=self.root, project_id=self.project_id)
            if (saved.revision != self.revision or
                    db.execute("SELECT db_id FROM metadata").fetchone()[0] != self.db_id):
                raise _changed()
            yield db

    def _settings(self, db, key):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='reconstruction_chats'").fetchone():
            raise Problem("chat_unavailable", "이 DB는 대화별 모델을 지원하지 않습니다. 기존 기록을 유지하고 "
                          "--chat 없이 이번 복원을 진행하세요.", 3)
        row = db.execute("SELECT model_id,model,effort,approved_policy FROM reconstruction_chats "
                         "WHERE thread_key=? AND revision=?", (key, self.revision)).fetchone()
        return ChatSettings(*row) if row else ChatSettings()

    def chat(self, thread_key):
        key = sha256(f"{self.db_id}/{self.project_id}/{thread_key}".encode()).hexdigest()
        with self._read() as db:
            return Chat(key, self._settings(db, key))

    def _save_settings(self, db, chat, settings):
        if self._settings(db, chat.key) != chat.settings:
            raise Problem("chat_changed", "다른 요청으로 복원 설정이 바뀌었습니다. 모델을 다시 확인하세요.", 3)
        if settings != chat.settings:
            db.execute("INSERT INTO reconstruction_chats(thread_key,revision,model_id,model,effort,approved_policy) "
                       "VALUES(?,?,?,?,?,?) ON CONFLICT(thread_key) DO UPDATE SET revision=excluded.revision, "
                       "model_id=excluded.model_id,model=excluded.model,effort=excluded.effort, "
                       "approved_policy=excluded.approved_policy",
                       (chat.key, self.revision, settings.model_id, settings.model, settings.effort, settings.approved_policy))

    def set_chat_model(self, chat, choice):
        settings = ChatSettings(choice["model_id"], choice["model"], choice["effort"], chat.settings.approved_policy)
        with self._write() as db:
            self._save_settings(db, chat, settings)

    def previous(self, ref):
        with self._read() as db:
            row = db.execute("SELECT candidate, result_sha256 FROM requirement_analyses WHERE input_ref=?", (ref,)).fetchone()
        if row is None:
            return None
        text, digest = row
        if text is None:
            raise _pending()
        try:
            if not isinstance(text, str) or sha256(text.encode()).hexdigest() != digest:
                raise ValueError
            result = parse_json(text)
            if not isinstance(result, dict) or result.keys() != {"items", "usage"}:
                raise ValueError
            return result
        except (ValueError, RecursionError) as error:
            raise Problem("invalid_analysis_record", "보관한 후보를 확인할 수 없습니다. 상태 DB와 백업을 확인하세요. "
                          "기존 결과를 덮거나 같은 요청을 반복하지 않습니다.", 3) from error

    def reserve(self, ref, *, chat=None, settings=None):
        with self._write() as db:
            if chat is not None:
                self._save_settings(db, chat, settings)
            cursor = db.execute("INSERT INTO requirement_analyses(input_ref) VALUES (?) ON CONFLICT(input_ref) DO NOTHING", (ref,))
            if cursor.rowcount != 1:
                raise _pending()

    def complete(self, ref, result):
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        with self._write() as db:
            cursor = db.execute("UPDATE requirement_analyses SET candidate=?, result_sha256=?, received_at=CURRENT_TIMESTAMP "
                                "WHERE input_ref=? AND candidate IS NULL", (text, sha256(text.encode()).hexdigest(), ref))
            if cursor.rowcount != 1:
                raise _pending()
