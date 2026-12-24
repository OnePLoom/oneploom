"""다른 저장소의 환경 변수를 이어받지 않고 대상 Git을 조회한다."""

import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess

from ..errors import Problem


def pathspec_groups(paths):
    """끝이 /인 폴더는 하위 항목만, 파일은 그 이름 하나만 Git에 요청한다."""
    group, files, folders, length = [], set(), set(), 0
    for name in sorted(paths):
        path = PurePosixPath(name)
        # 상위 폴더를 통째로 맡았다면 하위 파일의 제외 조건으로 그 범위를 줄이지 않는다.
        if folders and not folders.isdisjoint(path.parents):
            continue
        specs = [f":(literal){name}"]
        if name.endswith("/"):
            folders.add(path)
        else:
            specs.append(f":(exclude,literal){name}/")
        # 제외 조건은 같은 명령의 모든 경로에 적용된다. 따로 맡긴 하위 항목을 가리지 않는다.
        # Windows 명령줄 한도에서 실행 파일과 고정 인자가 들어갈 공간을 남긴다.
        size = len(subprocess.list2cmdline(specs).encode("utf-16-le")) // 2 + 1
        if group and (length + size > 30_000 or path in files or not files.isdisjoint(path.parents)):
            yield group
            group, files, length = [], set(), 0
        group.extend(specs)
        if not name.endswith("/"):
            files.add(path)
        length += size
    if group:
        yield group


class GitQuery:
    """선택한 폴더의 읽기 조회에 같은 Git 환경을 재사용한다. 인자는 제품 코드가 구성한다."""

    def __init__(self, directory):
        self.directory = directory
        self.git, self.environment = _git_environment(directory)

    def run(self, *arguments, allowed=(0,), input=None):
        try:
            result = subprocess.run([self.git, *arguments], cwd=self.directory, env=self.environment,
                                    input=input, capture_output=True, check=False)
        except OSError as error:
            raise Problem("source_git_failed", "선택한 범위의 Git 자료를 조회하지 못했습니다. Git 실행과 접근 상태를 확인해 주세요.", 3) from error
        if result.returncode not in allowed:
            raise Problem("source_git_failed", "선택한 범위의 Git 조회가 실패했습니다. 저장소와 지정한 이력을 확인해 주세요. 원본은 변경하지 않았습니다.", 3)
        return result

    def top_level(self):
        result = self.run("rev-parse", "--show-toplevel", allowed=(0, 128))
        if result.returncode:
            # Git은 저장소가 없거나 신뢰/접근에 실패해도 128을 반환한다.
            for parent in (self.directory, *self.directory.parents):
                try:
                    (parent / ".git").lstat()
                except FileNotFoundError:
                    continue
                raise Problem("git_root_unknown", "Git 작업 폴더의 접근 권한과 연결 상태를 확인하세요.", 3)
            return None
        return Path(result.stdout.decode("utf-8").rstrip("\r\n"))

    def ready_head(self):
        """컨텐츠와 파일명 없이 진행 중인 Git 작업과 현재 커밋만 확인한다."""
        if self.run("diff", "--cached", "--quiet", "--diff-filter=U", "--no-renames", "--no-ext-diff",
                    "--no-textconv", "--ignore-submodules=none", "--", allowed=(0, 1)).returncode:
            raise Problem("commit_conflict", "⚠️ 작업 폴더에 미해결 충돌이 있습니다. "
                          "직접 해결하고 Git 작업을 마친 뒤 ‘이어서 진행해’라고 알려 주세요.", 3)
        metadata = Path(self.run("rev-parse", "--absolute-git-dir").stdout.decode().rstrip("\r\n"))
        if any((metadata / name).exists() for name in
               ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")):
            raise Problem("commit_busy", "진행 중인 Git 작업을 마친 후 다시 확인하세요.", 3)
        head = self.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
        if head.returncode:
            raise Problem("git_head_missing", "현재 브랜치의 커밋을 확인할 수 없습니다. 새 저장소라면 "
                          "선택한 파일로 첫 커밋을 만든 뒤 다시 진행하세요.", 3)
        return head.stdout.decode("ascii").strip()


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
        # 자료 목록 조회 중에도 누락된 객체를 원격에서 자동으로 받아오지 않는다.
        env["GIT_NO_LAZY_FETCH"] = "1"
        return git, env
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise Problem("project_lookup_failed", "Git의 저장소 조회 환경을 확인하지 못했습니다.", 3) from error
