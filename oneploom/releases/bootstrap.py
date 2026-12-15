"""처음 내려받는 표준 라이브러리 전용 진입점."""

import sys

from ..errors import Problem
from .archive import open_manager
from .catalog import select_release


def main():
    try:
        if sys.platform != "win32" or sys.version_info < (3, 13):
            raise Problem("unsupported_python", "Windows에서 Python 3.13 이상을 준비하세요.", 5)
        if len(sys.argv) != 1:
            raise Problem("invalid_input", "최초 설치 명령은 추가 인자 없이 실행하세요.", 2)
        print("OnepLoom 공식 배포본을 확인합니다.", flush=True)
        asset = select_release()
        print(f"호환 버전 {asset.version}을 받아 확인합니다. (조회 시각 {asset.checked_at})", flush=True)
        with open_manager(asset) as run:
            return run("command", "install")
    except Problem as error:
        print(str(error), file=sys.stderr)
        return error.code
    except KeyboardInterrupt:
        print("중단했습니다. 같은 설치 명령으로 진행 상태를 다시 확인하세요.", file=sys.stderr)
        return 4
