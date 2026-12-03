"""로컬 상태를 만들기 전 공유 제외 규칙과 실제 Git 추적 여부를 확인한다."""

from contextlib import contextmanager
from pathlib import Path
import stat
import subprocess

from ..errors import Problem
from ..platforms.windows.files import protected_file
from .discovery import resolve_project
from .git import _git_environment
from .layout import LOCAL_DIRECTORY, check_state_layout


@contextmanager
def protected_state_exclusion(root: Path):
    """기존 상태 폴더를 확인하고 루트 제외 파일을 읽기 공유로 보호한다.

    파일/폴더나 규칙을 만들지 않는다. 명시적인 Git 강제 추가나 index 변경을
    잠그는 기능, 실행 소유 또는 새 DB 생성 허용을 판정하는 기능은 아니다.
    """
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "발견한 프로젝트 루트에서 제외 상태를 확인해 주세요.", 3)
    check_state_layout(root)
    try:
        info = (root / LOCAL_DIRECTORY).lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Problem("state_exclusion_required", "로컬 상태 위치에는 실제 프로젝트 내부 폴더가 필요합니다.", 3)
        (root / ".gitignore").lstat()
    except FileNotFoundError as error:
        raise Problem("state_exclusion_required", "로컬 상태 폴더와 프로젝트의 공유 Git 제외 규칙을 먼저 준비해 주세요.", 3) from error
    except OSError as error:
        raise Problem("state_access_failed", "로컬 상태 위치 또는 Git 제외 규칙에 접근하지 못했습니다.", 3) from error

    with protected_file(root / ".gitignore", read_shared=True):
        git, env = _git_environment(root)
        _check_exclusion(root, git, env)
        yield


def _check_exclusion(root, git, env):
    try:
        # Windows의 같은 폴더가 index에 다른 대소문자로 등록된 경우도 포함한다.
        tracked = subprocess.run([git, "-C", str(root), "ls-files", "--cached", "-z", "--", f":(icase){LOCAL_DIRECTORY}"],
                                 env=env, capture_output=True, check=True)
        if tracked.stdout:
            raise Problem("state_files_tracked", "로컬 상태 영역에 Git이 추적 중인 파일이 있습니다. 기존 등록을 확인해 주세요.", 3)

        paths = (LOCAL_DIRECTORY, f"{LOCAL_DIRECTORY}/state/state.db")
        result = subprocess.run([git, "-C", str(root), "check-ignore", "--no-index", "--verbose",
                                 "--non-matching", "-z", "--stdin"],
                                input=("\0".join(paths) + "\0").encode("utf8"), env=env, capture_output=True)
        fields = result.stdout.decode("utf8").split("\0")
        record_width = 4  # Git -v -z: source, line, pattern, pathname
        if result.returncode not in (0, 1) or len(fields) != len(paths) * record_width + 1 or fields[-1] != "":
            raise Problem("state_git_lookup_failed", "Git 제외 조회 결과를 확인하지 못했습니다.", 3)
        for index, path in enumerate(paths):
            offset = index * record_width
            source, line, pattern, actual = fields[offset:offset + record_width]
            if actual != path or (line and (not line.isascii() or not line.isdecimal() or int(line) < 1)):
                raise Problem("state_git_lookup_failed", "Git 제외 조회의 경로 또는 규칙 위치가 올바르지 않습니다.", 3)
            if result.returncode != 0 or source != ".gitignore" or not line or not pattern or pattern.startswith("!"):
                raise Problem("state_exclusion_required", f"프로젝트 루트의 .gitignore에서 {LOCAL_DIRECTORY} 폴더 전체를 제외해 주세요.", 3)
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise Problem("state_git_lookup_failed", "Git의 추적/제외 상태를 확인하지 못했습니다. 기존 자료를 보존합니다.", 3) from error
