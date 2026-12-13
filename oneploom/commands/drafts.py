"""현재 문서에 추가할 내용만 보여 주고 실제 사용자 확인이 있는 범위만 저장한다."""

from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import PureWindowsPath
import sys

from ..errors import Problem
from ..installation.editing import apply_file_edit
from ..installation.wiki_edits import approve_amendment
from ..platforms.windows.files import observe_stream, protected_file, protected_root
from ..platforms.windows.ownership import analysis_ownership, directory_ownership
from ..projects.config import parse_json
from ..wiki.amendments import propose, requirement_target
from ..wiki.documents import check_document_target
from ..wiki.screening import MAX_INPUT_BYTES
from ..wiki.selection import document_choices
from .prompts import confirm


def _changed():
    return Problem("draft_changed", "문서, 검토 의견 또는 연결이 바뀌었습니다. --draft 번호로 현재 "
                   "변경안을 다시 확인하세요. 이전 허가를 사용하지 않았습니다.", 3)


def _display(plan):
    print(f"대상 WIKI 문서: {plan['path']} · {plan['section'] or '문서 본문'}")
    if plan.get("citation_basis") == "before_application":
        print("원래 후보의 인용은 이 작업의 첫 저장 전 원문 기준입니다.")
    if plan["additions"]:
        print("기존 본문은 유지합니다. 다음 기대 동작만 추가합니다.")
    for item in plan["additions"]:
        print(f"  {item['item']}. {item['markdown']}")
        if item["original"]:
            original = item["original"]
            refs = ", ".join(f"{r['root']}/{r['path']}:{r['line']}" for r in original["evidence"])
            print(f"     원래 후보 · {original['statement']} ({refs})")
    if plan["compare"]:
        print("기존 저장 내용과 다시 비교해야 하는 항목:", *plan["compare"])
    if plan["held"]:
        print("미검토·보류 또는 근거 대조가 남은 항목:", *plan["held"])


def _approval(plan, args):
    if not args.json:
        if not sys.stdin.isatty():
            raise Problem("confirmation_required", "터미널에서 변경안을 확인하거나 --json --input -로 "
                          "명시적으로 승인한 변경안을 전달하세요.", 3)
        _display(plan)
        response, yes = confirm(sys.stdin, sys.stdout, "표시된 요구사항만 문서에 추가할까요?", default=False)
        if not yes:
            raise Problem("user_cancelled", "문서 반영을 취소했습니다. 기존 문서와 검토 의견은 그대로입니다.", 4)
        return {"channel": "terminal", "response": response, "input_ref": plan["plan_ref"]}
    try:
        if sys.stdin.isatty():
            raise ValueError
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_INPUT_BYTES + 1)
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        if len(text.encode()) > MAX_INPUT_BYTES:
            raise ValueError
        request = parse_json(text)
        if (not isinstance(request, dict) or set(request) != {"plan_ref", "decision", "evidence"}
                or request["decision"] != "approved" or not isinstance(request["evidence"], dict)
                or set(request["evidence"]) != {"channel", "response"}
                or request["evidence"]["channel"] != "agent"
                or request["evidence"]["response"] not in ("y", "Y")):
            raise ValueError
    except (ValueError, RecursionError, UnicodeError) as error:
        raise Problem("invalid_document_approval", "확인한 plan_ref, 승인 결정과 명시적 동의를 나타내는 y가 필요합니다. "
                      "문서를 변경하지 않았습니다.", 2) from error
    if request["plan_ref"] != plan["plan_ref"]:
        raise _changed()
    return {**request["evidence"], "input_ref": plan["plan_ref"]}


def _prepare(connection, store, inputs, task, result, histories):
    wiki = connection.wiki_root
    choices = inputs.choices or document_choices(wiki, inputs.inventory, ())
    doc, ref = requirement_target(choices, task.scope)
    path = wiki / doc.path
    check_document_target(store.root, wiki, doc.path, ref.role)
    checked = next((f for f in inputs.checks.files if f.entry.root == "wiki" and f.entry.path == doc.path), None)
    if not checked or not checked.observation:
        raise _changed()
    with protected_file(path, read_shared=True) as stream:
        if os.fstat(stream.fileno()).st_size != checked.observation.size:
            raise _changed()
        before, current = observe_stream(stream, path, read_content=True)
    if before != checked.observation:
        raise _changed()
    previous = histories.get(PureWindowsPath(doc.path))
    draft = propose(result, doc, ref, current, previous.answers if previous else {})
    target = {"project_id": store.project_id, "project_root": str(store.root), "wiki_root": str(wiki),
              "wiki_identity": inputs.inventory.wiki_identity}
    request = {"operation": "wiki.reconstruct", "analysis_id": task.record.id, "analysis_ref": task.record.input_ref,
               "review_ref": task.reference, "section": ref.section, "scope": ref.scope,
               "answers": {str(item["item"]): item["fingerprint"] for item in draft.additions}}
    detail = {"role": ref.role.value, "path": doc.path, "before": asdict(before),
              "after_sha256": sha256(draft.content).hexdigest(), "after_size": len(draft.content)}
    change = {"target": target, "request": request}
    plan_ref = sha256(json.dumps([change, detail], sort_keys=True).encode()).hexdigest()
    plan = {"operation": "wiki.reconstruct", "stage": "requirement_draft", "status": "needs_input",
            "record": task.record.id, "path": doc.path, "section": ref.section, "scope": ref.scope,
            "additions": [{k: v for k, v in item.items() if k != "fingerprint"} for item in draft.additions],
            "held": draft.held, "compare": draft.compared, "reused": draft.reused, "remaining": task.remaining,
            "message": "변경안을 확인한 후 같은 --draft 번호에 --apply를 붙이세요. 아직 저장하지 않았습니다."}
    if histories:
        plan["citation_basis"] = "before_application"
    if draft.additions:
        plan["plan_ref"] = plan_ref
    return plan, draft.content, change, detail, choices


def run(connection, args, store, inputs, task, result, histories):
    root, wiki = store.root, connection.wiki_root
    with protected_root(root), protected_root(wiki):
        plan, content, change, detail, choices = _prepare(connection, store, inputs, task, result, histories)
    if not plan["additions"]:
        if args.apply and args.input:
            raise _changed()
        plan.update(status="unchanged", message="지금 추가할 문장이 없습니다. 기존 문서와 의견을 유지했습니다.")
        return plan, 0
    if not args.apply:
        return plan, 0
    evidence = _approval(plan, args)
    with analysis_ownership(task.record.source_ref), directory_ownership(root), directory_ownership(wiki):
        inputs.check_current(root, connection, task.scope.features)
        if not inputs.choices and document_choices(wiki, inputs.inventory, ()) != choices:
            raise _changed()
        journal = approve_amendment(store, change, detail, evidence)
        outcome = apply_file_edit(journal, content)
    plan.update(status="applied", cleanup=outcome["cleanup"],
                message="승인한 요구사항을 문서에 추가하고 다시 읽어 확인했습니다. 전체 복원 완료는 별도입니다.")
    if outcome["cleanup"] != "complete":
        plan["message"] += " 작업용 사본 정리가 남았습니다. 보존한 원본과 작업 기록을 직접 지우지 마세요."
    return plan, 0


def display(plan):
    if plan["status"] != "applied":
        _display(plan)
    if plan["remaining"]:
        print(f"보류한 질문은 oneploom reconstruct --resume {plan['record']} 명령으로 확인하세요.")
