"""다른 저장소의 환경 변수를 이어받지 않고 대상 Git을 조회한다."""

import os
import shutil
import subprocess

from ..errors import Problem


def _git_environment(directory):
    git = shutil.which("git")
    if git is None:
        raise Problem("git_not_found", "프로젝트 확인에 필요한 Windows Git을 설치해 주세요.", 3)
    try:
        names = subprocess.run([git, "rev-parse", "--local-env-vars"], cwd=directory,
                               capture_output=True, text=True, encoding="utf-8", errors="strict", check=True)
        env = os.environ.copy()
        for name in names.stdout.splitlines():
            env.pop(name, None)
        # 내부의 고정 조회 패턴을 외부 pathspec 선택으로 다르게 해석하지 않는다.
        for name in ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            env.pop(name, None)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        return git, env
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise Problem("project_lookup_failed", "Git의 저장소 조회 환경을 확인하지 못했습니다.", 3) from error
