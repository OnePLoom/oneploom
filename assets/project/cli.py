"""프로젝트에 설치되는 진입 파일. 실행 코드는 이 파일과 함께 배치된 lib에서 읽는다."""

from pathlib import Path
import sys


def main():
    if sys.version_info < (3, 13):
        print("OnepLoom 실행에는 Python 3.13 이상이 필요합니다.", file=sys.stderr)
        return 5
    module = Path(__file__).resolve().parent
    library = module / "lib/oneploom"
    if not (library / "__init__.py").is_file() or not (library / "cli.py").is_file():
        print("프로젝트 실행 코드가 없습니다. 공유 설치 자료의 lib 폴더를 확인해 주세요.", file=sys.stderr)
        return 3
    # 호출한 프로젝트의 패키지를 다른 프로젝트나 사용자 site-packages보다 먼저 찾는다.
    sys.path.insert(0, str(module / "lib"))
    try:
        from oneploom.cli import main as run
        return run(module_path=module)
    except KeyboardInterrupt:
        return 4
    except Exception:
        print("프로젝트 코드를 불러오지 못했습니다. Python 지원 버전과 공유 설치 자료를 확인해 주세요.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
