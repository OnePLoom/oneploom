"""로컬과 CI에서 같은 Windows 전체 검사와 성공 기준을 사용한다."""

from collections import Counter
from pathlib import Path
import argparse
import json
import platform
import subprocess
import sys
import unittest


# Windows 실행 기록에서 추정한 일반 검사 한 건의 비용이다. 시간 제한에는 쓰지 않는다.
DEFAULT_TEST_MS = 300


def _test_cases(suite):
    """발견 순서와 모듈별 준비/정리 순서를 유지한다."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _test_cases(item)
        else:
            yield item


def _parse_shard(value: str) -> tuple[int, int]:
    try:
        index, count = map(int, value.split("/"))
        if 1 <= index <= count:
            return index, count
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use --shard INDEX/COUNT, with 1 <= INDEX <= COUNT.")


def _module_shards(tests, count: int) -> dict[str, int]:
    """모든 실행기에서 같은 모듈을 같은 분할에 배정한다. 번호는 1부터 시작한다."""
    costs = Counter()
    for test in tests:
        case = type(test)
        costs[case.__module__] += getattr(case, "estimated_test_ms", DEFAULT_TEST_MS)

    # 무거운 모듈부터 현재 총비용이 가장 낮은 곳에 놓는다. 동점은 이름과 번호로 푼다.
    loads = [0] * min(count, len(costs))
    assignments = {}
    for module in sorted(costs, key=lambda name: (-costs[name], name)):
        target = min(range(len(loads)), key=loads.__getitem__)
        assignments[module] = target + 1
        loads[target] += costs[module]
    return assignments


def run_tests(root: Path, shard: tuple[int, int] = (1, 1), *, list_only=False) -> int:
    """전체 발견 후 모듈별로 분할한다. 발견 오류와 건너뜀도 실패다."""
    index, count = shard
    if not 1 <= index <= count:
        raise ValueError("Invalid test shard.")
    loader = unittest.TestLoader()
    tests = list(_test_cases(loader.discover(str(root / "tests"), top_level_dir=str(root))))
    if loader.errors:
        print("\n".join(loader.errors), file=sys.stderr)
        return 1
    ids = [test.id() for test in tests]
    if len(ids) != len(set(ids)):
        print("Duplicate test identifiers were discovered.", file=sys.stderr)
        return 1
    assignments = _module_shards(tests, count)
    selected = [test for test in tests if assignments[type(test).__module__] == index]
    if not selected:
        print("No tests were discovered.", file=sys.stderr)
        return 1
    if list_only:
        print(json.dumps({"discovered": len(tests), "tests": [test.id() for test in selected]}))
        return 0
    print(f"Shard {index}/{count}: {len(selected)} of {len(tests)} discovered tests", flush=True)
    result = unittest.TextTestRunner(verbosity=2, durations=10).run(unittest.TestSuite(selected))
    if result.skipped:
        print("Skipped tests do not count as a complete verification.", file=sys.stderr)
    return 0 if result.wasSuccessful() and not result.skipped else 1


def main() -> int:
    """실행 환경을 확인한 뒤 이 스크립트가 속한 저장소를 검사한다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=_parse_shard, default=(1, 1), metavar="INDEX/COUNT",
                        help="Run one deterministic module partition; default: all tests.")
    parser.add_argument("--list", action="store_true", help="List selected test IDs as JSON.")
    args = parser.parse_args()
    if sys.platform != "win32":
        print("Run the complete test suite on Windows.", file=sys.stderr)
        return 2
    if not args.list:
        print(platform.platform(), flush=True)
        print(sys.version, flush=True)
    try:
        subprocess.run(["git", "--version"], check=True, capture_output=args.list)
        subprocess.run([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$PSVersionTable.PSVersion.ToString()",
        ], check=True, capture_output=args.list)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Cannot verify the test environment: {error}", file=sys.stderr)
        return 2
    return run_tests(Path(__file__).resolve().parents[1], args.shard, list_only=args.list)


if __name__ == "__main__":
    raise SystemExit(main())
