"""확인한 프로젝트/WIKI와 사용자 옵션으로 현재 Codex를 한 번 실행한다."""

from dataclasses import dataclass
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import directory_identity
from ..platforms.windows.process import run_console
from ..projects.connection import Connection
from ..projects.loading import load_connection
from ..projects.layout import LOCAL_DIRECTORY
from .discovery import CodexInstallation, discover_codex
from .metadata import resolve_session
from .options import parse_options


@dataclass(frozen=True)
class Launch:
    command: tuple[str, ...]
    root: Path
    connection: Connection
    project_identity: str
    wiki_identity: str
    installation: CodexInstallation
    files: tuple
    session: str | None
    state_directories: tuple


def _installation_files(installation):
    try:
        paths = dict.fromkeys((str(installation.entry_path), *installation.command))
        observed = []
        for path in paths:
            actual = Path(path).resolve(strict=True)
            info = actual.stat()
            observed.append((str(actual), info.st_ino, info.st_size, info.st_mtime_ns))
        return tuple(observed)
    except (OSError, ValueError, RuntimeError) as error:
        raise Problem("codex_access_failed", "선택한 Codex 실행 파일을 다시 확인하지 못했습니다.", 3) from error


def prepare_launch(root, connection, *, operation, session=None, arguments=(), cwd=None, codex_path=None):
    """미리보기와 실제 시작에 같은 인자 검사를 쓴다. 새 대화는 세션 조회가 없다."""
    if operation not in ("start", "resume", "reconstruct") or (operation != "resume" and session is not None):
        raise Problem("invalid_runtime_request", "Codex 시작 또는 재개의 입력을 확인해 주세요.", 2)
    state_directories = []
    for name in ("state", "followup"):
        path = root / LOCAL_DIRECTORY / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        state_directories.append((path, directory_identity(path)))
    options = parse_options(arguments, root=root, wiki_root=connection.wiki_root, resume=operation == "resume",
                            cwd=Path.cwd() if cwd is None else cwd,
                            state_directories=tuple(path for path, _ in state_directories))
    installation = discover_codex(explicit_path=codex_path, saved_path=connection.codex_path)
    project_identity, wiki_identity = directory_identity(root), directory_identity(connection.wiki_root)
    files = _installation_files(installation)
    try:
        selected = resolve_session(installation, root, session, options) if session is not None else None
    except Problem as error:
        if options.profile is not None and error.reason in {"codex_query_failed", "codex_query_unsupported"}:
            raise Problem("codex_profile_query_unavailable", "선택한 프로필을 유지한 사전 조회가 불가능합니다. 같은 프로필로 ID 없는 resume의 선택 화면을 사용하거나 현재 Codex의 조회 지원을 확인해 주세요.", 3) from error
        raise
    command = list(installation.command)
    if operation == "resume":
        command.append("resume")
        if selected is not None:
            command.append(selected)
    command.extend(options.arguments)
    if operation == "reconstruct":
        command.append("$oneploom-reconstruct WIKI 복원을 시작해 주세요. 자료를 열기 전에 사용할 범위를 먼저 물어보세요. "
                       "스킬을 찾지 못하면 복원을 시작하지 말고 프로젝트 하네스 설치 상태를 확인하도록 안내하세요.")
    return Launch(tuple(command), root, connection, project_identity, wiki_identity,
                  installation, files, selected, tuple(state_directories))


def run_launch(launch):
    """입출력/환경은 상속하고 종료 코드는 보존한다. 대화 시간 제한이나 자동 재시도는 없다."""
    current = load_connection(launch.root)
    if (current != launch.connection or directory_identity(launch.root) != launch.project_identity
            or directory_identity(current.wiki_root) != launch.wiki_identity):
        raise Problem("connection_changed", "실행 준비 뒤 프로젝트 또는 WIKI 연결이 달라졌습니다. 현재 상태로 다시 시작해 주세요.", 3)
    if any(directory_identity(path) != expected for path, expected in launch.state_directories):
        raise Problem("connection_changed", "실행 준비 뒤 내부 상태 폴더가 달라졌습니다. 현재 상태로 다시 시작해 주세요.", 3)
    installation = discover_codex(explicit_path=launch.installation.entry_path)
    if installation != launch.installation or _installation_files(installation) != launch.files:
        raise Problem("codex_changed", "실행 준비 중 Codex 설치가 바뀌었습니다. 현재 설치로 다시 확인해 주세요.", 3)
    try:
        return run_console(launch.command, launch.root)
    except OSError as error:
        raise Problem("codex_start_failed", "선택한 Codex를 실행하지 못했습니다. 설치와 실행 권한을 확인해 주세요.") from error
