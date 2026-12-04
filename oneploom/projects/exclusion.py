"""공유/내부 제외 규칙을 보호하고 허용된 최초 준비에서만 새 규칙을 만든다."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import subprocess

from ..errors import Problem
from ..platforms.windows.files import candidate_file, file_state, protected_directory, protected_file
from .discovery import resolve_project
from .git import _git_environment
from .layout import LOCAL_DIRECTORY, check_state_layout


@contextmanager
def protected_state_exclusion(root: Path, *, prepare=False):
    """상태 쓰기보다 먼저 제외 규칙과 index를 확인하고 규칙을 읽기 보호한다.

    기본은 읽기 전용이다. prepare=True는 최초 준비가 허용된 호출이며 호출자가
    실행 소유를 유지해야 한다. 충분한 공유 규칙은 그대로 사용한다. 없으면
    새 내부 규칙만 준비하며 기존 내용이나 추적 상태를 고치지 않는다.
    강제 add/index의 외부 변경을 잠그거나 새 DB 생성의 허가를 판정하지 않는다.
    """
    if type(prepare) is not bool:
        raise Problem("invalid_connection_request", "최초 제외 규칙의 준비 허용 여부가 올바르지 않습니다.", 2)
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "발견한 프로젝트 루트에서 제외 상태를 확인해 주세요.", 3)
    check_state_layout(root)
    area = root / LOCAL_DIRECTORY
    git, env = _git_environment(root)
    _check_tracked(root, git, env)
    if not prepare and not area.exists():
        raise Problem("state_exclusion_required", "로컬 상태 폴더와 Git 제외 규칙을 먼저 준비해 주세요.", 3)
    with ExitStack() as protection:
        try:
            protection.enter_context(protected_directory(area, create=prepare))
            check_state_layout(root)
            shared = root / ".gitignore"
            try:
                shared.lstat()
            except FileNotFoundError:
                pass
            else:
                protection.enter_context(protected_file(shared, read_shared=True))

            shared_rules = _ignore_rules(root, git, env, (LOCAL_DIRECTORY, f"{LOCAL_DIRECTORY}/state/state.db"))
            if not all(source == ".gitignore" and pattern and not pattern.startswith("!")
                       for source, pattern in shared_rules):
                internal = area / ".gitignore"
                expected = None
                try:
                    internal.lstat()
                except FileNotFoundError:
                    if not prepare:
                        raise Problem("state_exclusion_required", "로컬 상태 전체를 보호하는 Git 제외 규칙이 필요합니다.", 3) from None
                    _check_empty_area(area, protection)
                    expected = _create_rules(internal)
                stream = protection.enter_context(protected_file(internal, read_shared=True))
                if expected is not None and file_state(stream) != expected:
                    raise Problem("state_exclusion_changed", "준비한 제외 파일이 달라졌습니다. 기존 자료를 보존하고 확인해 주세요.", 3)
                _check_internal_rules(stream)
                paths = tuple(f"{LOCAL_DIRECTORY}/{name}" for name in (".gitignore", "state", "state/state.db"))
                if not all(pattern and not pattern.startswith("!") for _, pattern in _ignore_rules(root, git, env, paths)):
                    raise Problem("state_exclusion_required", "내부 제외 규칙의 실제 Git 적용을 확인하지 못했습니다.", 3)
            _check_tracked(root, git, env)
            check_state_layout(root)
        except OSError as error:
            raise Problem("state_access_failed", "로컬 상태 위치 또는 Git 제외 규칙에 접근하지 못했습니다. 기존 자료를 보존합니다.", 3) from error
        yield


def _check_empty_area(area, protection):
    """기존 자료를 새 규칙으로 숨기지 않는다. 빈 상태 폴더만 준비 흔적으로 허용한다."""
    for entry in area.iterdir():
        if entry.name.casefold() != "state":
            raise Problem("state_exclusion_required", "기존 로컬 자료가 있는 위치에 새 제외 규칙을 자동 추가하지 않습니다. 남은 자료를 확인해 주세요.", 3)
        protection.enter_context(protected_directory(entry))
        if any(entry.iterdir()):
            raise Problem("state_exclusion_required", "기존 상태 기록을 먼저 확인해 주세요. 제외 규칙을 새로 만들어 숨기지 않습니다.", 3)


def _create_rules(path):
    """빈 파일을 포함해 기존 이름을 덮지 않는다. 중단된 새 파일도 자동 삭제하지 않는다."""
    with candidate_file(path) as stream:
        body = b"*\n"
        if stream.write(body) != len(body):
            raise Problem("state_exclusion_write_failed", "제외 규칙을 끝까지 저장하지 못했습니다. 남은 파일을 확인해 주세요.", 3)
        stream.flush()
        os.fsync(stream.fileno())
        return file_state(stream)


def _check_internal_rules(stream):
    """임의 패턴을 표본 경로 몇 개로 인증하지 않고 전체 제외의 알려진 형식을 검사한다."""
    stream.seek(0)
    try:
        lines = stream.read().decode("utf8").splitlines()
    except UnicodeError as error:
        raise Problem("state_exclusion_required", "내부 제외 규칙을 UTF-8로 확인하지 못했습니다. 기존 파일을 보존합니다.", 3) from error
    if [line for line in lines if line and not line.startswith("#")] != ["*"]:
        raise Problem("state_exclusion_required", "내부 제외 파일에는 주석과 전체 제외 규칙(*)만 사용할 수 있습니다. 기존 파일을 보존합니다.", 3)


def _check_tracked(root, git, env):
    try:
        # Windows의 같은 폴더가 index에 다른 대소문자로 등록된 경우도 포함한다.
        tracked = subprocess.run([git, "-C", str(root), "ls-files", "--cached", "-z", "--", f":(icase){LOCAL_DIRECTORY}"],
                                 env=env, capture_output=True, check=True)
        if tracked.stdout:
            raise Problem("state_files_tracked", "로컬 상태 영역에 Git이 추적 중인 파일이 있습니다. 기존 등록을 확인해 주세요.", 3)
    except (OSError, subprocess.CalledProcessError) as error:
        raise Problem("state_git_lookup_failed", "Git의 추적 상태를 확인하지 못했습니다. 기존 자료를 보존합니다.", 3) from error


def _ignore_rules(root, git, env, paths):
    try:
        result = subprocess.run([git, "-C", str(root), "check-ignore", "--no-index", "--verbose",
                                 "--non-matching", "-z", "--stdin"],
                                input=("\0".join(paths) + "\0").encode("utf8"), env=env, capture_output=True)
        fields = result.stdout.decode("utf8").split("\0")
        record_width = 4  # Git -v -z: source, line, pattern, pathname
        if result.returncode not in (0, 1) or len(fields) != len(paths) * record_width + 1 or fields[-1] != "":
            raise Problem("state_git_lookup_failed", "Git 제외 조회 결과를 확인하지 못했습니다.", 3)
        rules = []
        for index, path in enumerate(paths):
            offset = index * record_width
            source, line, pattern, actual = fields[offset:offset + record_width]
            if (actual != path or (line and (not line.isascii() or not line.isdecimal() or int(line) < 1))
                    or not (bool(source) == bool(line) == bool(pattern))):
                raise Problem("state_git_lookup_failed", "Git 제외 조회의 경로 또는 규칙 위치가 올바르지 않습니다.", 3)
            rules.append((source, pattern))
        return rules
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise Problem("state_git_lookup_failed", "Git의 추적/제외 상태를 확인하지 못했습니다. 기존 자료를 보존합니다.", 3) from error
