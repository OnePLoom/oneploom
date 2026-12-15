"""지금 선택한 프로젝트에서 하네스 사용을 끝내기 전에 범위와 보존 대상을 보여 준다."""

from difflib import unified_diff

from ..errors import Problem
from ..updates import execution
from ..updates.comparison import DETACH
from .inputs import harness_approval
from .prompts import confirm


def _changes(review):
    for name, target in review.plan.after.items():
        item = {"path": name, "action": "remove" if target is None else "edit", "applied": name in review.applied}
        if target is not None:
            before = review.plan.before[name].decode("utf-8-sig").splitlines()
            after = target.decode("utf-8-sig").splitlines()
            item["diff"] = list(unified_diff(before, after, n=0, lineterm=""))[2:]
        yield item


def _summary(root, review, changes):
    lines = ["현재 프로젝트의 하네스 적용 해제", "", f"  프로젝트: {root}", ""]
    for item in changes:
        label = "파일 제거" if item["action"] == "remove" else "설치한 부분 되돌림"
        progress = " (해제 반영됨)" if item["applied"] else ""
        lines.append(f"  {label}  {item['path']}{progress}")
        for line in item.get("diff", []):
            lines.append("    " + "".join(c if c.isprintable() else " " for c in line))
    if not changes:
        lines.append("  직접 설치한 파일 변경이 없습니다. 이 사본의 적용 기록만 종료합니다.")
    lines += ["", "위 목록은 해제 방향입니다. 팀이 직접 둔 파일과 설정은 계속 동작할 수 있습니다.",
              "WIKI와 연결, 로컬 이력, 계정 명령과 다른 프로젝트는 유지합니다.",
              "공유 파일 변경은 Git에 자동으로 올리지 않습니다. 이 프로젝트의 대화와 처리기를 먼저 종료하세요."]
    if review.pending:
        if review.pending.cleaning:
            lines.append("해제 확인을 마쳤습니다. oneploom detach --retry로 남은 정리만 마치세요.")
        elif review.pending.restoring:
            lines.append("원래 구성으로 돌아가는 중입니다. oneploom detach --restore로 복원을 마치세요.")
        else:
            lines.append("계속하려면 oneploom detach --retry, 해제 전으로 돌아가려면 oneploom detach --restore를 사용하세요.")
    else:
        lines.append("결과 확인 뒤 임시 자료 정리를 시작하면 복원을 선택할 수 없습니다. 다시 적용하려면 oneploom init을 사용하세요.")
    return "\n".join(lines)


def run(root, args, stream, output):
    review = execution.inspect_detach(root)
    action = "restore" if args.restore else "retry" if args.retry else "apply"
    if not review:
        if args.apply or action != "apply":
            raise Problem("detach_missing", "적용할 해제 계획이 없습니다. oneploom detach --check로 현재 프로젝트를 확인하세요.", 3)
        return {"operation": DETACH, "status": "unchanged", "message": "현재 사본에 해제할 설치 기록이 없습니다. "
                "직접 둔 지침과 공유 파일은 유지합니다."}, 0
    changes = list(_changes(review))
    refs = {key: review.reference(key) for key in review.actions()}
    summary = _summary(root, review, changes)
    result = {"operation": DETACH, "stage": "plan", "project_root": str(root), "changes": changes,
              "plan_refs": refs, "message": summary, "status": "pending" if review.pending else "available"}
    if args.check:
        return result, 0
    if action not in refs:
        raise Problem("detach_action_required", summary + "\n현재 가능한 작업을 oneploom detach --check로 확인하세요.", 3)
    reference = refs[action]
    if args.apply:
        evidence = harness_approval(args.input, stream, reference, operation="detach")
    elif args.json or not stream.isatty() or not output.isatty():
        return result | {"status": "needs_input", "message": "대화형으로 실행하거나 detach --check로 범위를 확인한 뒤 "
                         "해당 선택의 승인을 --apply --input으로 전달하세요."}, 3
    else:
        print(summary, file=output)
        label = {"apply": "하네스 적용을 해제", "retry": "남은 해제 작업을 계속", "restore": "해제 전 구성으로 복원"}[action]
        answer, agreed = confirm(stream, output, f"관련 실행을 종료했고 이 프로젝트에서 {label}할까요?", default=False)
        evidence = {"channel": "terminal", "response": answer} if agreed else None
    if not evidence:
        return {"operation": DETACH, "status": "cancelled", "message": "취소했습니다. 현재 파일과 진행 상태를 유지합니다."}, 4
    notices = []
    try:
        outcome = execution.execute_detach(root, action, reference, evidence, notify=notices.append)
    except Problem as error:
        if notices:
            raise Problem(error.reason, "\n".join([*notices, str(error)]), error.code) from error
        raise
    message = ("이번 해제 직전 구성으로 복원했습니다. 새 대화에서 사용하세요." if outcome == "restored" else
               "이 프로젝트에서 설치한 하네스 적용을 해제했습니다. 팀이 직접 둔 설정은 유지됩니다. "
               "일반 대화는 codex로 시작하고, 다시 적용하려면 oneploom init을 실행하세요.")
    return {"operation": DETACH, "stage": "apply", "status": outcome, "message": message}, 0
