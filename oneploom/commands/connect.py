"""WIKI 연결의 미리보기, 계획 확인과 적용을 사람/JSON 입력으로 제공한다."""

import json
import re
from dataclasses import replace
from pathlib import Path

from ..errors import Problem
from .prompts import ask, cleanup_notice, confirm, show
from .inputs import read_json
from ..plans.models import PlanDecision
from ..projects import connect
from ..projects.loading import find_state_database, load_connection
from ..projects.planning import connection_values
from ..projects.store import parse_connection_change
from ..projects.suggestions import WikiChoice, first_wiki


_CONNECTED = ("WIKI 연결을 저장하고 다시 확인했습니다. 열려 있는 Codex에서 새 WIKI를 사용할 수 있으면 "
              "그 대화에서 계속하세요. 접근이 거부될 때만 Codex의 권한 안내를 확인하세요.")


def read_request(args, stream):
    if args.input is None:
        data = {}
    else:
        try:
            data = read_json(args.input, stream)
        except (OSError, UnicodeError, ValueError, RecursionError) as error:
            raise Problem("invalid_connection_input", "연결 입력을 UTF-8 JSON 객체로 전달해 주세요. 입력 원문은 출력하지 않습니다.", 2) from error
    reference = "review_ref" if args.chat else "plan_ref"
    allowed = {"project_root", reference, "decision", "evidence"} if args.apply else {
        "project_root", "wiki_root", "register_command", "initialize_local"}
    if args.cancel:
        allowed = {"project_root"}
    if not isinstance(data, dict) or set(data) - allowed:
        raise Problem("invalid_connection_input", "connect에서 지원하는 입력 필드와 객체 형식을 확인해 주세요.", 2)
    for field in ("project_root", "wiki_root"):
        if field in data and (not isinstance(data[field], str) or not data[field].strip()):
            raise Problem("invalid_connection_input", "프로젝트와 WIKI 경로에는 비어 있지 않은 문자열이 필요합니다.", 2)
    for field in ("register_command", "initialize_local"):
        if field in data and type(data[field]) is not bool:
            raise Problem("invalid_connection_input", "등록과 최초 준비 여부에는 true 또는 false가 필요합니다.", 2)
    if data.get("register_command"):
        raise Problem("external_management_required", "명령 등록은 내려받은 배포 폴더에서 py -3 oneploom.py command install로 준비해 주세요. connect는 PATH를 변경하지 않으므로 register_command를 생략하고 다시 연결해 주세요.", 3)
    if args.apply and not {reference, "decision", "evidence"} <= set(data):
        raise Problem("connection_confirmation_required", f"적용에는 준비한 {reference}와 decision, 실제 응답의 evidence가 필요합니다.", 3)
    if args.apply and args.chat:
        value = data[reference]
        if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
            raise Problem("invalid_plan_reference", "대화에서 확인한 review_ref를 그대로 전달해 주세요.", 2)
    return data


def _result(root, stage, status, message, **details):
    return {"operation": "connect", "stage": stage, "status": status,
            "project_root": str(root), "message": message, **details}


def _ready(root, connected, message, *, cleanup=True):
    result = _result(root, "connection", "ready", message, wiki_root=str(connected.wiki_root))
    if cleanup:
        result["cleanup"] = connect.cleanup_request(root)
        notice = cleanup_notice(result["cleanup"])
        if notice:
            result["message"] += "\n\n" + notice
    return result, 0


def _review(plan, chat):
    return {"review_ref": plan.review_ref()} if chat else {"plan_ref": plan.reference()}


def _cancel_pending(root, interactive, stream, output, *, chat):
    plan = connect.read_pending_request(root)
    if plan is None:
        return _result(root, "plan", "ready", "취소할 미확인 연결 계획이 없습니다. 기존 연결은 유지합니다."), 0
    details = _review(plan, chat)
    task, before, after, *_ = parse_connection_change(plan.review.scope_json)
    details.update(previous_wiki_root=before.get("wiki_path"), wiki_root=after["wiki_path"])
    stale = plan.review.plans[0].decision_id is not None
    notice = ("연결을 마치지 못한 계획입니다. 이미 만들어진 폴더와 파일은 그대로 둡니다."
              if "wiki_parent_identity" in task["change"]["context"] else
              "승인한 폴더를 같은 위치에서 확인할 수 없어 적용하지 못한 계획입니다." if stale
              else "현재 WIKI에 접근하지 않고 저장된 계획을 표시합니다.")
    result = _result(root, "plan", "needs_input", notice, **details)
    if not interactive:
        return result | {"reason": "connection_confirmation_required",
                         "message": notice + " 계획 확인값과 실제 사용자 응답, decision=cancelled를 같은 모드의 --apply --input에 전달해 주세요."}, 3
    show(output, "\n[WIKI 연결 계획 취소]\n", f"  프로젝트: {root}",
         f"  기존 WIKI: {details['previous_wiki_root'] or '없음'}", f"  계획한 WIKI: {details['wiki_root']}",
         "", notice, "취소해도 기존 연결과 기록, 문서는 보존합니다.")
    prompt = "이 미적용 연결 계획을 취소할까요?" if stale else "이 미확인 연결 계획을 취소할까요?"
    response, agreed = confirm(stream, output, prompt, default=False)
    if not agreed:
        return result | {"status": "cancelled", "message": "취소 요청을 중단했습니다. 기존 계획은 그대로 보존합니다."}, 4
    connect.apply_request(root, plan.reference(), decision=PlanDecision.CANCELLED,
                          evidence={"channel": "terminal", "response": response})
    return _result(root, "apply", "cancelled", "연결 계획을 취소했습니다. connect로 새 경로를 준비할 수 있습니다."), 0


