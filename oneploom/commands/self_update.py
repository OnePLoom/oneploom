"""설치된 명령이 명시적으로 요청한 계정 갱신과 현재 작업 사본의 독립된 선택."""

from contextlib import ExitStack
from pathlib import Path

from .._version import __version__
from ..errors import Problem
from ..harness.installation import read_installation
from ..installation.maintenance import cleanup_registration
from ..installation.planning import pending_plan
from ..installation.registration import registration_root
from ..projects.discovery import resolve_project
from ..projects.loading import find_state_database
from ..releases.archive import open_manager
from ..releases.catalog import select_release
from ..releases.versions import version_key
from ..updates.origin import origin, upgrade_available
from ..updates.records import read_pending
from .progress import Progress
from .prompts import cleanup_notice


def _status(asset, *, check):
    selected, installed = version_key(asset.version), version_key(__version__)
    if selected > installed:
        status, message = "available", "갱신하려면 oneploom update를 실행하세요." if check else "계정 프로그램을 먼저 확인합니다."
    elif selected == installed:
        status, message = "current", "현재 명령은 최신 호환 버전입니다."
    else:
        status, message = "ahead", "설치된 버전이 더 높아 이전 버전으로 변경하지 않습니다."
    if asset.newer_major:
        message += " 새 주 버전은 별도 설치 조건을 공식 릴리스에서 확인하세요."
    return {"operation": "update", "stage": "check", "status": status, "installed": __version__,
            "selected": asset.version, "newer_major": asset.newer_major, "checked_at": asset.checked_at,
            "message": f"현재 명령 {__version__} · 최신 호환 버전 {asset.version} (조회 시각 {asset.checked_at})\n{message}"}


def _pending_account_version():
    plan = pending_plan(registration_root())
    if not plan:
        return None
    record = plan.journal.record()
    if record["operation"] != "update":
        raise Problem("registration_pending", f"먼저 {record['context']['version']} 버전의 공식 ZIP에서 "
                      f"command {record['operation']} 작업을 마쳐 주세요.", 3)
    return record["context"]["version"]


def _project():
    """Git이 없어도 일반 폴더에서 계정 명령을 관리할 수 있다. 다른 사본은 찾지 않는다."""
    cwd = Path.cwd()
    if not any((folder / ".git").exists() for folder in (cwd, *cwd.parents)):
        return None, None
    root = resolve_project(None, cwd)
    database = find_state_database(root) if root else None
    if database is None:
        return None, None
    interrupted = read_pending(database)
    if interrupted is None and read_installation(root) is None:
        return None, None
    return root, interrupted


def _resume_project(root, pending, *, restore):
    if not pending:
        raise Problem("update_not_pending", "현재 위치에 중단된 하네스 갱신이 없습니다. 프로젝트에서 oneploom update로 확인하세요.", 3)
    version = pending.details["release"]["version"]
    with open_manager(select_release(pending=version)) as run:
        return run("update", "--project", str(root), "--restore" if restore else "--retry")


def run(args, stream, output):
    if args.check:
        return _status(select_release(), check=True), 0
    if not stream.isatty() or not output.isatty():
        raise Problem("terminal_required", "갱신은 대화형 터미널에서 실행하세요. 버전 조회에는 oneploom update --check를 사용하세요.", 3)
    interrupted = _pending_account_version()
    if args.retry or args.restore:
        if interrupted:
            raise Problem("registration_pending", "먼저 oneploom update로 중단된 명령 갱신을 마쳐 주세요.", 3)
        code = _resume_project(*_project(), restore=args.restore)
        return None, code

    asset = select_release(pending=interrupted)
    result = _status(asset, check=False)
    if interrupted:
        print(f"중단된 명령 갱신을 {asset.version} 버전으로 이어갑니다.", file=output, flush=True)
    else:
        print(result["message"], file=output, flush=True)
    if result["status"] == "ahead":
        return None, 0

    # 현재 사본을 열 수 없는 경우에도 계정의 갱신은 독립적으로 마친다.
    with ExitStack() as stack:
        manager = None
        if interrupted or result["status"] == "available":
            print("공식 배포 자료를 받아 확인합니다.", file=output, flush=True)
            manager = stack.enter_context(open_manager(asset))
            code = manager("command", "update")
            if code:
                return None, code
        else:
            # 교체 당시 실행 중이었던 이전 프로그램은 종료 뒤에야 정리할 수 있다.
            installation = registration_root()
            with Progress(output, enabled=True) as progress:
                cleanup = cleanup_registration(installation, pending_only=True, progress=progress.update)
            notice = cleanup_notice(cleanup, root=installation)
            if notice:
                print(notice, file=output)
        root, pending = _project()
        if pending:
            raise Problem("update_pending", "현재 하네스 갱신이 중단됐습니다. oneploom update --retry로 이어가거나 "
                          "oneploom update --restore로 직전 상태를 복원하세요.", 3)
        if root and upgrade_available(origin(root).versions, asset.version):
            if manager is None:
                manager = stack.enter_context(open_manager(asset))
            return None, manager("update", "--project", str(root))
    return None, 0
