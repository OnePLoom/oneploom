"""현재 사본의 갱신, 재시도와 이전 구성 복원을 같은 비교 결과에서 선택한다."""

from difflib import unified_diff
from pathlib import Path

from ..errors import Problem
from ..harness import bundle
from ..installation.release import load_release
from ..projects.discovery import resolve_project
from ..updates import execution
from ..updates.comparison import unit
from ..updates.records import OPERATION
from .inputs import harness_approval
from .prompts import confirm


_ACTIONS = {"apply": "새 배포본 적용", "retry": "중단한 갱신 재시도", "restore": "이번 갱신 전체 복원"}
_LABELS = {"harness": "기본 하네스", "git": "Git 스킬", "explainers": "설명 스킬"}


def add_parser(commands):
    parser = commands.add_parser("update", help="현재 작업 사본의 하네스 갱신과 중단 복구", allow_abbrev=False)
    parser.add_argument("--project", action="append", metavar="PATH",
                        help="갱신할 Git 작업 폴더. 프로젝트 안에서 실행할 때는 생략할 수 있습니다.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--retry", action="store_true", help="중단된 같은 배포본의 남은 변경을 재시도")
    action.add_argument("--restore", action="store_true", help="이 요청의 모든 변경을 사용자 편집이 포함된 직전 상태로 복원")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="선택한 배포본과 비교만 수행. 파일 변경이나 Codex 실행 없음")
    mode.add_argument("--apply", action="store_true", help="검토한 선택과 사용자 응답을 --input으로 전달")
    parser.add_argument("--input", metavar="FILE|-", help="plan_ref, decision, sessions_closed, evidence가 있는 UTF-8 JSON. "
                        "instruction_review가 있을 때만 검토 후 instructions_reviewed를 추가하세요.")
    parser.add_argument("--json", action="store_true", help="대화형 승인 없이 구조화된 결과 출력")
    parser.set_defaults(operation="update")


def _diff(before, after):
    lines = unified_diff(before.splitlines(), after.splitlines(), n=0, lineterm="")
    return list(lines)[2:]


def _changes(review):
    result = []
    for name, target in review.plan.after.items():
        current = review.plan.before[name]
        edits = _diff(current.decode("utf-8-sig"), target.decode("utf-8-sig"))
        result.append({"path": name, "unit": unit(name), "applied": name in review.applied, "diff": edits})
    return result


def _summary(review, result, root):
    plan = review.plan
    instructions = result.get("instruction_review")
    changes = result["changes"]
    lines = ["OnepLoom 프로젝트 하네스 갱신", "", f"  프로젝트: {root}",
             f"  기본 하네스: {result['installed']}   선택한 배포본: {result['selected']}"]
    for group, version in result.get("components", {}).items():
        lines.append(f"  {_LABELS[group]}: {version}")
    if not review.actions():
        lines.append("\n같은 배포 기준입니다. 현재 편집은 유지합니다. Codex의 활성 상태는 별도입니다.")
        return "\n".join(lines)
    def show_diff(item):
        for line in item["diff"]:
            lines.append("    " + "".join(c if c.isprintable() else " " for c in line))

    if instructions:
        lines.append(f"\n  필수 규칙 변경 (이전 배포본 - / 새 배포본 +)\n  {instructions['path']} 파일은 유지합니다.")
        show_diff(instructions)
        lines.append("팀 지침과 비교하세요. Codex에 맡기려면 이 차이로 빠진 동작이 있는지 물어보세요. "
                     "확실하지 않으면 취소하고 조정한 뒤 다시 확인하세요.")
    if not changes:
        lines.append("\n파일 변경 없이 배포 기준과 실제 연결만 확인합니다.")
    for item in changes:
        status = "이미 반영" if item["applied"] else "미반영"
        lines.append(f"\n  {_LABELS[item['unit']]} · {item['path']} ({status})")
        if item["path"] == bundle.NOTICE:
            lines.append("    OnepLoom의 저작권 고지와 MIT 허가문을 추가합니다.")
        else:
            show_diff(item)
    lines += ["", "위 차이는 갱신 방향입니다. 팀이 수정한 규칙과 함께 사용할 수 있는지 확인해 주세요.",
              "다른 대화와 처리기를 먼저 종료하세요. 이 프로젝트에만 적용하며 WIKI와 프로그램은 바꾸지 않습니다.",
              "실패하면 즉시 멈추고 안전한 경우 실패한 묶음만 복원합니다. 완료한 묶음은 재시도에 사용합니다.",
              "같은 배포본의 update --retry로 이어가거나 update --restore로 이번 변경 전체를 직전 상태로 되돌릴 수 있습니다."]
    if review.pending:
        if review.pending.restoring:
            lines[-1] = "전체 복원이 진행 중입니다. update --restore로 복원만 이어갈 수 있습니다."
        lines.append("완료 전에는 이 프로젝트의 하네스 실행을 보류하세요.")
    return "\n".join(lines)