def _location(root, interactive):
    try:
        current = load_connection(root)
    except Problem as error:
        if error.reason == "connection_setup_required":
            try:
                pending = connect.read_pending_request(root)
            except Problem as problem:
                if problem.reason != "setup_profile_mismatch":
                    raise
                # 다른 실행 계정의 빈 목록을 참고하지 않는다. 계획 저장에는 원래 계정이 필요하다.
                choice = first_wiki(root, project_only=True)
                return replace(choice, message=choice.message + " 프로젝트 안에서만 확인했습니다. "
                               "연결을 준비할 때 원래 계정의 기존 기록을 확인합니다.")
            if pending is None:
                return first_wiki(root)
            plan, _, after, *_ = parse_connection_change(pending.review.scope_json)
            create = "wiki_parent_identity" in plan["change"]["context"]
            return WikiChoice("완료하지 않은 연결 계획입니다. 다른 위치를 쓰려면 oneploom connect --cancel로 "
                              "기존 계획을 먼저 취소해 주세요.", Path(after["wiki_path"]), create=create)
        if error.reason == "wiki_not_connected" or (interactive and error.reason in
                                                     ("wiki_changed", "invalid_wiki", "wiki_not_found")):
            return WikiChoice(str(error))
        raise
    return WikiChoice("", current.wiki_root, connected=True)


def _ask_location(choice, stream, output):
    show(output, "\n[WIKI 폴더 선택]\n", "프로젝트 기준 경로나 절대 경로를 입력하세요.")
    if choice.message:
        show(output, choice.message)
    for path in choice.candidates:
        show(output, f"  - {path}")
    default = f"Enter: {choice.suggested}" if choice.suggested else "필수 입력, 기본값 없음"
    while True:
        answer = ask(stream, output, f"연결할 WIKI 폴더 ({default}, n/q로 취소)")
        if answer == "":
            raise Problem("input_ended", "입력이 종료됐습니다. 새 승인은 저장하지 않았습니다. connect를 다시 실행해 같은 경로의 계획을 확인하거나 connect --cancel로 미확인 계획을 취소해 주세요.", 3)
        wiki = answer.strip()
        if wiki.lower() in ("n", "no", "q"):
            return None
        if wiki or choice.suggested:
            return wiki or str(choice.suggested)
        show(output, "WIKI 폴더 경로를 입력해 주세요. n 또는 q로 취소할 수 있습니다.")


