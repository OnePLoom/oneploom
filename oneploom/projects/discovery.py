"""Git 작업 사본과 설치 위치를 읽기 전용으로 찾고 대조한다."""

from pathlib import Path
import subprocess

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path
from .config import read_json
from .git import _git_environment


def _git_root(directory):
    """Git이 확인한 가장 가까운 작업 사본. 저장소 밖일 때만 None."""
    try:
        git, env = _git_environment(directory)
        result = subprocess.run(
            [git, "-C", str(directory), "rev-parse", "--show-toplevel", "--is-inside-work-tree", "--is-inside-git-dir"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        if result.returncode == 0:
            lines = result.stdout.splitlines()
            if len(lines) != 3:
                raise Problem("project_lookup_failed", "Git의 작업 폴더 조회 결과를 확인할 수 없습니다.")
            root = Path(lines[0]).resolve(strict=True)
            if not directory.is_relative_to(root):
                raise Problem("project_mismatch", "Git이 보고한 작업 폴더와 요청한 위치가 다릅니다. 저장소의 작업 폴더 설정을 확인해 주세요.")
            if lines[1:] != ["true", "false"]:
                raise Problem("invalid_project", "Git 작업 폴더 내부에서 실행해 주세요.")
            return root
        # 손상된 .git, 권한 거부, bare 저장소를 '프로젝트 밖'으로 바꿔 목록을 띄우지 않는다.
        for parent in (directory, *directory.parents):
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                continue
            else:
                raise Problem("project_lookup_failed", "현재 Git 경계를 확인하지 못했습니다. 저장소 상태와 접근 권한을 확인해 주세요.")
        bare = subprocess.run([git, "-C", str(directory), "rev-parse", "--is-bare-repository"],
                              env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if bare.returncode == 0:
            raise Problem("invalid_project", "작업 사본이 없는 Git 저장소는 실행 대상이 아닙니다.")
        return None
    except (OSError, subprocess.CalledProcessError) as error:
        raise Problem("project_lookup_failed", "Git 또는 프로젝트 경로에 접근하지 못했습니다.") from error


def resolve_project(value, cwd):
    explicit = value is not None
    value = value if explicit else str(cwd)
    try:
        windows_path(value)
    except ValueError as error:
        raise Problem("invalid_input", str(error), 2) from error
    path = Path(value)
    if not path.is_absolute():
        path = cwd / path
    try:
        path = path.resolve(strict=True)
        if not path.is_dir():
            raise Problem("invalid_project", "프로젝트 경로는 디렉토리여야 합니다.")
        try:
            check_local_path(path)
        except ValueError as error:
            raise Problem("unsupported_project_location", "실제 대상은 지원하는 Windows 로컬 경로여야 합니다.", 5) from error
        root = _git_root(path)
        if root is None:
            if not explicit:
                return None
            raise Problem("project_not_found", "지정한 경로에 Git 작업 사본이 없습니다. 구체적인 프로젝트 경로를 지정해 주세요.", 3)
        if root == Path(root.anchor) or root.samefile(Path.home()):
            raise Problem("invalid_project", "홈 또는 드라이브 최상위 폴더는 프로젝트 대상으로 사용하지 않습니다.")
        return root
    except OSError as error:
        raise Problem("project_lookup_failed", "프로젝트 경로가 없거나 접근할 수 없습니다. 폴더와 접근 권한을 확인하고 --project PATH로 실제 Git 작업 폴더를 지정해 다시 실행해 주세요. 다른 대상으로 대신 진행하지 않습니다.") from error


def read_catalog(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return []
    except OSError as error:
        raise Problem("invalid_project_catalog", "프로젝트 목록에 접근할 수 없습니다.") from error
    values = read_json(path, "invalid_project_catalog")
    try:
        if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise ValueError("목록은 경로 문자열 배열이어야 합니다.")
        if len(set(values)) != len(values):
            raise ValueError("목록에 같은 경로가 중복되어 있습니다.")
        for value in values:
            windows_path(value, absolute=True)
        return values
    except ValueError as error:
        raise Problem("invalid_project_catalog", f"프로젝트 목록 형식 오류: {error}") from error
