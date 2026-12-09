"""최초 연결과 프로젝트 하네스 준비를 같은 명령에서 안내한다."""

from argparse import Namespace
import json
from pathlib import Path

from ..errors import Problem
from ..harness import installation
from ..projects.config import parse_json
from ..projects.connect import resume_connection
from .connect import run as connect_run
from .prompts import confirm


def read_request(args, stream):
    if args.input is None:
        return {}
    try:
        raw = stream.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        value = parse_json(raw)
        if not isinstance(value, dict) or (set(value) - {"plan_ref", "evidence", "recovery_ref", "decision"} or not {"plan_ref", "evidence"} <= set(value)):
            raise ValueError("input fields")
        if value.get("decision", "approved") not in ("approved", "cancelled") or (value.get("decision") == "cancelled" and "recovery_ref" in value):
            raise ValueError("decision")
        return value
    except (ValueError, OSError, UnicodeError, RecursionError) as error:
        raise Problem("invalid_install_input", "init --apply 입력에는 준비한 plan_ref와 실제 확인의 evidence를 전달해 주세요.", 2) from error


def ensure_connection(root, stream, output):
    try:
        return resume_connection(root), 0
    except Problem as error:
        if error.reason not in ("connection_setup_required", "wiki_not_connected") or not stream.isatty():
            raise
    print("이 작업 사본의 WIKI를 먼저 연결합니다.", file=output)
    options = Namespace(input=None, json=False, cancel=False, apply=False, preview=False, prepare=False)
    _, code = connect_run(root, options, {}, stream, output)
    return (resume_connection(root), 0) if code == 0 else (None, code)