def run(root, args, data, stream, output):
    interactive = not args.json and args.input != "-" and stream.isatty() and output.isatty()
    if args.cancel:
        return _cancel_pending(root, interactive, stream, output, chat=args.chat)
    if args.apply:
        if args.chat:
            plan = connect.read_pending_request(root)
            if plan is None or plan.review_ref() != data["review_ref"]:
                raise Problem("plan_changed", "확인한 연결 계획이 남아 있지 않거나 달라졌습니다. "
                              "connect --preview --json으로 현재 연결을 확인하고 이전 승인을 재사용하지 마세요.", 3)
            reference = plan.reference()
        else:
            reference = data["plan_ref"]
        connected = connect.apply_request(root, reference, decision=data["decision"], evidence=data["evidence"])
        if connected is None:
            return _result(root, "apply", "cancelled", "연결 계획을 취소했습니다. 기존 연결은 보존했습니다."), 4
        return _ready(root, connected, _CONNECTED)

    wiki = data.get("wiki_root")
    if wiki is None:
        choice = _location(root, interactive)
        if interactive:
            wiki = _ask_location(choice, stream, output)
            if wiki is None:
                return _result(root, "plan", "cancelled", "경로 입력을 취소했습니다. 기존 연결과 저장된 계획은 유지합니다."), 4
        elif not choice.connected:
            return _result(root, "plan", "needs_input", choice.message + " 선택한 위치를 wiki_root로 전달해 주세요.",
                           reason="wiki_path_required", create_wiki=choice.create,
                           suggested_wiki_root=str(choice.suggested) if choice.suggested else None,
                           wiki_candidates=[str(path) for path in choice.candidates]), 3
        else:
            wiki = str(choice.suggested)
    if args.preview:
        values, observed = connection_values(root, wiki, {}, first=find_state_database(root) is None)
        wiki_root = values["wiki_path"]
        return _result(root, "plan", "ready", "연결할 위치를 확인했습니다. 계획 저장과 실제 반영은 하지 않았습니다.",
                       wiki_root=wiki_root, create_wiki="wiki_parent_identity" in observed), 0
    initial = data.get("initialize_local", False)
    try:
        plan = connect.prepare_request(root, wiki, initialize_local=initial)
    except Problem as error:
        if error.reason != "local_setup_confirmation_required" or not interactive:
            raise
        show(output, "이 작업 사본에는 로컬 기록이 없습니다. 기존 기록이 사라진 경우에는 취소하세요.")
        _, agreed = confirm(stream, output, "새 작업 사본의 첫 연결이 맞나요?", default=False)
        if not agreed:
            return _result(root, "plan", "cancelled", "최초 준비를 취소했습니다. 기존 기록을 복구하거나 새 작업 사본인지 확인해 주세요."), 4
        plan = connect.prepare_request(root, wiki, initialize_local=True)
    if plan is None:
        current = load_connection(root)
        return _ready(root, current, "이미 같은 WIKI를 사용하고 있습니다. 새 계획과 확인을 만들지 않았습니다.", cleanup=not args.prepare)
    task, before, after, *_ = parse_connection_change(plan.review.scope_json)
    create = "wiki_parent_identity" in task["change"]["context"]
    previous, wiki_root = before.get("wiki_path"), after["wiki_path"]
    internal = Path(wiki_root).is_relative_to(root)
    replacement = previous == wiki_root
    notice = "연결 계획을 준비했습니다. 확인 전에는 새 연결을 적용하지 않습니다."
    if create:
        notice = "승인하면 표시한 위치에 빈 폴더 하나를 만들고 WIKI로 연결합니다."
    elif replacement:
        notice = "같은 위치에 다른 폴더가 있습니다. 기존 WIKI와 별개의 폴더로 연결합니다."
    if internal:
        notice += " 이 폴더에 저장할 문서는 프로젝트의 Git에 포함될 수 있습니다."
    result = _result(root, "plan", "ready", notice,
                     wiki_root=wiki_root, previous_wiki_root=previous, **_review(plan, args.chat),
                     wiki_replaced=replacement, create_wiki=create,
                     wiki_location="internal" if internal else "external",
                     resume_policy="승인 뒤 중단되면 다음 시작/연결에서 같은 대상과 조건을 다시 확인하고 남은 저장만 이어갑니다.")
    if args.prepare:
        if not args.json and not output.isatty():
            print(json.dumps(result, ensure_ascii=False, indent=2), file=output)
        elif not args.json:
            show(output, "\n[WIKI 연결 계획]\n", f"  프로젝트: {root}", f"  기존 WIKI: {previous or '없음'}",
                 f"  사용할 WIKI: {wiki_root}", "자동화에 필요한 확인값은 --prepare --json으로 조회하세요.")
        return result, 0
    if not interactive:
        return result | {"status": "needs_input", "reason": "connection_confirmation_required",
                         "message": notice + " 준비한 계획의 확인값과 실제 사용자 선택을 같은 모드의 --apply --input에 전달해 주세요."}, 3
    show(output, "\n[WIKI 연결 확인]\n", f"  프로젝트: {root}", f"  기존 WIKI: {previous or '없음'}",
         f"  사용할 WIKI: {wiki_root} ({'내부' if internal else '외부'})", "")
    if replacement or create or internal:
        show(output, notice)
    if previous:
        show(output, "변경 전 WIKI의 문서와 복원 기록은 새 연결로 옮기지 않습니다.")
    show(output, "연결은 이 사본에만 저장합니다. 기존 문서와 Codex 전역 설정은 유지합니다.",
         "승인 뒤 중단되면 다음 실행에서 남은 연결 작업을 확인합니다.")
    prompt = "이 폴더를 만들고 연결할까요?" if create else "이 연결을 적용할까요?"
    response, agreed = confirm(stream, output, prompt, default=not replacement)
    decision = PlanDecision.APPROVED if agreed else PlanDecision.CANCELLED
    connected = connect.apply_request(root, plan.reference(), decision=decision,
                                      evidence={"channel": "terminal", "response": response})
    if connected is None:
        return result | {"stage": "apply", "status": "cancelled", "message": "연결 계획을 취소했습니다. 기존 연결은 보존했습니다."}, 4
    return _ready(root, connected, _CONNECTED)
