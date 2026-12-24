"""외부 관리 도구의 사용자 명령 설치/갱신/복구/제거 입력과 결과 안내."""

import json
from pathlib import Path
import sys

from .._version import __version__
from ..errors import Problem
from ..installation.execution import execute_registration
from ..installation.planning import confirm_request, inspect_request, prepare_request
from ..installation.release import load_release
from ..installation.maintenance import cleanup_registration
from ..plans.store import read_current_decision
from ..platforms.windows.environment import notify_environment
from .arguments import Parser, single_project_path
from .prompts import cleanup_notice, confirm
from .inputs import read_json
from .progress import Progress
from . import update


OPERATION_NAMES = {"install": "설치", "update": "갱신", "repair": "복구", "remove": "제거"}


def parse_args(argv):
    parser = Parser(prog="oneploom.py", description="배포 자료로 사용자 명령과 프로젝트 하네스를 관리합니다.", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"OnepLoom {__version__}")
    commands = parser.add_subparsers(dest="command")
    update.add_parser(commands)
    command = commands.add_parser("command", help="현재 사용자 계정의 시작 명령 관리", allow_abbrev=False)
    actions = command.add_subparsers(dest="operation")
    for name, help_text in (("install", "명령 설치 또는 정상 등록 재사용"),
                            ("update", "현재 계정의 명령을 이 배포본으로 갱신"),
                            ("repair", "손상된 명령을 새 환경으로 복구"),
                            ("remove", "시작 명령 제거. 프로젝트와 WIKI는 보존")):
        action = actions.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        mode = action.add_mutually_exclusive_group()
        mode.add_argument("--preview", action="store_true", help="저장하거나 적용하지 않고 명령 위치와 사용자 PATH 변경 확인")
        mode.add_argument("--prepare", action="store_true", help="확인할 계획과 참조 저장")
        mode.add_argument("--apply", action="store_true", help="계획 참조와 사용자 결정을 적용")
        action.add_argument("--input", metavar="FILE|-", help="적용할 UTF-8 JSON 또는 표준 입력")
        action.add_argument("--json", action="store_true", help="질문 없이 구조화 결과 반환")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return None
    if args.operation is None:
        command.print_help()
        return None
    if args.command == "update":
        args.project = single_project_path(args.project)
    if args.apply != (args.input is not None):
        parser.error("apply input")
    return args


def read_confirmation(args, stream):
    try:
        value = read_json(args.input, stream)
        if (not isinstance(value, dict) or set(value) != {"plan_ref", "decision", "evidence"}
                or not isinstance(value["plan_ref"], dict)):
            raise ValueError("confirmation fields")
        return value
    except (ValueError, OSError, UnicodeError, RecursionError) as error:
        raise Problem("invalid_management_input", "적용에는 준비 결과의 plan_ref, decision과 실제 사용자 응답 evidence를 JSON으로 전달해 주세요.", 2) from error


def _changes(context):
    """사람과 자동화에 같은 등록 대상과 PATH 영향을 전달한다."""
    path_changed = context["path_before"] != context["path_after"]
    return {"command": str(Path(context["root"]) / "bin" / "oneploom.exe"),
            "installed": context["previous_version"], "selected": context["version"],
            "path_entry": str(Path(context["root"]) / "bin"),
            "path_action": ("remove" if context["operation"] == "remove" else "add") if path_changed else "keep",
            "environments_to_remove": [str(Path(context["root"]) / item["relative"]) for item in context["cleanup"]]}


def _show_plan(output, operation, root, changes, *, preview=False):
    title = "OnepLoom " + OPERATION_NAMES[operation]
    if preview:
        title += " 미리보기"
    print(f"\n{title}\n\n  설치 위치: {root}\n  명령 파일: {changes['command']}", file=output)
    print("  적용 범위: 현재 Windows 계정의 모든 프로젝트", file=output)
    if operation == "update":
        print(f"  명령 버전: {changes['installed']} → {changes['selected']}", file=output)
    action = {"add": "추가", "remove": "제거", "keep": "유지"}[changes["path_action"]]
    print(f"  사용자 PATH: {changes['path_entry']} ({action})\n\n프로젝트와 WIKI는 변경하지 않습니다.", file=output)
    if operation == "remove":
        print("소유를 확인한 실행 환경을 제거하며, 사용자 수정/추가 자료와 사용 중인 환경은 남깁니다.", file=output)
        for path in changes["environments_to_remove"]:
            print(f"제거할 실행 환경: {path}", file=output)