def run(args, release, stream, output):
    root = resolve_project(args.project, Path.cwd())
    if root is None:
        raise Problem("project_not_found", "현재 위치에서 Git 프로젝트를 찾지 못했습니다. "
                      "프로젝트 폴더에서 실행하거나 update 뒤에 --project PATH로 대상 폴더를 지정해 주세요.", 3)
    if release.root.is_relative_to(root):
        raise Problem("update_external_required", "프로젝트 밖에 관리 ZIP을 풀고 해당 경로의 oneploom.py로 실행하세요.", 3)
    review = execution.inspect(root, release)
    changes = _changes(review)
    refs = {action: review.reference(action) for action in review.actions()}
    result = {"operation": OPERATION, "stage": "plan", "changes": changes, "plan_refs": refs,
              "installed": review.plan.origin.versions["harness"], "selected": release.version,
              "status": "pending" if review.pending else "available" if refs else "current"}
    if len(review.plan.origin.versions) > 1:
        result["components"] = {key: value for key, value in review.plan.origin.versions.items() if key != "harness"}
    if review.instruction_review:
        result["instruction_review"] = {
            "path": review.plan.origin.instructions, "diff": _diff(*review.instruction_review),
            "message": "현재 대화에서 허용된 팀 지침과 새 필수 규칙의 적용 조건, 책임과 완료 기준을 대조하세요. "
                       "빠진 동작이나 충돌을 설명하고 불확실하면 적용을 보류하세요. 사용자가 필수 동작을 확인하고 "
                       "갱신에 동의한 경우에만 적용 입력에 instructions_reviewed를 true로 추가하세요."}
    action = "restore" if args.restore else "retry" if args.retry else "apply"
    message = _summary(review, result, root)
    if args.check or (not refs and not (args.apply or args.retry or args.restore)):
        return result | {"message": message if not args.json else "로컬 배포 기준과 변경 범위를 확인했습니다. 실행 검증 전입니다."}, 0
    if action not in refs:
        raise Problem("update_action_required", message + "\n현재 가능한 선택을 update --check로 확인하세요.", 3)
    reference = refs[action]
    if args.apply:
        evidence = harness_approval(args.input, stream, reference, operation="update",
                                    review_instructions=bool(review.instruction_review))
    elif args.json or not stream.isatty() or not output.isatty():
        return result | {"status": "needs_input", "message": "대화형 터미널에서 실행하거나 update --check로 선택과 "
                         "실행 종료를 확인하고 --apply --input으로 승인하세요."}, 3
    else:
        print(message, file=output)
        question = ("팀 지침에서 새 필수 동작을 확인하고 관련 실행을 종료했나요? 동의하면 갱신합니다."
                    if review.instruction_review else f"관련 실행을 종료했고 '{_ACTIONS[action]}'을 진행할까요?")
        answer, agreed = confirm(stream, output, question, default=False)
        evidence = {"channel": "terminal", "response": answer} if agreed else None
    if not evidence:
        return {"operation": OPERATION, "status": "cancelled", "message": "취소했습니다. 현재 파일과 진행 상태를 유지합니다."}, 4
    if review.instruction_review:
        evidence["input_ref"] = reference
    if load_release(release.root) != release:
        raise Problem("update_release_changed", "배포본이 달라졌습니다. 같은 배포본에서 다시 확인하세요.", 3)
    notices = []

    def notify(value):
        notices.append(value)
        if not args.json:
            print(value, file=output, flush=True)

    try:
        outcome = execution.execute(root, release, action, reference, evidence, notify=notify)
    except Problem as error:
        if notices and args.json:
            raise Problem(error.reason, "\n".join([*notices, str(error)]), error.code) from error
        raise
    message = "이번 갱신 전 구성으로 복원했습니다." if outcome == "restored" else "프로젝트 하네스를 갱신했습니다."
    return {"operation": OPERATION, "stage": "apply", "status": outcome, "message": message +
            " 파일과 Codex의 스킬·훅 등록을 확인했습니다. 새 대화에서 사용하세요."}, 0
