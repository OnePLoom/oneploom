"""개발 작업본 진입: python -m oneploom.cli. 설치/기기 명령 등록은 별도다."""

from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys

from .errors import Problem
from .commands.arguments import parse_args
from .commands.prompts import show
from .projects.selection import choose_project
from .commands import connect as connect_command
from .commands import documents
from .commands import backup, initialize, projects
from .harness import followup
from .harness.activity import using_harness
from .codex.runtime import prepare_launch, run_launch
from .codex.options import parse_options
from .projects.connect import resume_connection
from .projects.catalog import read_catalog
from .projects.discovery import resolve_project
from .projects.loading import load_connection
from .platforms.windows.files import protected_root
from .platforms.windows.paths import catalog_path


def main(argv=None):
    with ExitStack() as runtime:
        return _run(argv, runtime)


def _run(argv, runtime):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    argv = sys.argv[1:] if argv is None else argv
    args = None
    root = None
    connection = None
    catalog_action = len(argv) > 1 and argv[0] == "projects" and argv[1] in ("list", "add", "remove", "reconnect")
    operation = f"projects.{argv[1]}" if catalog_action else None
    try:
        args = parse_args(argv)
        if args is None:
            return 0
        if not catalog_action:
            operation = args.command
        if os.name != "nt":
            raise Problem("unsupported_platform", "현재 제품 구현의 지원 대상은 Windows입니다.", 5)
        if args.command == "update":
            from .commands import self_update

            result, code = self_update.run(args, sys.stdin, sys.stdout)
            if result is None:
                return code
        elif args.command == "detach":
            from .commands import detach

            root = resolve_project(args.project, Path.cwd())
            if root is None or (args.project and root != Path(args.project).resolve()):
                raise Problem("project_not_found", "해제할 Git 프로젝트 안에서 실행하거나 detach --project PATH로 "
                              "해당 프로젝트의 루트 폴더를 지정하세요.", 3)
            result, code = detach.run(root, args, sys.stdin, sys.stdout)
        elif args.command == "projects":
            result = projects.run(args)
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
            selected = root is None
            if selected:
                if args.json or not sys.stdin.isatty() or not sys.stdout.isatty():
                    raise Problem("project_selection_required", "프로젝트 선택이 필요합니다. start --project PATH로 대상을 지정해 주세요.", 3)
                path = choose_project(read_catalog(catalog_path()), sys.stdin, sys.stdout)
                root = projects.selected_root(path, cwd)
            if args.command == "followup":
                # 프로젝트 처리기는 직접 출력한다. 보호 해제까지 성공한 뒤 응답 하나만 보낸다.
                with io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="") as output:
                    with redirect_stdout(output), using_harness(root):
                        code = followup.run(root, args.mode)
                    output.flush()
                    sys.stdout.write(output.buffer.getvalue().decode("utf-8"))
                    return code
            if args.command in ("start", "resume", "reconstruct", "init", "git", "connect"):
                runtime.enter_context(using_harness(root))
            if args.command == "connect":
                result, code = connect_command.run(root, args, data, sys.stdin, sys.stdout)
            elif args.command == "backup":
                result = backup.run(root, args, sys.stdin, sys.stdout)
            elif args.command == "git":
                from .commands import git

                with protected_root(root):
                    result, code = git.run(root, args, sys.stdin, sys.stdout)
            elif args.command == "docs":
                result, code = documents.run(root, args)
            elif args.command == "init":
                result, code = initialize.run(root, args, sys.stdin, sys.stdout)
            else:
                if args.preview or args.command == "reconstruct":
                    connection = load_connection(root)
                elif selected:
                    connection = resume_connection(root)
                else:
                    connection = initialize.ensure_connection(root, sys.stdin, sys.stdout)
                    parse_options(args.forwarded, root=root, wiki_root=connection.wiki_root, cwd=cwd)
                    setup_code = initialize.ensure_harness(root, sys.stdin, sys.stdout, codex_path=args.codex, arguments=args.forwarded)
                    if setup_code:
                        return setup_code
                launch = prepare_launch(root, connection, operation=args.command,
                                        session=getattr(args, "session", None), arguments=args.forwarded,
                                        cwd=cwd, codex_path=args.codex)
                if not args.preview:
                    if not sys.stdin.isatty() or not sys.stdout.isatty():
                        raise Problem("terminal_required", "Codex 대화를 열려면 대화형 터미널에서 실행해 주세요. 확인만 하려면 --preview를 사용하세요.", 3)
                    wiki = connection.wiki_root
                    if wiki.is_relative_to(root):
                        wiki = wiki.relative_to(root)
                    title = {"start": "Codex 시작", "resume": "Codex 대화 재개", "reconstruct": "WIKI 복원"}[args.command]
                    show(sys.stdout, f"\n[{title}]\n", f"  프로젝트: {root}", f"  WIKI: {wiki}")
                    if args.command == "resume" and not args.session:
                        show(sys.stdout, "  Codex 목록에서 이어갈 대화를 선택하세요.")
                    if args.forwarded:
                        show(sys.stdout, "  전달한 옵션은 이번 실행에만 사용합니다.")
                    show(sys.stdout, "  접근 권한과 승인은 Codex 설정을 따릅니다.\n")
                    sys.stdout.flush()
                    code = run_launch(launch)
                    if code:
                        show(sys.stdout, f"\nCodex 종료 코드 {code}. 위의 Codex 안내를 확인하세요.")
                        if "--add-dir" in launch.command:
                            show(sys.stdout, "추가 쓰기 폴더가 거절됐다면 대화 시작 전에 멈춘 상태입니다. WIKI 연결은 유지됩니다.",
                                 "내부 WIKI도 작업 기록용 폴더가 필요합니다. 외부 WIKI는 문서 폴더에도 쓸 수 있어야 합니다.",
                                 "Windows 샌드박스와 허용된 작업 폴더를 확인한 뒤 같은 명령으로 다시 시작하세요.")
                    print()
                    return code
                # 인자에는 사용자가 준 비밀값이 있을 수 있어 결과에 원문을 복제하지 않는다.
                result = {"operation": args.command, "stage": "prepare", "status": "ready",
                          "message": "Codex에 인계할 대상과 옵션을 준비했습니다. Codex 옵션의 유효성과 실제 WIKI 접근은 아직 확인하지 않았습니다.",
                          "project_root": str(root), "wiki_root": str(connection.wiki_root),
                          "codex_path": str(launch.installation.entry_path), "session": launch.session,
                          "permissions": "codex"}
        if args.command not in ("connect", "docs", "init", "git", "update", "detach"):
            code = 0
    except Problem as error:
        code = error.code
        if operation is None:
            operation = argv[0] if argv and argv[0] in ("start", "resume", "connect", "docs", "init", "followup", "reconstruct", "git", "backup", "update", "detach") else None
        stage = "apply" if operation == "connect" and args is not None and args.apply else "plan" if operation == "connect" else "prepare"
        result = {"operation": operation, "stage": "catalog" if catalog_action else stage,
                  "status": {1: "error", 2: "error", 3: "needs_input", 4: "cancelled", 5: "unsupported"}[code],
                  "reason": error.reason, "message": str(error)}
        if root is not None and operation not in ("git", "backup", "reconstruct"):
            result["project_root"] = str(root)
        if connection is not None and operation != "reconstruct":
            result["wiki_root"] = str(connection.wiki_root)
    except KeyboardInterrupt:
        code = 4
        result = {"operation": operation, "stage": "catalog" if catalog_action else "prepare",
                  "status": "cancelled", "reason": "user_cancelled",
                  "message": "요청을 중단했습니다. 이미 저장된 변경은 되돌리지 않습니다. 같은 명령으로 상태를 다시 확인해 주세요."}
    except Exception:
        # 예기치 않은 예외의 원문에는 개인 경로나 입력 값이 포함될 수 있다.
        code = 1
        result = {"operation": operation, "stage": "catalog" if catalog_action else "unknown",
                  "status": "error", "reason": "internal_error",
                  "message": "예기치 않은 내부 오류로 중단했습니다. 저장 완료 여부는 확인하지 못했습니다. 로컬 기록과 문서를 삭제하거나 반복 실행하지 말고, 사용한 명령 종류와 오류 코드 internal_error를 OnepLoom 이슈에 알려 주세요. 개인 경로, 입력 원문과 비밀값은 제외하세요."}
    # '--' 뒤의 --json은 OnepLoom 옵션이 아니다. 파싱 실패도 해석 가능한 요청만 JSON 처리한다.
    own = list(argv)[:list(argv).index("--")] if "--" in argv else list(argv)
    json_output = args.json if args is not None else ("--json" in own and result["operation"] is not None)
    if args is not None and args.command == "followup" and args.mode in ("pre-compact", "post-compact", "session-start"):
        # Codex는 continue=false를 관측 실패가 아니라 대화 중단 요청으로 처리한다.
        if result["status"] == "cancelled":
            response = {"continue": False, "systemMessage": result["message"], "stopReason": result["reason"]}
        else:
            notice = ("압축 전 파일 상태를 확인하지 못했습니다." if args.mode == "pre-compact"
                      else "이전 작업 기록을 확인하지 못했습니다.")
            response = {"continue": True, "systemMessage": f"{notice} {result['message']} ({result['reason']})"}
            if args.mode == "session-start":
                response["hookSpecificOutput"] = {
                    "hookEventName": "SessionStart",
                    "additionalContext": "보호를 확인하지 못한 기록은 열거나 수정하지 마세요. 현재 요청과 허용된 근거를 대조하고 "
                                         "승인이나 실행 결과가 불분명한 부분은 보류하세요.",
                }
        print(json.dumps(response, ensure_ascii=False))
        return 0
    if json_output:
        print(json.dumps(result, ensure_ascii=False))
    else:
        output = sys.stdout if code in (0, 3, 4, 5) else sys.stderr
        show(output, ("\n" if output.isatty() else "") + result["message"])
        if "projects" in result:
            for value in result["projects"]:
                print(value)
        if result["operation"] == "docs" and "roots" in result:
            documents.print_result(result)
        if output.isatty():
            print(file=output)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
