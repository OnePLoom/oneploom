"""내려받은 배포 폴더에서 실행하는 외부 관리 도구."""

from pathlib import Path
import sys


def main():
    if sys.version_info < (3, 13) or sys.platform != "win32":
        print("Windows의 Python 3.13 이상으로 실행해 주세요.", file=sys.stderr)
        return 5
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root / "lib"))
    try:
        from oneploom.commands.management import main as run
        return run(release_root=root)
    except KeyboardInterrupt:
        return 4
    except Exception:
        print("관리 코드를 실행하지 못했습니다. 공식 릴리스 ZIP을 새 폴더에 다시 풀고 실행해 주세요.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
