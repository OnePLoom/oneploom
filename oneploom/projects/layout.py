"""공유 설치와 로컬 상태 이름을 정의하고 로컬 대상의 충돌을 확인한다."""

import stat

from ..errors import Problem


SHARED_DIRECTORY = "oneploom"
LOCAL_DIRECTORY = ".oneploom"


def check_state_layout(root):
    """로컬 대상의 종류와 공유 파일 충돌만 검사한다. 설치 소유를 인증하지 않는다."""
    try:
        local = root / LOCAL_DIRECTORY
        try:
            info = local.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Problem("unsupported_state_location", "로컬 상태 위치에는 링크나 다른 파일 대신 실제 프로젝트 내부 폴더가 필요합니다.", 5)
        for name in ("project.json", "cli.py"):
            try:
                (local / name).lstat()
            except FileNotFoundError:
                continue
            raise Problem("state_layout_conflict", f"{LOCAL_DIRECTORY}에 공유 설치와 충돌하는 파일이 있습니다. 로컬 상태로 사용하거나 자동 제외하지 않습니다.", 3)
    except OSError as error:
        raise Problem("state_access_failed", "로컬 상태의 배치를 확인하지 못했습니다. 기존 자료를 보존합니다.", 3) from error
