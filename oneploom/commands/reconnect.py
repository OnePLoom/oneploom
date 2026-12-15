"""대화형 시작과 명시적 재연결에서 같은 위치 비교와 적용을 사용한다."""

from dataclasses import asdict
import hashlib
import json

from ..errors import Problem
from ..plans.models import DecisionChannel
from ..plans.validation import is_text
from ..projects import reconnect
from ..projects.loading import load_connection
from .inputs import read_json
from .prompts import confirm


def _description(plan):
    registration = "기존 목록에 옛 위치가 있으면 갱신합니다." if plan.registered else "미등록 상태를 유지합니다."
    return ("옮긴 프로젝트의 WIKI 재연결\n\n"
            f"  이전 프로젝트: {plan.previous}\n  현재 프로젝트: {plan.root}\n"
            f"  이전 WIKI: {plan.previous_wiki}\n  현재 WIKI: {plan.wiki}\n\n"
            f"{registration} 문서와 코드, Codex 설정은 변경하지 않습니다.\n"
            "이전 위치에서 준비한 WIKI 복원 후보와 승인은 새 위치에서 다시 확인해야 합니다.")


def _reference(plan):
    body = json.dumps(asdict(plan), default=str, sort_keys=True, ensure_ascii=False)
    return {"wiki_root": str(plan.wiki), "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}


def _approved(root, stream):
    try:
        request = read_json("-", stream)
        if not isinstance(request, dict) or set(request) != {"plan_ref", "decision", "evidence"}:
            raise ValueError
        evidence, reference = request["evidence"], request["plan_ref"]
        if (request["decision"] != "approved" or not isinstance(evidence, dict)
                or set(evidence) != {"channel", "response"} or not is_text(evidence["response"])
                or not isinstance(reference, dict) or set(reference) != {"wiki_root", "sha256"}
                or not is_text(reference["wiki_root"])):
            raise ValueError
        DecisionChannel(evidence["channel"])
    except (ValueError, TypeError, OSError, RecursionError) as error:
        raise Problem("invalid_input", "준비 결과의 plan_ref와 실제 확인의 decision, evidence를 전달해 주세요.", 2) from error
    if evidence["response"].strip().casefold() in ("n", "no", "q", "취소"):
        raise Problem("user_cancelled", "재연결을 취소했습니다. 기존 연결과 등록 목록을 유지합니다.", 4)
    plan = reconnect.preview(root, reference["wiki_root"])
    if not plan or reference != _reference(plan):
        raise Problem("connection_changed", "이동 계획과 현재 상태가 다릅니다. --preview로 실제 위치를 확인해 주세요.", 3)
    return plan, evidence


def _confirm(plan, stream, output):
    if not stream.isatty() or not output.isatty():
        raise Problem("terminal_required", "새 위치의 터미널에서 다시 실행하거나 --prepare --json으로 확인할 계획을 받아 주세요.", 3)
    print(f"\n{_description(plan)}", file=output)
    response, agreed = confirm(stream, output, "표시한 위치로 다시 연결할까요?", default=False)
    if not agreed:
        raise Problem("user_cancelled", "재연결을 취소했습니다. 기존 연결과 등록 목록을 유지합니다.", 4)
    return {"channel": "terminal", "response": response}


def confirm_move(root, stream, output):
    plan = reconnect.preview(root)
    if not plan:
        return load_connection(root)
    evidence = _confirm(plan, stream, output)
    try:
        return reconnect.apply(root, plan, evidence=evidence)
    except Problem as error:
        if error.reason != "catalog_move_pending":
            raise
        print(str(error), file=output)
        return load_connection(root)


def run(root, args, stream, output):
    result = {"operation": "projects.reconnect", "stage": "catalog", "project_root": str(root)}
    inspect_only = (args.json and not args.apply) or args.preview
    if args.apply:
        plan, evidence = _approved(root, stream)
    else:
        plan, evidence = reconnect.preview(root, args.wiki, inspect_only=inspect_only), None
        if not plan and args.wiki is not None:
            raise Problem("project_not_moved", "프로젝트 위치가 그대로입니다. WIKI만 변경하려면 oneploom connect를 사용해 주세요.", 3)
    if inspect_only:
        if plan:
            result.update(previous_root=str(plan.previous), previous_wiki=str(plan.previous_wiki),
                          wiki_root=str(plan.wiki), status="prepared" if args.prepare else "preview",
                          message=_description(plan))
            if args.prepare:
                result["plan_ref"] = _reference(plan)
            return result
        connected = load_connection(root)
        return result | {"status": "ready", "wiki_root": str(connected.wiki_root),
                         "message": "현재 위치에 연결되어 있습니다. 목록은 projects list로 확인해 주세요."}
    if plan and not args.apply:
        evidence = _confirm(plan, stream, output)
    connected = reconnect.apply(root, plan, evidence=evidence)
    return result | {"status": "ready", "wiki_root": str(connected.wiki_root),
                     "message": f"현재 위치에서 연결을 확인했습니다.\n  프로젝트: {root}\n  WIKI: {connected.wiki_root}"}
