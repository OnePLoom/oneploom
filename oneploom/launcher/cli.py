"""운영 DB나 Codex를 읽지 않는 사용자별 명령 진입점."""

import json
import os
from pathlib import Path
import sys

from ..commands.arguments import parse_args
from ..errors import Problem
from ..platforms.windows.paths import catalog_path
from ..platforms.windows.process import run_console
from ..projects.discovery import read_catalog, resolve_project
from ..projects.entry import verify_project_entry
from ..projects.selection import choose_project


def project_arguments(argv, root):
    """이미 해석한 대상 선택만 절대 경로로 바꾼다. 나머지 입력은 보존한다."""
    tokens = list(argv) if argv else ["start"]
    boundary = tokens.index("--") if "--" in tokens else len(tokens)
    own, forwarded = tokens[:boundary], tokens[boundary:]
    selected = []
    index = 0
    while index < len(own):
        token = own[index]
        if token == "--project":
            index += 2
            continue
        if token == "--select" or token.startswith("--project="):
            index += 1
            continue
        selected.append(token)
        index += 1
    return [*selected, "--project", str(root), *forwarded]


def run_project(root, entry, arguments, cwd):
    """같은 콘솔에서 한 번 실행하고 실제 종료 코드를 그대로 반환한다."""
    if verify_project_entry(root) != entry:
        raise Problem("project_entry_changed", "준비 뒤 프로젝트 실행 대상이 달라졌습니다. 현재 설치 상태로 다시 실행해 주세요.", 3)
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(entry.script), *arguments]
    try:
        return run_console(command, cwd)
    except OSError as error:
        raise Problem("launch_failed", "프로젝트 코드를 시작하지 못했습니다. Python과 설치 파일의 접근 권한을 확인해 주세요.") from error


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = None
    try:
        args = parse_args(argv)
        if args is None:
            return 0
        if os.name != "nt":
            raise Problem("unsupported_platform", "현재 제품 구현의 지원 대상은 Windows입니다.", 5)
        if args.command == "projects":
            paths = read_catalog(catalog_path())
            message = "등록된 프로젝트 목록을 조회했습니다. 각 프로젝트의 실행 준비 여부는 별도 확인이 필요합니다."
            if args.json:
                print(json.dumps({"operation": "projects.list", "stage": "catalog", "status": "ready",
                                  "message": message, "projects": paths}, ensure_ascii=False))
            else:
                print(message)
                for path in paths:
                    print(path)
            return 0
        cwd = Path.cwd()
        root = None if args.select else resolve_project(args.project, cwd)
        if root is None:
            if args.json or getattr(args, "input", None) == "-":
                raise Problem("project_selection_required", "프로젝트 선택이 필요합니다. --project PATH로 대상을 지정해 주세요. 입력 JSON은 아직 읽지 않았습니다.", 3)
            root = resolve_project(choose_project(read_catalog(catalog_path()), sys.stdin, sys.stdout), cwd)
        entry = verify_project_entry(root)
        return run_project(root, entry, project_arguments(argv, root), cwd)
    except Problem as error:
        code, reason, message = error.code, error.reason, str(error)
    except KeyboardInterrupt:
        code, reason, message = 4, "user_cancelled", "프로젝트 실행 준비를 취소했습니다."
    except Exception:
        code, reason, message = 1, "internal_error", "프로젝트 실행 준비 중 오류가 발생했습니다. 사용한 명령 종류와 오류 코드 internal_error로 OnepLoom에 문의해 주세요. 개인 경로와 입력 원문은 제외하세요."
    own = argv[:argv.index("--")] if "--" in argv else argv
    operation = args.command if args is not None else (argv[0] if argv and argv[0] in ("start", "resume", "connect") else None)
    if "--json" in own and operation is not None:
        print(json.dumps({"operation": operation, "stage": "prepare",
                          "status": {1: "error", 2: "error", 3: "needs_input", 4: "cancelled", 5: "unsupported"}[code],
                          "reason": reason, "message": message}, ensure_ascii=False))
    else:
        print(message, file=sys.stderr if code in (1, 2) else sys.stdout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
