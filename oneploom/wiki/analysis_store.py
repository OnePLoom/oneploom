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

    def previous(self, ref):
        path = find_state_database(self.root)
        if path is None:
            raise _changed()
        with inspect_database(path) as db:
            saved = read_settings(db, root=self.root, project_id=self.project_id)
            if (saved.revision != self.revision or
                    db.execute("SELECT db_id FROM metadata").fetchone()[0] != self.db_id):
                raise _changed()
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

    def reserve(self, ref):
        with self._write() as db:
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
