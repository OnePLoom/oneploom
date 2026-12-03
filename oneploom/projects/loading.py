"""현재 프로젝트의 운영 연결을 읽고 기존 JSON과 DB의 중복 원본을 차단한다."""

from pathlib import Path
import stat

from ..errors import Problem
from ..state.database import inspect_database
from .config import parse_settings
from .connection import resolve_connection
from .discovery import find_module, resolve_project
from .store import read_settings


def load_connection(root: Path):
    """DB 조회와 실제 WIKI 확인을 조합한다. 생성/이전/승인/재개나 실행은 하지 않는다."""
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "연결 조회에는 확인한 프로젝트 루트가 필요합니다.")
    module = find_module(root)
    legacy = {key: module.local[key] for key in ("wiki_path", "codex_path", "launch")
              if module.local is not None and key in module.local}
    parse_settings(legacy)
    path = find_state_database(root)
    if path is None:
        if legacy:
            raise Problem("connection_migration_required", "기존 JSON에 운영 연결이 남아 있습니다. 원문을 보존한 이전이 필요합니다. 아직 자동 이전하지 않습니다.", 3)
        raise Problem("connection_setup_required", "이 작업 사본의 상태 DB가 없습니다. 최초 연결 준비인지 기존 기록 복구인지 확인해야 합니다. 빈 DB를 만들지 않습니다.", 3)

    with inspect_database(path) as db:
        saved = read_settings(db, project_id=module.project_id, root=root)
        if legacy:
            if any(saved.values.get(key) != value for key, value in legacy.items()):
                raise Problem("connection_conflict", "기존 JSON과 DB의 운영 연결이 다릅니다. 어느 쪽도 덮지 않고 이전 상태를 확인해야 합니다.", 3)
            raise Problem("connection_migration_required", "기존 JSON에 같은 운영 연결이 남아 있습니다. 값의 일치만으로 이전 완료를 판단하지 않습니다.", 3)
    return resolve_connection(root, module, saved.values)


def find_state_database(root):
    """고정 상태 위치만 검사한다. 부재와 접근 오류, 중단 파일을 구분하고 만들지 않는다."""
    directory = root
    try:
        for name in (".harness", "state"):
            directory = directory / name
            try:
                info = directory.lstat()
            except FileNotFoundError:
                return None
            if (not stat.S_ISDIR(info.st_mode)
                    or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise Problem("unsupported_state_location", "상태 폴더에는 링크나 다른 파일을 사용할 수 없습니다. 실제 위치를 확인해 주세요.", 5)
        path = directory / "state.db"
        try:
            path.lstat()
        except FileNotFoundError:
            # 본문이 없는데 복구 파일이 남은 경우 새 연결로 초기화하지 않는다.
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    path.with_name(path.name + suffix).lstat()
                except FileNotFoundError:
                    continue
                raise Problem("state_recovery_required", "DB 본문 없이 복구용 파일이 남아 있습니다. 파일을 보존하고 기존 기록을 복구해야 합니다.", 3)
            return None
        return path
    except OSError as error:
        raise Problem("state_access_failed", "상태 위치를 확인하지 못했습니다. 부재로 처리하거나 새 DB를 만들지 않습니다.") from error