def run(args, release, stream, output):
    base = {"operation": f"command.{args.operation}", "stage": "apply" if args.apply else "plan"}
    if args.apply:
        value = read_confirmation(args, stream)
        plan, decision = confirm_request(value["plan_ref"], operation=args.operation, release=release,
                                          decision=value["decision"], evidence=value["evidence"])
        if decision == "cancelled":
            return base | {"status": "cancelled", "message": "관리 계획을 취소했습니다. 기존 명령과 PATH를 보존했습니다."}, 4
    elif args.preview:
        context = inspect_request(args.operation, release.wheel, **release.options)
        result = base | {"status": "ready", "registration_root": context["root"], "change_required": context["status"] != "unchanged"}
        if not result["change_required"]:
            message = "이미 등록된 명령을 그대로 사용합니다." if context["reason"] == "command_ready" else "제거할 명령 등록이 없습니다."
            if not args.json:
                print(f"등록 위치: {context['root']}", file=output)
            return result | {"reason": context["reason"], "message": message + " 사용자 PATH는 변경하지 않습니다."}, 0
        changes = _changes(context)
        if not args.json:
            _show_plan(output, args.operation, context["root"], changes, preview=True)
        message = "이전에 준비한 계획입니다. " if context["status"] == "prepared" else ""
        return result | {"changes": changes, "message": message + "아직 변경 사항을 적용하거나 결과를 검증하지 않았습니다."}, 0
    else:
        plan = prepare_request(args.operation, release.wheel, **release.options)
        if isinstance(plan, dict):
            result = base | {"status": "ready", "message": "변경할 명령 등록이 없습니다.", "reason": plan["reason"], "registration_root": plan["root"]}
            if not args.prepare:
                with Progress(output, enabled=not args.json) as progress:
                    result["cleanup"] = cleanup_registration(Path(plan["root"]), progress=None if args.json else progress.update)
            return result, 0
        record = plan.journal.record()
        changes = _changes(record["context"])
        with plan.journal.transaction() as db:
            decision = read_current_decision(db, record["plan_id"])
        approved = decision is not None and decision[3:5] == ("approved", plan.review.sha256)
        if args.prepare or not approved and (args.json or not stream.isatty() or not output.isatty()):
            return base | {"status": "needs_input", "reason": "registration_confirmation_required",
                           "registration_root": record["root"], "plan_ref": plan.reference(), "changes": changes,
                           "message": "현재 사용자 계정의 명령 파일과 PATH 변경 확인이 필요합니다. plan_ref와 실제 응답을 같은 관리 명령의 --apply --input으로 전달해 주세요."}, 3
        if not approved:
            _show_plan(output, args.operation, record["root"], changes)
            print("중단되면 같은 관리 명령으로 재개할 수 있습니다.", file=output)
            print("진행률은 각 줄의 작업 기준이며, 남은 시간을 뜻하지 않습니다.", file=output)
            question = "갱신을 진행할까요?" if args.operation == "update" else f"{OPERATION_NAMES[args.operation]}를 진행할까요?"
            answer, agreed = confirm(stream, output, question, default=args.operation == "install")
            plan, decision = confirm_request(plan.reference(), operation=args.operation, release=release,
                                              decision="approved" if agreed else "cancelled",
                                              evidence={"channel": "terminal", "response": answer})
            if not agreed:
                return base | {"status": "cancelled", "message": "관리 계획을 취소했습니다. 기존 명령과 PATH를 보존했습니다."}, 4
    if not args.json:
        print(file=output, flush=True)
    with Progress(output, enabled=not args.json) as progress:
        result = execute_registration(plan, wheel=release.wheel, progress=None if args.json else progress.update)
    notified = notify_environment() if not result.get("previously_completed") else None
    retained = result.get("retained_environments", [])
    message = "명령 등록을 확인했습니다. 새 환경을 받는 터미널에서 oneploom을 실행하거나 표시한 명령의 전체 경로를 사용해 주세요."
    if args.operation == "update":
        message = f"현재 계정의 OnepLoom 명령을 {release.version} 버전으로 갱신했습니다."
    if args.operation == "remove":
        message = "시작 명령 제거를 확인했습니다. 프로젝트와 WIKI는 보존했습니다."
        if retained:
            message += " 변경되거나 사용 중인 실행 환경이 남았습니다. 직접 추가한 자료를 확인하고 사용 중인 창을 닫은 뒤 command remove로 다시 확인해 주세요."
    if result.get("previously_completed"):
        message = "이미 완료한 요청의 기록입니다. 현재 설정에는 다시 적용하지 않았습니다. 현재 명령 상태는 command install --preview로 확인해 주세요."
        if retained:
            message += " 당시 제거하지 않은 실행 환경은 retained_environments에 남아 있습니다."
    return result | base | {"stage": "apply", "status": "ready", "message": message, "environment_notified": notified}, 0


def main(argv=None, *, release_root=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = None
    try:
        args = parse_args(argv)
        if args is None:
            return 0
        if release_root is None:
            raise Problem("release_required", "공식 배포 폴더의 oneploom.py를 실행해 주세요. 개발 코드만으로 설치 위치를 추정하지 않습니다.", 3)
        release = load_release(release_root)
        handler = update.run if args.command == "update" else run
        result, code = handler(args, release, sys.stdin, sys.stdout)
    except Problem as error:
        code = error.code
        result = {"status": {1: "error", 2: "error", 3: "needs_input", 4: "cancelled", 5: "unsupported"}[code],
                  "reason": error.reason, "message": str(error)}
    except KeyboardInterrupt:
        code, result = 4, {"status": "cancelled", "reason": "user_cancelled", "message": "중단했습니다. 이미 반영한 변경은 되돌리지 않습니다. 같은 관리 명령으로 상태를 다시 확인해 주세요."}
    except Exception:
        code, result = 1, {"status": "error", "reason": "internal_error", "message": "관리 도중 내부 오류가 발생했습니다. 파일과 로컬 기록을 보존하고 사용한 관리 명령과 오류 코드 internal_error를 알려 주세요. 개인 경로나 입력 원문은 공유하지 마세요."}
    if args is not None:
        if args.command == "update" and result.get("reason") == "user_cancelled":
            result["message"] = "중단했습니다. 같은 배포본에서 update --check로 현재 상태와 복원 가능 여부를 확인하세요."
        result.setdefault("operation", "project.update" if args.command == "update" else f"command.{args.operation}")
        result.setdefault("stage", "apply" if args.apply else "plan")
    json_output = args.json if args is not None else "--json" in argv
    if json_output:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["message"], file=sys.stderr if code in (1, 2) else sys.stdout)
        if result.get("command"):
            print(f"명령: {result['command']}")
        notice = cleanup_notice(result.get("cleanup", {}), root=result.get("root", result.get("registration_root")))
        if notice:
            print("\n" + notice)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
