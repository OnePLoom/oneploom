"""목록에 넣거나 목록에서 선택할 때만 준비한 작업 사본을 확인한다."""

import os
import sys
from pathlib import Path

from ..errors import Problem
from ..harness.installation import read_installation
from ..platforms.windows.paths import catalog_path, windows_path
from ..projects import catalog
from ..projects.discovery import resolve_project
from ..projects.loading import load_connection
from . import reconnect


def require_installation(root):
    plan = read_installation(root)
    if plan is None or not plan.completed:
        raise Problem("harness_required", "이 작업 사본의 준비가 끝나지 않았습니다. 해당 폴더에서 oneploom init으로 먼저 확인해 주세요.", 3)


def selected_root(value, cwd):
    # 선택한 폴더에서 Git 경계가 사라져도 상위 저장소를 대신 사용하지 않는다.
    root = resolve_project(value, cwd)
    if root != Path(value):
        raise Problem("project_mismatch", "목록의 경로와 실제 프로젝트 루트가 다릅니다. 경로를 확인한 뒤 --project로 직접 지정해 주세요.", 3)
    require_installation(root)
    return root


def run(args):
    result = {"operation": f"projects.{args.action}", "stage": "catalog", "status": "ready"}
    if args.action == "reconnect":
        root = resolve_project(args.project, Path.cwd())
        if root != (Path.cwd() / args.project).resolve():
            raise Problem("project_mismatch", "옮긴 Git 프로젝트의 루트 폴더를 --project로 지정해 주세요.", 3)
        return reconnect.run(root, args, sys.stdin, sys.stdout)
    if args.action == "list":
        result["projects"] = catalog.read_catalog(catalog_path())
        result["message"] = ("등록된 프로젝트입니다. 실행할 때 선택한 경로의 준비 상태를 확인합니다."
                             if result["projects"] else "등록된 프로젝트가 없습니다. 준비한 폴더에서 oneploom projects add --project . 으로 등록하세요.")
    elif args.action == "add":
        root = resolve_project(args.project, Path.cwd())
        load_connection(root)
        require_installation(root)
        changed = catalog.update(catalog_path(), root)
        result["message"] = "프로젝트를 목록에 등록했습니다." if changed else "이미 목록에 등록된 프로젝트입니다."
        result["project_root"] = str(root)
    else:
        # 삭제되었거나 Git 정보가 없는 경로도 목록에 표시된 그대로 제거할 수 있다.
        try:
            path = windows_path(args.project)
        except ValueError as error:
            raise Problem("invalid_input", str(error), 2) from error
        target = Path(os.path.normpath(Path.cwd() / path))
        changed = catalog.update(catalog_path(), target, remove=True)
        result["message"] = ("목록에서만 제거했습니다. 프로젝트와 WIKI는 그대로입니다."
                             if changed else "등록된 경로가 없어 목록을 변경하지 않았습니다.")
    return result
