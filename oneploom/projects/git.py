"""다른 저장소의 환경 변수를 이어받지 않고 대상 Git을 조회한다."""

import os
import shutil
import subprocess

from ..errors import Problem


def _command_safe_directories(git, directory, environment):
    """호스트가 이번 프로세스에 넘긴 신뢰 목록만 Git의 형식으로 읽는다."""
    if not any(name in environment for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")):
        return []
    result = subprocess.run(
        [git, "config", "--null", "--show-scope", "--get-all", "safe.directory"],
        cwd=directory, env=environment, capture_output=True, text=True,
        encoding="utf-8", errors="strict", check=False,
    )
    if result.returncode == 1 and not result.stdout:
        return []
    fields = result.stdout.split("\0")
    if result.returncode != 0 or fields[-1] != "" or len(fields) % 2 != 1:
        raise Problem("project_lookup_failed", "Git의 기존 신뢰 설정을 확인하지 못했습니다. 현재 실행 환경을 확인해 주세요.", 3)
    return [value for scope, value in zip(fields[0:-1:2], fields[1:-1:2]) if scope == "command"]


def _git_environment(directory):
    git = shutil.which("git")
    if git is None:
        raise Problem("git_not_found", "프로젝트 확인에 필요한 Windows Git을 설치해 주세요.", 3)
    try:
        names = subprocess.run([git, "rev-parse", "--local-env-vars"], cwd=directory,
                               capture_output=True, text=True, encoding="utf-8", errors="strict", check=True)
        env = os.environ.copy()
        trusted = _command_safe_directories(git, directory, env)
        for name in names.stdout.splitlines():
            env.pop(name, None)
        for name in list(env):
            if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
                env.pop(name)
        # 다른 저장소 위치/설정은 제거하되, 호스트가 허용한 기존 신뢰를 지우지 않는다.
        # 새 경로나 '*'를 추가하거나 사용자 Git 설정 파일에 저장하지 않는다.
        if trusted:
            env["GIT_CONFIG_COUNT"] = str(len(trusted))
            for index, value in enumerate(trusted):
                env[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
                env[f"GIT_CONFIG_VALUE_{index}"] = value
        # 내부의 고정 조회 패턴을 외부 pathspec 선택으로 다르게 해석하지 않는다.
        for name in ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            env.pop(name, None)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        return git, env
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise Problem("project_lookup_failed", "Git의 저장소 조회 환경을 확인하지 못했습니다.", 3) from error
