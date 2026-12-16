"""현재 문서의 변경안을 보여 주고 실제 사용자 확인이 있는 범위만 저장한다."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import os
from pathlib import PureWindowsPath
import sys

from ..errors import Problem
from ..installation.edit_records import EditPhase
from ..installation.editing import apply_file_edit, finish_interrupted_edit
from ..installation.wiki_edits import InterruptedRegistration, approve_amendment, document_history
from ..platforms.windows.files import observe_stream, protected_file, protected_root
from ..platforms.windows.ownership import analysis_ownership, directory_ownership
from ..projects.config import parse_json
from ..wiki.amendments import propose, requirement_target
from ..wiki.documents import check_document_target
from ..wiki.impact import followup
from ..wiki.mapping import Role, registered_entries
from ..wiki.registration import (FIRST_DOCUMENT, HEADING, MAP_PATH, REFERENCE, REQUIREMENTS_PATH,
                                 binding, check_first_document, registered_content)
from ..wiki.requirements import SourceRole
from ..wiki.screening import MAX_INPUT_BYTES
from ..wiki.selection import document_choices
from ..wiki.sources import SourceStatus
from .prompts import confirm
from .requirements import PREVIEW_LIMIT, print_source_checks, print_uncited


def _changed():
    return Problem("draft_changed", "문서, 검토 의견 또는 연결이 바뀌었습니다. --draft 번호로 현재 "
                   "변경안을 다시 확인하세요. 이전 허가를 사용하지 않았습니다.", 3)


def _visible_checks(checks):
    return sorted(checks, key=lambda check: check["role"] != SourceRole.UNRESOLVED)[:PREVIEW_LIMIT]


def _display_review(review, record):
    checks = review["source_checks"]
    uncited = review["uncited_sources"]
    if checks:
        print("원래 분석에서 연결한 근거입니다. 검사 코드가 있어도 실행 결과는 별도로 확인하세요.")
        print_source_checks(_visible_checks(checks))
    for link in review["conflict_links"]:
        print(f"  {link['item']}번과 인용 위치가 겹치는 충돌 항목:", *link["conflicts"])
    if review["unresolved_items"]:
        print("답변 후에도 미해결 조건이 있어 저장하지 않는 항목:", *review["unresolved_items"])
    if uncited:
        print(f"원래 범위에서 인용되지 않은 구간 {len(uncited)}개")
        print_uncited(uncited[:PREVIEW_LIMIT])
    if max(len(checks), len(uncited)) > PREVIEW_LIMIT:
        print(f"근거와 미인용 구간은 각각 {PREVIEW_LIMIT}개까지 표시했습니다. "
              f"전체 목록 확인 · oneploom reconstruct --review {record}")
    if review["conflict_links"] or uncited:
        print(f"근거 확인과 의견 보완 · oneploom reconstruct --review {record} --edit")


def display_changes(plan):
    print(f"대상 WIKI 문서: {plan['path']} · {plan['section'] or '문서 본문'}")
    if registration := plan.get("registration"):
        action = "생성" if registration["action"] == "create" else "기존 항목 유지 후 연결 추가"
        print(f"새 문서 제목 · {plan['heading']}")
        print(f"{MAP_PATH} · {action} · common / requirements → wiki/{REQUIREMENTS_PATH}")
        if plan.get("continue_registration"):
            print("이미 승인한 범위에서 저장을 확인하지 못한 파일만 이어갑니다.")
    if plan.get("record_only"):
        print("확인한 파일은 승인한 완성본입니다." if plan["record_only"] == EditPhase.APPLIED else
              "확인한 파일은 복원된 원문입니다.")
        print("파일을 다시 쓰지 않고 확인 결과만 기록합니다.")
        return
    if plan.get("retry_write"):
        print("중단된 저장의 원문을 확인했습니다. 같은 작업에서 저장을 이어갑니다.")
    if plan.get("citation_basis") == "before_application":
        print("원래 후보의 인용은 이 작업의 첫 저장 전 원문 기준입니다.")
    for item in (*plan["replacements"], *plan["additions"]):
        if "before" in item:
            print(f"  {item['item']}. 변경 전 · {item['before']}")
            print(f"     변경 후 · {item['markdown']}")
        else:
            print(f"  {item['item']}. 추가 · {item['markdown']}")
        if item["original"]:
            original = item["original"]
            refs = ", ".join(f"{r['root']}/{r['path']}:{r['line']}" for r in original["evidence"])
            print(f"     원래 후보 · {original['statement']} ({refs})")
    _display_review(plan["review"], plan["record"])
    if plan["compare"]:
        print("기존 저장 내용과 다시 비교해야 하는 항목:", *plan["compare"])
        print(f"기존 기준을 정정하려면 oneploom reconstruct --review {plan['record']} --edit에서 원문 번호 뒤에 교체할 문장 전체를 적으세요. "
              "지정한 문장을 확인할 수 없거나 이미 반영한 답이 바뀌었으면 현재 문서와 대조하세요.")
    if plan["held"]:
        print("미검토·보류 또는 근거 대조가 남은 항목:", *plan["held"])


def approval(plan, args, *, display=display_changes):
    continuing = plan.get("continue_registration") or plan.get("continue_batch")
    if not args.json:
        if continuing:
            return None
        if not sys.stdin.isatty():
            raise Problem("confirmation_required", "터미널에서 변경안을 확인하거나 --json --input -로 "
                          "명시적으로 승인한 변경안을 전달하세요.", 3)
        display(plan)
        question = "확인 결과를 기록할까요?" if plan.get("record_only") else "표시된 요구사항 변경만 반영할까요?"
        if plan.get("registration"):
            question = "표시된 새 문서와 위치표 연결을 함께 반영할까요?"
        if plan["stage"] == "document_draft":
            question = "표시한 문서 변경과 필요한 위치 연결을 함께 반영할까요?"
        response, yes = confirm(sys.stdin, sys.stdout, question, default=False)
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
        if continuing and request == {"decision": "continue", "plan_ref": plan["plan_ref"]}:
            return None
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


@dataclass(frozen=True)
class DraftFile:
    detail: dict
    content: bytes = field(repr=False)

    @classmethod
    def prepare(cls, role, path, before, content):
        return cls({"role": role.value, "path": path, "before": asdict(before) if before else None,
                    "after_sha256": sha256(content).hexdigest(), "after_size": len(content)}, content)


def read_current(wiki, name, inputs):
    path = wiki / name
    checked = next((f for f in inputs.checks.files if f.entry.root == "wiki"
                    and PureWindowsPath(f.entry.path) == PureWindowsPath(name)), None)
    if not checked or not checked.observation:
        raise _changed()
    with protected_file(path, read_shared=True) as stream:
        if os.fstat(stream.fileno()).st_size != checked.observation.size:
            raise _changed()
        before, current = observe_stream(stream, path, read_content=True)
    if before != checked.observation:
        raise _changed()
    return before, current


def _target(store, wiki, inputs, task, histories, registration):
    has_map = any(e.root == "wiki" and e.path.casefold() == MAP_PATH for e in inputs.inventory.entries)
    # 첫 등록의 결과 기록만 끊겼다면 방금 쓴 위치표를 기존 문서의 근거로 재해석하지 않는다.
    choices = None if registration else inputs.choices
    if has_map and not registration:
        choices = choices or document_choices(wiki, inputs.inventory, ())
    if choices and any(r.role == Role.REQUIREMENTS for doc in choices.documents for r in doc.references):
        doc, ref = requirement_target(choices, task.scope)
        check_document_target(store.root, wiki, doc.path, ref.role)
        before, current = read_current(wiki, doc.path, inputs)
        return doc, ref, before, current, None
    if histories and not registration:
        raise _changed()
    check_document_target(store.root, wiki, REQUIREMENTS_PATH, REFERENCE.role)
    check_first_document(store.root, wiki, inputs.inventory, task.scope, resuming=bool(registration))
    before, body = read_current(wiki, MAP_PATH, inputs) if has_map else (None, None)
    if registration:
        before, body = registration.index_before(before, body)
    index = DraftFile.prepare(Role.INDEX, MAP_PATH, before, registered_content(body))
    return FIRST_DOCUMENT, REFERENCE, None, HEADING.encode(), index


def change_request(store, wiki, inputs, task):
    return {"target": {"project_id": store.project_id, "project_root": str(store.root), "wiki_root": str(wiki),
                       "wiki_identity": inputs.inventory.wiki_identity, "connection_revision": store.revision},
            "request": {"operation": "wiki.reconstruct", "analysis_id": task.record.id,
                        "analysis_ref": task.record.input_ref, "review_ref": task.reference}}


def requirement_change(task, result, sources, doc, ref, before, current, previous):
    draft = propose(result, doc, ref, current, previous.answers if previous else {}, sources=sources)
    request = {"section": ref.section, "scope": ref.scope,
               "answers": {str(item["item"]): item["fingerprint"] for item in draft.changes}}
    document = DraftFile.prepare(ref.role, doc.path, before, draft.content)
    changes = [{k: v for k, v in item.items() if k not in ("fingerprint", "replaces")} for item in draft.changes]
    plan = {"operation": "wiki.reconstruct", "stage": "requirement_draft", "status": "needs_input",
            "record": task.record.id, "path": doc.path, "section": ref.section, "scope": ref.scope,
            "additions": [item for item in changes if "before" not in item],
            "replacements": [item for item in changes if "before" in item],
            "held": draft.held, "compare": draft.compared, "reused": draft.reused, "remaining": task.remaining,
            "review": draft.review(result),
            "message": "변경안을 확인한 후 같은 --draft 번호에 --apply를 붙이세요. 아직 저장하지 않았습니다."}
    saved = set(map(int, previous.answers)).intersection(draft.reused) if previous else set()
    return plan, document, request, saved


def _prepare(connection, store, inputs, task, result, histories, registration):
    wiki = connection.wiki_root
    doc, ref, before, current, index = _target(store, wiki, inputs, task, histories, registration)
    previous = histories.get(PureWindowsPath(doc.path)) if not index else None
    plan, document, request, saved = requirement_change(
        task, result, inputs.materials.sources, doc, ref, before, current, previous)
    change = change_request(store, wiki, inputs, task)
    change["request"].update(request)
    if histories and not registration:
        plan["citation_basis"] = "before_application"
    if request["answers"]:
        fingerprint = [change, document.detail]
        if index:
            change["request"]["registration"] = binding()
            fingerprint.append(index.detail)
            plan["heading"] = HEADING.strip()
            plan["registration"] = {"path": MAP_PATH, "entry": binding(),
                                    "action": "modify" if index.detail["before"] else "create"}
        plan["plan_ref"] = sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()
    return plan, document, change, index, saved


def _record_outcome(plan, outcome, message):
    if outcome["cleanup"] != "complete":
        message += " 작업용 사본 정리가 남았습니다. 보존한 원본과 작업 기록을 직접 지우지 마세요."
    plan.update(status=outcome["status"], cleanup=outcome["cleanup"], message=message)


def check_interruption(args, store, task, interrupted, choices):
    """현재 선택에서 확인 가능한 파일만 대조한다. 원문이 그대로면 일반 변경안 검사를 계속한다."""
    doc, ref = requirement_target(choices, task.scope)
    request = interrupted.request
    if (request.get("review_ref") != task.reference or request.get("section") != ref.section
            or request.get("scope") != ref.scope or interrupted.intent["role"] != ref.role
            or PureWindowsPath(interrupted.intent["path"]) != PureWindowsPath(doc.path)):
        raise _changed()
    outcome = interrupted.inspect()
    if outcome is None:
        return None
    key = [interrupted.journal.attempt_id, interrupted.intent, interrupted.request, outcome]
    plan = {"operation": "wiki.reconstruct", "stage": "requirement_draft", "status": "needs_input",
            "record": task.record.id, "path": doc.path, "section": ref.section,
            "remaining": task.remaining, "record_only": outcome.value,
            "plan_ref": sha256(json.dumps(key, sort_keys=True).encode()).hexdigest(),
            "message": f"파일을 다시 쓰지 않습니다. --draft {task.record.id} --apply로 확인 결과만 기록하세요."}
    if not args.apply:
        return plan, 0
    approval(plan, args)
    with analysis_ownership(task.record.source_ref):
        if store.load(task.record)["feedback"].reference != task.reference:
            raise _changed()
        result = finish_interrupted_edit(interrupted.journal, outcome)
    message = ("문서에 이미 저장된 내용을 확인하고 완료 기록만 복구했습니다." if outcome == EditPhase.APPLIED else
               f"수정 전 원문으로 복원된 것을 확인했습니다. --draft {task.record.id}로 변경안을 다시 확인하세요.")
    _record_outcome(plan, result, message)
    return plan, 0


def _check_registration(wiki, inputs):
    allowed = {PureWindowsPath(e.path) for e in inputs.inventory.entries
               if e.root == "wiki" and e.status == SourceStatus.AVAILABLE}
    entries, _ = registered_entries(wiki, allowed_maps=allowed | {PureWindowsPath(MAP_PATH)})
    if not any(e.root == "wiki" and e.role == REFERENCE.role and e.scope == REFERENCE.scope
               and e.path == REQUIREMENTS_PATH and not e.section and e.source == MAP_PATH for e in entries):
        raise _changed()


@contextmanager
def approved_workspace(root, wiki, task):
    """사용자 승인 뒤에만 두 루트를 다시 열고, 원문 대조부터 저장 확인까지 보호한다."""
    with protected_root(root), protected_root(wiki):
        with analysis_ownership(task.record.source_ref), directory_ownership(root), directory_ownership(wiki):
            yield


def run(connection, args, store, inputs, task, result, histories, interrupted):
    root, wiki = store.root, connection.wiki_root
    registration = interrupted if isinstance(interrupted, InterruptedRegistration) else None
    with protected_root(root), protected_root(wiki):
        plan, document, change, index, saved = _prepare(connection, store, inputs, task, result, histories, registration)
    if interrupted:
        edit = registration.document if registration else interrupted
        if "plan_ref" not in plan or not edit.matches(change["request"], document.detail):
            raise _changed()
        if registration:
            if not index or not registration.index.matches(change["request"], index.detail):
                raise _changed()
            plan["continue_registration"] = True
            plan["message"] = f"이미 승인한 저장을 --draft {task.record.id} --apply로 이어가세요."
        else:
            plan["retry_write"] = True
    if "plan_ref" not in plan:
        if args.apply and args.input:
            raise _changed()
        plan.update(status="unchanged", message="지금 반영할 변경이 없습니다. 기존 문서와 의견을 유지했습니다.")
    elif args.apply:
        evidence = approval(plan, args)
        with approved_workspace(root, wiki, task):
            inputs.check_current(root, connection, task.scope.features)
            if index:
                check_first_document(root, wiki, inputs.inventory, task.scope, resuming=bool(registration))
            if interrupted:
                if (document_history(store, task.record, draft=True)[1] != interrupted
                        or store.load(task.record)["feedback"].reference != task.reference):
                    raise _changed()
                journals = ((registration.document.journal, registration.index.journal)
                            if registration else (interrupted.journal,))
            else:
                journals = approve_amendment(store, change, document.detail, evidence,
                                             index=index.detail if index else None)
            outcomes = []
            if not registration or not registration.saved:
                outcomes.append(apply_file_edit(journals[0], document.content))
            if index:
                outcomes.append(apply_file_edit(journals[1], index.content))
                _check_registration(wiki, inputs)
            outcome = next((item for item in outcomes if item["cleanup"] != "complete"), outcomes[-1])
        message = ("새 요구사항과 위치표 연결을 저장하고 다시 확인했습니다." if index else
                   "승인한 요구사항을 문서에 반영하고 다시 읽어 확인했습니다.")
        _record_outcome(plan, outcome, message + " 전체 복원 완료는 별도입니다.")

    # 이전에 반영한 답은 지금도 같은 경우에만, 새 답은 쓰기 결과를 확인한 뒤에만 포함한다.
    if plan["status"] == EditPhase.APPLIED:
        saved.update(int(key) for key in change["request"]["answers"])
    if saved:
        ref = {"scope": plan["scope"], "role": Role.REQUIREMENTS, "section": plan["section"]}
        plan["followup"] = followup(result, saved, inputs.materials.sources, plan["path"], ref)
    return plan, 0


def _display_followup(plan):
    linked = plan["followup"]
    documents = linked["documents"]
    tests = linked["verification"]
    if not (documents or tests):
        return
    print("저장한 요구와 연결된 근거 · 저장 전 원문 기준입니다. 다른 문서를 갱신하거나 검사를 실행하지 않았습니다.")
    for doc in documents[:PREVIEW_LIMIT]:
        sections = ", ".join(dict.fromkeys(r["section"] for r in doc["references"] if r["section"]))
        location = f"wiki/{doc['path']}:{doc['line']}"
        if sections:
            location += f" · {sections}"
        print(f"  항목 {', '.join(map(str, doc['items']))} · {location}")
    if tests:
        shown = [] if plan.get("continue_registration") else _visible_checks(plan["review"]["source_checks"])
        # 같은 검사가 보류 항목에도 연결되면 표시할 항목 번호는 달라도 이미 보여 준 근거다.
        missing = [check for check in tests if not any(
            check["evidence"] == old["evidence"] and check["role"] == old["role"]
            and check["reason"] == old["reason"] and set(check["related"]).issubset(old["related"])
            for old in shown)]
        print_source_checks(missing[:PREVIEW_LIMIT])
    if max(len(documents), len(tests)) > PREVIEW_LIMIT:
        print(f"연결 전체 보기 · oneploom reconstruct --draft {plan['record']} --json")
    print("변경한 기준과 맞는지 대조할 위치입니다. 현재 자료로 새 분석이 필요할 때만 "
          "원래 범위의 --requirements를 사용하세요. 토큰이 듭니다.")


def display(plan):
    if plan["status"] not in ("applied", "restored"):
        display_changes(plan)
    if plan.get("followup") and plan["status"] != "restored":
        _display_followup(plan)
    if plan.get("record_only") and plan["status"] == EditPhase.APPLIED:
        print(f"저장한 요구의 관련 근거 확인 · oneploom reconstruct --draft {plan['record']}")
    if plan["remaining"]:
        print(f"남은 항목과 세부 질문에 답하려면 oneploom reconstruct --resume {plan['record']} 명령을 사용하세요.")
