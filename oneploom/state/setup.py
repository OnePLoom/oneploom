"""최초 보존 공간을 프로젝트 위치별로 나누고 새 작업과 기존 후보를 구분한다."""

from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path

from ..errors import Problem
from ..plans.validation import is_identifier
from ..platforms.windows.files import (check_file_path, file_api, handle_path,
                                       protected_directory)
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import local_app_data, windows_path
from ..platforms.windows.security import private_directory


def _setup_location(root):
    if not isinstance(root, Path):
        raise Problem("invalid_state_request", "확인한 프로젝트의 절대 경로가 필요합니다.", 2)
    # 문자열 별칭 대신 실제 열린 폴더의 경로를 분류에 사용한다.
    with protected_directory(root) as handle:
        actual = handle_path(file_api(), handle)
        key = hashlib.sha256(os.path.normcase(str(actual)).encode("utf8")).hexdigest()
    data = local_app_data()
    check_file_path(data)
    with protected_directory(data):
        pass
    base = data / "OnepLoom" / "setup"
    if base.is_relative_to(root) or root.is_relative_to(base):
        raise Problem("unsupported_state_location", "최초 보존 공간과 코드 프로젝트는 서로 포함할 수 없습니다.", 5)
    return base / key


def _existing_records(directory):
    """폴더 안의 모든 직접 자식을 확인한다. DB 부재/손상 때문에 후보를 버리지 않는다."""
    try:
        with protected_directory(directory):
            try:
                with os.scandir(directory) as entries:
                    paths = sorted((Path(entry.path) for entry in entries), key=lambda path: path.name)
            except OSError as error:
                raise Problem("state_access_failed", "최초 보존 기록 목록을 끝까지 확인하지 못했습니다.", 3) from error
            for path in paths:
                with protected_directory(path):
                    pass
            return tuple(paths)
    except Problem as error:
        if error.reason == "file_not_found":
            # 전체 위치가 없을 때만 빈 결과다. 열거 중 사라진 기록은 불명확으로 남긴다.
            try:
                directory.lstat()
            except FileNotFoundError:
                return ()
            except OSError as access_error:
                raise Problem("state_access_failed", "최초 보존 위치의 부재를 확인하지 못했습니다.", 3) from access_error
            raise Problem("state_recovery_required", "목록 확인 도중 최초 보존 기록이 달라졌습니다. 다시 확인해 주세요.", 3) from error
        raise


def find_setup_records(root: Path) -> tuple[Path, ...]:
    """현재 프로젝트 위치의 후보 폴더만 반환하며 생성하거나 DB를 열지 않는다.

    정렬은 표시 순서일 뿐 최신/활성 기록의 선택이 아니다. 빈 결과도 새 설치의
    허가는 아니다. 이동/교체, DB 내용과 작업 사본/인계 대조는 소비자가 확인한다.
    일반 운영 DB 조회에서는 이 함수를 호출하지 않는다.
    """
    return _existing_records(_setup_location(root))


@contextmanager
def reserve_setup_record(root: Path, task_id: str):
    """최초 생성이 허용된 작업에 새 보존 폴더를 확보하고 보호한다.

    호출자는 새 설치와 기록 유실/이동을 먼저 구분한다. 기존 후보가 하나라도
    있으면 빈 폴더여도 재사용하거나 별도 작업으로 우회하지 않는다. 반환한 폴더에
    기존 생성기로 state.db와 첫 기록을 준비할 수 있다. 초기 DB 승인, 인계/정리와
    CLI 재개를 수행하지 않으며 중단 후 폴더와 파일을 그대로 보존한다.
    """
    try:
        name = windows_path(task_id, relative=True)
        if not is_identifier(task_id) or len(name.parts) != 1 or name.name != task_id:
            raise ValueError("single component required")
    except ValueError as error:
        raise Problem("invalid_state_request", "작업 식별자는 Windows의 단일 폴더 이름으로 보존할 수 있어야 합니다.", 2) from error
    with directory_ownership(root) as abandoned:
        if abandoned:
            raise Problem("state_recovery_required", "이전 준비 작업이 비정상 종료됐습니다. 남은 기록을 먼저 확인해 주세요.", 3)
        directory = _setup_location(root)
        with ExitStack() as protection:
            # 현재 사용자 데이터 폴더는 이미 존재해야 하며 제품 하위만 준비한다.
            for parent in (directory.parent.parent, directory.parent, directory):
                protection.enter_context(protected_directory(parent, create=True))
            if _existing_records(directory):
                raise Problem("setup_records_pending", "이 프로젝트 위치의 최초 보존 기록이 남아 있습니다. 기존 작업을 확인한 뒤 재개해 주세요.", 3)
            path = directory / task_id
            protection.enter_context(private_directory(path))
            yield path
