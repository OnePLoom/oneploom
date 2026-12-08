"""개발 작업본 진입: python -m oneploom.cli. 설치/기기 명령 등록은 별도다."""

import argparse
import json
import os
from pathlib import Path, PureWindowsPath
import sys

from .errors import Problem
from .commands import connect as connect_command
from .codex.runtime import prepare_launch, run_launch
from .projects.connect import resume_connection
from .projects.discovery import read_catalog, resolve_project
from .projects.loading import load_connection
from .platforms.windows.paths import catalog_path


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse의 오류 인자 원문을 출력하지 않아 전달받은 비밀값을 노출하지 않는다.
        raise Problem("invalid_input", "명령이나 옵션을 확인해 주세요. --help에서 사용법을 볼 수 있습니다.", 2)


def parse_args(argv):
    parser = Parser(prog="oneploom", description="프로젝트의 WIKI를 연결하고 현재 Codex로 시작합니다.", allow_abbrev=False)
    parser.add_argument("--version", action="version", version="OnepLoom 개발 작업본 (릴리스 전)")
    commands = parser.add_subparsers(dest="command")
    for name in ("start", "resume"):
        command = commands.add_parser(
            name, help="프로젝트 대상 확인" if name == "start" else "재개 대상의 프로젝트 확인",
            allow_abbrev=False,
            epilog="Codex 옵션은 -- 뒤에 긴 이름으로 전달합니다. 값은 --model=NAME처럼 붙입니다. "
                   "예: oneploom start -- --sandbox=workspace-write. 옵션 오류는 Codex가 안내합니다.")
        if name == "resume":
            command.add_argument("session", nargs="?", help="재개할 대화 식별자")
        target = command.add_mutually_exclusive_group()
        target.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
        target.add_argument("--select", action="store_true", help="등록 목록에서 선택")
        command.add_argument("--preview", action="store_true", help="실행 없이 확인")
        command.add_argument("--json", action="store_true", help="미리보기 결과를 JSON으로 반환")
        command.add_argument("--codex", action="append", metavar="PATH", help="공식 codex.exe 또는 npm codex.cmd의 절대 경로. cmd 본문의 추가 명령은 실행하지 않음")
    connection = commands.add_parser("connect", help="작업 사본의 WIKI 연결 준비와 적용", allow_abbrev=False)
    connection.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
    connection.add_argument("--input", metavar="FILE", help="UTF-8 JSON 파일 또는 표준 입력(-)")
    mode = connection.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="기록을 만들지 않고 위치 확인")
    mode.add_argument("--prepare", action="store_true", help="확인할 연결 계획만 저장")
    mode.add_argument("--apply", action="store_true", help="준비한 계획과 사용자 확인 적용")
    mode.add_argument("--cancel", action="store_true", help="저장된 미확인 연결 계획을 확인하고 취소")
    connection.add_argument("--json", action="store_true", help="질문 없이 JSON 결과 반환")
    connection.set_defaults(select=False)
    projects = commands.add_parser("projects", help="등록된 프로젝트 조회", allow_abbrev=False)
    actions = projects.add_subparsers(dest="action")
    listing = actions.add_parser("list", help="등록 목록 조회", allow_abbrev=False)
    listing.add_argument("--json", action="store_true", help="JSON으로 반환")
    tokens = list(argv) if argv else ["start"]
    forwarded = []
    if "--" in tokens:
        index = tokens.index("--")
        forwarded = tokens[index + 1:]
        tokens = tokens[:index]
        if not tokens or tokens[0] not in ("start", "resume"):
            parser.error("separator")
    args = parser.parse_args(tokens)
    args.forwarded = forwarded
    if args.command == "projects" and args.action is None:
        projects.print_help()
        return None
    if args.command in ("start", "resume", "connect"):
        if args.project is not None:
            if len(args.project) != 1 or not args.project[0].strip():
                parser.error("project")
            args.project = args.project[0]
        if args.command != "connect" and args.json and not args.preview:
            parser.error("json requires preview")
        if args.command in ("start", "resume") and args.codex is not None:
            if len(args.codex) != 1 or not args.codex[0].strip():
                parser.error("codex")
            args.codex = args.codex[0]
        if args.command == "connect" and args.apply and args.input is None:
            parser.error("apply requires input")
        if args.command == "resume" and args.session is not None and not args.session.strip():
            parser.error("session")
    return args