def run(root, args, stream, output, *, connected=False):
    if args.preview:
        result = installation.preview(root)
        return {"operation": "init", "stage": "plan", **result,
                "message": "하네스 자산의 준비 범위를 조회했습니다. 파일과 설정은 수정하지 않았습니다."}, 0
    data = read_request(args, stream)
    if getattr(args, "cancel", False) or data.get("decision") == "cancelled":
        current = installation.read_installation(root)
        if current is None:
            if args.apply:
                raise Problem("harness_plan_changed", "취소 입력에 해당하는 미완료 계획이 없습니다. init --preview로 확인해 주세요.", 3)
            return {"operation": "init", "status": "unchanged", "message": "취소할 미적용 계획이 없습니다."}, 0
        reference = current.reference()
        if args.apply:
            installation.cancel(root, data["plan_ref"], evidence=data["evidence"])
        elif args.json or not stream.isatty():
            return {"operation": "init", "stage": "cancel", "status": "needs_input", "plan_ref": reference,
                    "message": "파일 적용 전 계획만 취소할 수 있습니다. plan_ref, decision=cancelled와 실제 확인 evidence를 init --apply --input으로 전달해 주세요."}, 0
        else:
            print("준비한 하네스 계획만 취소합니다. 프로젝트 파일과 연결 기록은 삭제하지 않습니다.", file=output)
            response, agreed = confirm(stream, output, "미적용 계획을 취소할까요?", default=False)
            if not agreed:
                return {"operation": "init", "status": "unchanged", "message": "현재 계획을 유지했습니다."}, 4
            installation.cancel(root, reference, evidence={"channel": "terminal", "response": response})
        return {"operation": "init", "status": "cancelled", "message": "미적용 계획을 취소했습니다. init으로 현재 파일을 반영한 새 계획을 준비할 수 있습니다."}, 0
    if not connected and not args.apply and not args.prepare and not args.json:
        _, code = ensure_connection(root, stream, output)
        if code:
            return {"operation": "init", "stage": "connection", "status": "cancelled", "message": "최초 연결을 중단했습니다."}, code
    plan = installation.prepare(root)
    scope = plan.scope()
    result = {"operation": "init", "stage": "assets", "plan_ref": plan.reference(),
              "changes": [{"path": c["details"]["path"], "action": c["action"]} for c in scope["changes"]],
              "reused": list(scope["change"]["context"]["preserved"]), "status": "prepared"}
    if args.apply and data["plan_ref"] != plan.reference():
        raise Problem("harness_plan_changed", "현재 프로젝트의 준비한 plan_ref와 입력이 다릅니다. init --preview로 확인해 주세요.", 3)
    if plan.completed:
        return result | {"status": "ready", "message": "기존 하네스 적용본을 재사용합니다. 사용자 편집을 갱신하지 않았습니다."}, 0
    if args.prepare:
        result["message"] = "하네스 준비 범위를 저장했습니다. 사용자 확인 전에는 프로젝트 자산을 쓰지 않습니다."
        if not args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2), file=output)
        return result, 0
    evidence = data.get("evidence")
    recovery = data.get("recovery_ref")

    def report(completed, total):
        filled = completed * 20 // total
        print(f"하네스 파일 준비 [{'#' * filled}{'-' * (20 - filled)}] {completed}/{total}개", file=output, flush=True)

    while True:
        try:
            installation.apply(root, plan.reference(), evidence=evidence, recovery=recovery,
                               progress=None if args.json else report)
            break
        except Problem as error:
            if error.reason == "file_edit_restored":
                raise Problem(error.reason, "저장에 실패해 수정 전 내용으로 되돌렸습니다. 쓰기 조건을 해결하고 같은 init을 다시 실행해 주세요.", 3) from error
            if error.reason not in ("harness_confirmation_required", "edit_recovery_required", "edit_recovery_pending"):
                raise
            needs_recovery = error.reason != "harness_confirmation_required"
            if needs_recovery:
                recovery = installation.recovery_reference(root)
                result["recovery_ref"] = recovery
            if args.json or not stream.isatty():
                return result | {"status": "needs_input", "reason": error.reason,
                                 "message": "init으로 현재 범위를 확인해 주세요. 자동화에서는 plan_ref와 실제 확인 evidence, "
                                            "중단 파일이 있으면 recovery_ref도 init --apply --input으로 전달합니다."}, 3
            print(f"프로젝트: {root}", file=output)
            if needs_recovery:
                print(f"중단된 파일: {recovery['path']}", file=output)
                print("부분 저장과 이후 사용자 편집은 자동으로 구분할 수 없습니다. 현재 파일을 먼저 확인해 주세요. "
                      "진행하면 현재 본문을 로컬 DB에 보존한 뒤, 처음 확인한 설치 내용으로 다시 저장합니다.", file=output)
                question = "이 파일을 보존하고 준비한 내용으로 다시 저장할까요?"
            else:
                for change in result["changes"]:
                    print(f"  {'추가' if change['action'] == 'create' else '기존 내용 보존 후 연결 추가'}: {change['path']}", file=output)
                print("기존 개인 자산과 설정은 보존합니다. 기기별 경로와 설치 기준은 Git에서 제외한 로컬 DB에 저장합니다.", file=output)
                question = "이 하네스 준비를 적용할까요?"
            response, agreed = confirm(stream, output, question, default=False)
            if not agreed:
                return result | {"status": "cancelled", "message": "하네스 적용을 취소했습니다. 기록과 현재 파일을 보존했습니다."}, 4
            evidence = {"channel": "terminal", "response": response}
    return result | {"status": "ready", "message": "하네스 파일을 준비하고 다시 읽어 확인했습니다. "
                     "Codex에서 프로젝트 신뢰와 /hooks의 OnepLoom 항목을 확인해 주세요. 호스트 승인과 실제 AI 사용은 아직 확인하지 않았습니다."}, 0


def ensure_harness(root, stream, output):
    options = Namespace(input=None, json=False, preview=False, prepare=False, apply=False)
    result, code = run(root, options, stream, output, connected=True)
    print(result["message"], file=output)
    return code
