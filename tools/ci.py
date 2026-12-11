"""CI 변경 분류와 필수 검사 판정. 제품 실행에는 사용하지 않는다."""

import argparse
import json
import os
from pathlib import Path
import subprocess


DOCUMENTS = frozenset({"README.md", "CONTRIBUTING.md", ".github/pull_request_template.md"})


def needs_tests(paths: list[str]) -> bool:
    """확인된 개발 안내만 제외한다. 새 경로와 빈 비교는 전체 검사한다."""
    return not paths or any(
        path not in DOCUMENTS and not (
            path.startswith(".github/ISSUE_TEMPLATE/") and path.endswith(".md")
            and "/" not in path.removeprefix(".github/ISSUE_TEMPLATE/")
        ) for path in paths
    )


def plan(event: str, root: Path) -> bool:
    """PR 시험 병합의 첫 부모와 비교한다. main과 불확실한 비교는 전체다."""
    if event != "pull_request":
        return True
    try:
        parents = subprocess.check_output(
            ["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd=root, stderr=subprocess.PIPE,
        ).split()
        if len(parents) != 3:
            return True
        changes = subprocess.check_output([
            "git", "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD", "--",
        ], cwd=root, stderr=subprocess.PIPE).decode("utf-8").split("\0")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return True
    return needs_tests([path for path in changes if path])


def checks_passed(needs: dict) -> bool:
    """선택 결과와 하위 job 결과를 대조해 예상 밖 생략을 실패로 처리한다."""
    planning = needs.get("plan", {})
    tests = needs.get("tests", {})
    if planning.get("result") != "success":
        return False
    selection = planning.get("outputs", {}).get("run_tests")
    if selection == "true":
        return tests.get("result") == "success"
    if selection == "false":
        return tests.get("result") == "skipped"
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "check"))
    args = parser.parse_args()
    if args.command == "plan":
        run_tests = str(plan(os.environ.get("GITHUB_EVENT_NAME", ""), Path.cwd())).lower()
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(f"run_tests={run_tests}\n")
        print("Full Windows verification." if run_tests == "true" else
              "Development documentation only; Windows product tests are not required.")
        return 0
    if checks_passed(json.loads(os.environ["NEEDS_JSON"])):
        print("All required checks passed for the selected scope.")
        return 0
    print("Required checks failed, were cancelled, or did not run as expected.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
