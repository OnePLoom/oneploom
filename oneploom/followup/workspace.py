"""Windows의 작업 사본, 연결, 파일 권한과 실제 파일을 대조하는 경계."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import cached_property
import hashlib
import re

from ..errors import Problem
from ..platforms.windows.files import (candidate_file, directory_identity, observe_file, observe_stream,
                                       place_verified_file, prepared_file_removal,
                                       protected_directory, protected_file, protected_root,
                                       remove_empty_directory, write_verified)
from ..platforms.windows.metadata import check_transfer_metadata
from ..platforms.windows.paths import windows_path
from ..platforms.windows.security import file_access
from ..projects.config import parse_json
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database, load_connection
from ..projects.store import approved_wiki_identity, read_settings
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from .catalog import changed, digest, read_catalog, task_path


@dataclass(frozen=True)
class Record:
    identity: str | None = None
    access: str | None = None
    body: bytes | None = None
    observation: object = None

    def stamp_for(self, sha256):
        """파일, 소유자와 본문의 대응은 접근 규칙이 달라져도 대조할 수 있게 둔다."""
        return f"{digest(self.identity, sha256)}:{self.access}"

    @cached_property
    def stamp(self):
        return self.stamp_for(self.observation.sha256) if self.observation else None

    @property
    def source(self):
        return self.stamp.partition(":")[0] if self.observation else None

    def same_source(self, registered):
        if not self.observation or not isinstance(registered, str):
            return False
        if registered == self.stamp:
            return True
        source, _, access = registered.partition(":")
        return source == self.source and re.fullmatch("[0-9a-f]{64}", access) is not None

    def access_changed(self, registered):
        return registered != self.stamp and self.same_source(registered)


def record_from_observation(stream, actual, data=None):
    """본문을 확인한 핸들을 유지한 채 현재 소유자와 접근 규칙을 대조한다."""
    security = file_access(stream)
    # file_access는 소유자(O)와 접근 규칙(D)만 담은 Windows 보안 설명을 반환한다.
    owner = security.partition("D:")[0]
    if not owner.startswith("O:") or len(owner) == 2:
        raise Problem("state_protection_failed", "기록의 소유자를 확인하지 못했습니다.", 3)
    return Record(digest(actual.file_id, owner), digest(security), data, actual)


def observe_record(stream, path, *, body=False):
    actual, data = observe_stream(stream, path, read_content=body)
    return record_from_observation(stream, actual, data)


class Workspace:
    """호출자는 작업 폴더의 실행 소유와 Git 제외를 끝까지 유지한다."""

    missing = Record()

    def __init__(self, root):
        self.root = root
        self.folder = root / ".oneploom/followup"
        self.path = find_state_database(root)
        if self.path is None:
            raise Problem("connection_setup_required", "연결 기록을 먼저 확인하세요. 진행 메모는 변경하지 않았습니다.", 3)
        self.identity = directory_identity(root)
        self.record_root = directory_identity(self.folder)

    def _connection(self, db):
        saved = read_settings(db, root=self.root)
        version = digest(self.identity, self.record_root, self.db_id, saved.project_id, saved.revision)
        return version, approved_wiki_identity(db, saved)

    def load(self, session, *, selected_only=False):
        with inspect_database(self.path) as db:
            self.db_id = db.execute("SELECT db_id FROM metadata WHERE singleton=1").fetchone()[0]
            self.version, self.wiki = self._connection(db)
            return read_catalog(db, session, selected_only=selected_only)

    def needs_reminder(self, session, guard):
        """중단이나 남은 일이 있을 때만 Git을 확인한다. 제목, 메모와 범위는 조회하지 않는다."""
        with inspect_database(self.path) as db:
            read_settings(db, root=self.root)
            # 전환 중에는 이전 선택의 파일이 이미 이동했을 수 있다.
            current = db.execute(
                "SELECT t.id, t.at_root, json_extract(t.files_json, '$.directory') "
                "FROM followup_registry r LEFT JOIN followup_sessions s ON s.session_key=? AND r.pending IS NULL "
                "LEFT JOIN followup_tasks t ON t.id=s.task_id "
                "WHERE r.pending IS NOT NULL OR EXISTS(SELECT 1 FROM followup_tasks)", (session,)
            ).fetchone()
        if not current:
            return False
        guard.enter_context(protected_state_exclusion(self.root))
        key, main, identity = current
        if key:
            folder = "" if main else task_path(key)
            self.check_task(folder, identity)
            guard.enter_context(protected_file(self.folder / folder / "active.md", read_shared=True))
        return True

    @contextmanager
    def write(self):
        with transaction(self.path, db_id=self.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            if self._connection(db) != (self.version, self.wiki):
                raise changed()
            yield db

    def inspect(self, name, *, body=False, hold=None):
        path = self.folder / name
        try:
            if hold is not None:
                stream = hold.enter_context(protected_file(path, read_shared=True))
                return observe_record(stream, path, body=body)
            with protected_file(path) as stream:
                return observe_record(stream, path, body=body)
        except Problem as error:
            if error.reason != "file_not_found":
                raise
            return Record()

    def exists(self, name):
        try:
            (self.folder / name).lstat()
            return True
        except FileNotFoundError:
            return False

    @staticmethod
    def validate_scope(data):
        if (not isinstance(data, dict) or set(data) - {"code", "wiki"}
                or any(not isinstance(paths, list) for paths in data.values())):
            raise Problem("followup_scope_invalid", "scope에는 code와 wiki의 상대 파일 목록만 지정하세요.", 3)
        try:
            paths = {source: [windows_path(p, relative=True) for p in names] for source, names in data.items()}
            if any(part.casefold() in ("..", ".git", ".oneploom")
                   for group in paths.values() for path in group for part in path.parts):
                raise ValueError
            return paths
        except (TypeError, ValueError) as error:
            raise Problem("followup_scope_invalid", "허용된 원본 안의 일반 파일만 지정하세요.", 3) from error

    def parse_scope(self, body, *, paths=False):
        try:
            value = parse_json(body.decode("utf-8-sig"))
        except (ValueError, TypeError, RecursionError) as error:
            raise Problem("followup_scope_invalid", "작업 범위 기록의 JSON 형식을 확인하세요.", 3) from error
        relative = self.validate_scope(value)
        return relative if paths else value

    def observe_files(self, paths, wiki_identity):
        files = {}
        roots = {"code": self.root}
        with ExitStack() as handles:
            if paths.get("wiki"):
                if wiki_identity != self.wiki:
                    raise Problem("followup_wiki_changed", "다른 WIKI가 연결되었습니다. 이 작업에서 쓸 자료를 먼저 확인하세요.", 3)
                wiki = load_connection(self.root).wiki_root
                handles.enter_context(protected_root(wiki))
                if directory_identity(wiki, operating_root=True) != wiki_identity:
                    raise changed()
                roots["wiki"] = wiki
            for source, group in paths.items():
                for path in dict.fromkeys(group):
                    try:
                        actual = observe_file(roots[source] / path)
                        value = [actual.identity, actual.sha256]
                    except Problem as error:
                        if error.reason != "file_not_found":
                            raise
                        value = None
                    files[source + ":" + path.as_posix()] = value
        return files

    def reserve(self, name, data, access, handles, reserved):
        path = self.folder / name
        stream = handles.enter_context(candidate_file(path))
        blank = observe_record(stream, path)
        reserved[name] = blank.stamp
        if access is not None and access != blank.access:
            raise Problem("followup_access_changed", "기존 기록과 접근 권한이 달라 저장하지 않았습니다. 원본을 확인하세요.", 3)
        expected = blank.stamp_for(hashlib.sha256(data).hexdigest())
        return blank.stamp, expected, lambda: write_verified(stream, path, data)

    def move(self, source, target, expected):
        current = self.inspect(source)
        if not expected or expected != current.stamp:
            raise changed()
        check_transfer_metadata(self.folder / source)
        place_verified_file(self.folder / source, self.folder / target, expected=current.observation)
        if self.inspect(target).stamp != expected:
            raise changed()

    def remove(self, name, expected):
        path = self.folder / name
        current = self.inspect(name)
        if not expected or expected != current.stamp:
            raise changed()
        check_transfer_metadata(path)
        with prepared_file_removal(path, expected=current.observation) as remove:
            remove()

    def create_task(self, folder, guard):
        guard.enter_context(protected_directory(self.folder / "tasks", create=True))
        guard.enter_context(protected_directory(self.folder / folder, create=True, exclusive=True))
        return directory_identity(self.folder / folder)

    def check_task(self, folder, expected):
        actual = directory_identity(self.folder / folder) if folder else self.record_root
        if actual != expected:
            raise changed()

    def remove_empty(self, folder, identity):
        path = self.folder / folder
        try:
            with protected_directory(path):
                if directory_identity(path) != identity or any(path.iterdir()):
                    return
            remove_empty_directory(path, expected_identity=identity)
        except Problem as error:
            if error.reason != "file_not_found":
                raise
