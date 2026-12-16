"""작업 사본을 확인한 뒤 현재 프로젝트 DB의 운영 연결을 읽는다."""

from pathlib import Path
import stat

from ..errors import Problem
from ..platforms.windows.files import protected_root
from ..state.database import inspect_database
from .discovery import resolve_project
from .store import read_settings, resolve_saved_connection
from .layout import LOCAL_DIRECTORY, check_state_layout


def load_connection(root: Path):
    """DB 조회와 실제 WIKI 확인을 조합한다. 생성/이전/승인/재개나 실행은 하지 않는다."""
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "연결 조회에는 확인한 프로젝트 루트가 필요합니다.")
    path = find_state_database(root)
    if path is None:
        raise Problem("connection_setup_required", "이 작업 사본의 상태 DB가 없습니다. 새 작업 사본이면 connect로 첫 연결을 준비하세요. 기존 기록이 유실됐다면 남은 파일을 보존하고 백업과 복구 가능 여부부터 확인하세요. 빈 DB를 자동 생성하지 않습니다.", 3)

    with protected_root(root), inspect_database(path) as db:
        saved = read_settings(db, root=root)
        return resolve_saved_connection(db, root, saved)


def find_state_database(root):
    """고정 상태 위치만 검사한다. 부재와 접근 오류, 중단 파일을 구분하고 만들지 않는다."""
    check_state_layout(root)
    directory = root
    try:
        for name in (LOCAL_DIRECTORY, "state"):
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
        raise Problem("state_access_failed", "로컬 기록에 접근하지 못해 새 DB를 만들지 않았습니다. "
                      "기존 계정에서 .oneploom/state의 접근 권한을 확인한 뒤 "
                      "oneploom connect --preview로 연결을 확인해 주세요.") from error