def _choose_project(paths, stream, output):
    """표시한 경로 배열을 유지한다. 다른 호출이 목록을 바꿔도 번호를 재해석하지 않는다."""
    if not paths:
        raise Problem("project_selection_required", "등록된 프로젝트가 없습니다. start --project PATH로 대상을 지정해 주세요.", 3)
    if not stream.isatty():
        raise Problem("project_selection_required", "프로젝트 선택이 필요합니다. start --project PATH로 대상을 지정해 주세요.", 3)
    for number, path in enumerate(paths, 1):
        print(f"{number}. {PureWindowsPath(path).name} — {path}", file=output)
    while True:
        print("프로젝트 번호 (필수 입력, 기본값 없음; n/q: 취소): ", end="", file=output, flush=True)
        try:
            raw = stream.readline()
        except KeyboardInterrupt as error:
            raise Problem("user_cancelled", "프로젝트 선택을 취소했습니다.", 4) from error
        if raw == "":
            raise Problem("project_selection_required", "입력이 종료되어 프로젝트를 선택하지 못했습니다. 같은 명령을 다시 실행하거나 --project PATH로 대상을 지정해 주세요.", 3)
        choice = raw.strip()
        if choice.lower() in ("n", "no", "q"):
            raise Problem("user_cancelled", "프로젝트 선택을 취소했습니다.", 4)
        if choice.isascii() and choice.isdigit() and len(choice) <= len(str(len(paths))):
            number = int(choice)
            if 1 <= number <= len(paths):
                return paths[number - 1]
        print("목록의 번호가 필요합니다. n 또는 q로 취소할 수 있습니다.", file=output)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = None
    root = None
    connection = None
    try:
        args = parse_args(argv)
        if args is None:
            return 0
        if os.name != "nt":
            raise Problem("unsupported_platform", "현재 제품 구현의 지원 대상은 Windows입니다.", 5)
        if args.command == "projects":
            values = read_catalog(catalog_path())
            result = {"operation": "projects.list", "stage": "catalog", "status": "ready",
                      "message": "등록된 프로젝트 목록을 조회했습니다. 각 프로젝트의 실행 준비 여부는 별도 확인이 필요합니다.", "projects": values}
        else:
            cwd = Path.cwd()
            data = connect_command.read_request(args, sys.stdin) if args.command == "connect" else {}
            input_root = resolve_project(data["project_root"], cwd) if "project_root" in data else None
            if args.project is not None:
                root = resolve_project(args.project, cwd)
                if input_root is not None and input_root != root:
                    raise Problem("project_mismatch", "명령의 프로젝트와 JSON 입력의 프로젝트가 다릅니다.", 3)
            elif input_root is not None:
                root = input_root
            elif not args.select:
                root = resolve_project(None, cwd)
            if root is None:
                if args.json:
                    raise Problem("project_selection_required", "프로젝트 선택이 필요합니다. start --project PATH로 대상을 지정해 주세요.", 3)
                root = resolve_project(_choose_project(read_catalog(catalog_path()), sys.stdin, sys.stdout), cwd)
            if args.command == "connect":
                result, code = connect_command.run(root, args, data, sys.stdin, sys.stdout)
            else:
                connection = load_connection(root) if args.preview else resume_connection(root)
                launch = prepare_launch(root, connection, operation=args.command,
                                        session=getattr(args, "session", None), arguments=args.forwarded,
                                        cwd=cwd, codex_path=args.codex)
                if not args.preview:
                    if not sys.stdin.isatty() or not sys.stdout.isatty():
                        raise Problem("terminal_required", "Codex 대화를 열려면 대화형 터미널에서 실행해 주세요. 확인만 하려면 --preview를 사용하세요.", 3)
                    print(f"프로젝트: {root}\nWIKI: {connection.wiki_root}\nCodex: {launch.installation.entry_path}", flush=True)
                    print("현재 Codex 설정과 이번 옵션을 인계합니다. 실제 접근 권한은 Codex에서 적용됩니다.", flush=True)
                    return run_launch(launch)
                # 인자에는 사용자가 준 비밀값이 있을 수 있어 결과에 원문을 복제하지 않는다.
                result = {"operation": args.command, "stage": "prepare", "status": "ready",
                          "message": "Codex에 인계할 대상과 옵션을 준비했습니다. Codex 옵션의 유효성과 실제 WIKI 접근은 아직 확인하지 않았습니다.",
                          "project_root": str(root), "wiki_root": str(connection.wiki_root),
                          "codex_path": str(launch.installation.entry_path), "session": launch.session,
                          "permissions": "codex"}
        if args.command != "connect":
            code = 0
    except Problem as error:
        code = error.code
        if args is not None:
            operation = "projects.list" if args.command == "projects" else args.command
        elif argv[:2] == ["projects", "list"]:
            operation = "projects.list"
        else:
            operation = argv[0] if argv and argv[0] in ("start", "resume", "connect") else None
        stage = "apply" if operation == "connect" and args is not None and args.apply else "plan" if operation == "connect" else "prepare"
        result = {"operation": operation, "stage": "catalog" if operation == "projects.list" else stage,
                  "status": {1: "error", 2: "error", 3: "needs_input", 4: "cancelled", 5: "unsupported"}[code],
                  "reason": error.reason, "message": str(error)}
        if root is not None:
            result["project_root"] = str(root)
        if connection is not None:
            result["wiki_root"] = str(connection.wiki_root)
    except KeyboardInterrupt:
        code = 4
        result = {"operation": args.command if args is not None else None, "stage": "prepare",
                  "status": "cancelled", "reason": "user_cancelled",
                  "message": "요청을 중단했습니다. 이미 저장된 변경은 되돌리지 않습니다. 같은 명령으로 상태를 다시 확인해 주세요."}
    except Exception:
        # 예기치 않은 예외의 원문에는 개인 경로나 입력 값이 포함될 수 있다.
        code = 1
        result = {"operation": args.command if args is not None else None, "stage": "unknown",
                  "status": "error", "reason": "internal_error",
                  "message": "예기치 않은 내부 오류로 중단했습니다. 저장 완료 여부는 확인하지 못했습니다. 로컬 기록과 문서를 삭제하거나 반복 실행하지 말고, 사용한 명령 종류와 오류 코드 internal_error를 OnepLoom 이슈에 알려 주세요. 개인 경로, 입력 원문과 비밀값은 제외하세요."}
    # '--' 뒤의 --json은 OnepLoom 옵션이 아니다. 파싱 실패도 해석 가능한 요청만 JSON 처리한다.
    own = list(argv)[:list(argv).index("--")] if "--" in argv else list(argv)
    json_output = args.json if args is not None else ("--json" in own and result["operation"] is not None)
    if json_output:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["message"], file=sys.stdout if code in (0, 3, 4, 5) else sys.stderr)
        if "projects" in result:
            for value in result["projects"]:
                print(value)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
