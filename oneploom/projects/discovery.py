"""Git 작업 사본과 설치 위치를 읽기 전용으로 찾고 대조한다."""

from pathlib import Path
import subprocess

from ..errors import Problem
from ..platforms.windows.paths import check_local_path, windows_path
from .config import Module, read_json
from .git import _git_environment
from .layout import LOCAL_DIRECTORY, SHARED_DIRECTORY, check_state_layout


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


def _inside(path, root):
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or resolved == root:
            raise Problem("project_mismatch", "설정 또는 설치 파일의 실제 위치가 허용된 프로젝트 영역 밖입니다.")
        return resolved
    except OSError as error:
        raise Problem("invalid_config", "설정 또는 설치 파일이 없거나 접근할 수 없습니다.") from error


def find_module(root, *, entry_path=None):
    """발견용 필드를 검사한다. 실행 허가나 설치 기준의 무결성을 인증하지 않는다."""
    check_state_layout(root)
    local_path = root / LOCAL_DIRECTORY / "local.json"
    local = None
    try:
        local_path.lstat()
    except FileNotFoundError:
        try:
            local_path.parent.lstat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise Problem("invalid_config", "로컬 상태 폴더에 접근할 수 없습니다.") from error
        else:
            if not _inside(local_path.parent, root).is_dir():
                raise Problem("invalid_config", "로컬 상태 위치가 디렉토리가 아닙니다.")
    except OSError as error:
        raise Problem("invalid_config", "로컬 연결 파일에 접근할 수 없습니다.") from error
    else:
        local = read_json(_inside(local_path, root))
        if not isinstance(local, dict) or set(local) - {"project_id", "project_root", "module_path"}:
            raise Problem("invalid_config", "로컬 연결 설정의 객체 형식 또는 필드를 확인해 주세요.")
        try:
            windows_path(local.get("project_root"), absolute=True)
            if not Path(local["project_root"]).samefile(root):
                raise Problem("project_mismatch", "로컬 연결의 프로젝트 경로가 현재 작업 사본과 다릅니다.")
        except (ValueError, OSError) as error:
            raise Problem("project_mismatch", "로컬 연결의 프로젝트 경로를 현재 작업 사본과 대조할 수 없습니다.") from error
    module_path = local.get("module_path", SHARED_DIRECTORY) if local is not None else SHARED_DIRECTORY
    if entry_path is not None:
        if not Path(entry_path).resolve(strict=True).is_relative_to(root):
            raise Problem("project_mismatch", "실행한 코드는 지정한 프로젝트 안의 설치본이어야 합니다.", 3)
        entry = _inside(Path(entry_path), root)
        if local is not None and entry != _inside(root / module_path, root):
            raise Problem("project_mismatch", "실행한 코드와 등록된 설치 위치가 다릅니다. 기존 연결을 자동 변경하지 않습니다.", 3)
        module_path = entry.relative_to(root).as_posix()
    try:
        relative = windows_path(module_path, relative=True)
        if relative.parts[0].casefold() == LOCAL_DIRECTORY:
            raise ValueError("개인 상태 폴더는 공유 설치 영역이 아닙니다.")
    except ValueError as error:
        raise Problem("invalid_config", f"module_path 오류: {error}") from error
    candidate = root / module_path
    try:
        candidate.lstat()
    except FileNotFoundError as error:
        if local is not None and "module_path" in local:
            raise Problem("invalid_config", "등록된 설치 위치가 없습니다. 기본 위치로 대체하지 않습니다.") from error
        raise Problem("module_not_found", "이 프로젝트에 OnepLoom 설치본이 없습니다. 설치 또는 팀의 연결 준비 안내를 확인해 주세요.", 3) from error
    except OSError as error:
        raise Problem("invalid_config", "설치 위치에 접근하지 못했습니다.") from error
    module = _inside(candidate, root)
    if module.relative_to(root).parts[0].casefold() == LOCAL_DIRECTORY:
        raise Problem("invalid_config", "개인 상태 폴더는 공유 설치 영역으로 사용할 수 없습니다.")
    if not module.is_dir() or _git_root(module) != root:
        raise Problem("project_mismatch", "설치 영역이 해당 프로젝트의 디렉토리가 아닙니다.")
    config = read_json(_inside(module / "project.json", module))
    if not isinstance(config, dict) or set(config) != {"project_id", "wiki"}:
        raise Problem("invalid_config", "공유 설정에는 project_id와 wiki가 필요합니다. 알 수 없는 필드를 버리지 않습니다.")
    identifier = config["project_id"]
    if not isinstance(identifier, str) or not identifier.strip() or any(ord(c) < 32 for c in identifier):
        raise Problem("invalid_config", "project_id는 비어 있지 않은 문자열이어야 합니다.")
    if local is not None and local.get("project_id") != identifier:
        raise Problem("project_mismatch", "공유 설정과 로컬 연결의 프로젝트 식별자가 다릅니다.")
    wiki = config["wiki"]
    try:
        if not isinstance(wiki, dict) or set(wiki) != {"path", "map"}:
            raise ValueError("wiki에는 path와 map이 필요합니다.")
        if wiki["path"] is not None:
            windows_path(wiki["path"], relative=True)
        windows_path(wiki["map"], relative=True)
    except ValueError as error:
        raise Problem("invalid_config", f"공유 WIKI 설정 형식 오류: {error}") from error
    entry = _inside(module / "cli.py", module)
    if not entry.is_file():
        raise Problem("invalid_config", "프로젝트 진입 파일 cli.py가 일반 파일이 아닙니다.")
    return Module(module, identifier, wiki, local)
