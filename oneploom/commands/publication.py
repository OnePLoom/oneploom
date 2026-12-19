"""Codex의 최종 원고를 미리 보고 승인한 WIKI 구간에만 기록한다."""

from dataclasses import replace
from difflib import unified_diff
import io
from pathlib import PureWindowsPath
import sys

from ..codex.runtime import prepare_launch, run_launch
from ..errors import Problem
from ..harness.activity import using_harness
from ..installation.wiki_edits import BatchSource
from ..projects.config import parse_json
from ..wiki import manuscript
from ..wiki.documents import check_document_target
from ..wiki.features import valid_name
from ..wiki.mapping import Role
from ..wiki.registration import (FEATURE_DETAILS, MAP_CHANGE, MAP_PATH, binding, check_first_document,
                                 feature_requirement, registered_content)
from ..wiki.resumption import review_changed
from ..wiki.screening import MAX_INPUT_BYTES, check_content
from ..wiki.sections import check_sections, selected_excerpts
from ..wiki.selection import DocumentChoice, Reference
from ..wiki.sources import check_wiki_destinations
from . import drafts
from .prompts import confirm


def _blocked():
    return Problem("manuscript_target", "선택한 WIKI 경로나 절에만 저장할 수 있습니다. "
                   "--choices로 기존 위치를 확인하고 Codex에서 변경안을 고쳐 주세요. 파일은 그대로입니다.", 3)


def _destination(page, sources, scope, full):
    number, role, name = page["source"], Role(page["role"]), page["scope"]
    if not full and role != Role.REQUIREMENTS:
        raise _blocked()
    if number:
        if not 1 <= number <= len(sources) or page["parent"]:
            raise _blocked()
        source = sources[number - 1]
        if (source["root"] != "wiki" or source["source"] != number
                or not any(r["scope"] == name and r["role"] == role for r in source["references"])
                or scope.features and name not in scope.features):
            raise _blocked()
        return source["path"], None
    if scope.documents or scope.features and name not in scope.features:
        raise _blocked()
    if name == "common" and not page["parent"]:
        link = binding() if role == Role.REQUIREMENTS else {
            "role": role.value, "scope": name, "root": "wiki", "path": manuscript.COMMON_FILES[role]}
    elif name != "common" and role == Role.REQUIREMENTS and not scope.features and full:
        link = feature_requirement(name, page["parent"])
    elif name in scope.features and role != Role.REQUIREMENTS and valid_name(name) and not page["parent"]:
        locations = manuscript.destinations(sources, {"features": [name], "documents": []}, full)
        path = locations.get(name, {}).get(role)
        if not path:
            raise _blocked()
        link = {"role": role.value, "scope": name, "root": "wiki", "path": path}
    else:
        raise _blocked()
    return link["path"], link


def _replace_sections(current, document, pages, sources):
    """구간 시작 줄은 허용 목록에서만 가져온다. 선택하지 않은 원문과 BOM을 보존한다."""
    checked = check_sections(document, current)
    original = [s for s in sources if s["root"] == "wiki"
                and PureWindowsPath(s["path"]) == PureWindowsPath(document.path)]
    excerpts = [part for part in selected_excerpts(current, document, checked) if part.text.strip()]
    if len(original) != len(excerpts):
        raise _blocked()
    allowed = {}
    for source, part in zip(original, excerpts, strict=True):
        if {(ref.scope, ref.role, ref.section) for ref in part.references} != {
                (ref["scope"], ref["role"], ref["section"]) for ref in source["references"]}:
            raise _blocked()
        allowed[source["source"]] = part
    text = current.decode("utf-8-sig")
    lines = list(io.StringIO(text, newline=""))
    changes = {}
    for page in pages:
        part = allowed.get(page["source"])
        if not part or part.first in changes:
            raise _blocked()
        start = part.first
        end = start - 1 + len(list(io.StringIO(part.text, newline="")))
        body = page["markdown"]
        if end < len(lines) and not body.endswith(("\r", "\n")):
            raise _blocked()
        changes[start] = (end, body)
    for start, (end, body) in sorted(changes.items(), reverse=True):
        lines[start - 1:end] = [body]
    updated = "".join(lines).encode("utf-8-sig" if current.startswith(b"\xef\xbb\xbf") else "utf-8")
    after = check_sections(document, updated)
    if after and (after.finding or [s.references for s in after.spans] != [s.references for s in checked.spans]):
        raise _blocked()
    return updated


def prepare(preview, result, map_source):
    task, inputs = preview.task, preview.inputs
    sources = inputs.materials.sources
    manuscript.validate(result["manuscript"], manuscript.MANUSCRIPT,
                        inputs.detail_sources if task.record.documents_requested else sources)
    grouped = {}
    for page in result["manuscript"]["pages"]:
        path, link = _destination(page, sources, task.scope, task.record.documents_requested)
        if page["detail_roles"] and (not link or not link.get("section") or
                                     len(set(page["detail_roles"])) != len(page["detail_roles"])):
            raise _blocked()
        check_document_target(preview.root, preview.wiki, path, page["role"])
        grouped.setdefault(path, []).append((page, link))
    detail_count = sum(any(p["role"] != Role.REQUIREMENTS for p, _ in group) for group in grouped.values())
    if task.scope.max_documents and detail_count > task.scope.max_documents:
        raise _blocked()
    plan = {"operation": "wiki.reconstruct", "stage": "document_draft", "status": "needs_input",
            "record": task.record.id, "documents": [], "remaining": task.remaining,
            "review": result["manuscript"]["review"], "questions": result["manuscript"]["questions"],
            "pending": result["manuscript"]["remaining"], "outside": result["manuscript"]["outside"]}
    documents = {PureWindowsPath(doc.path): doc for doc in preview.choices.documents}
    for n, (path, entries) in enumerate(grouped.items(), 1):
        page, link = entries[0]
        key = PureWindowsPath(path)
        history = preview.histories.get(key)
        previous = history.previous if isinstance(history, BatchSource) else history
        if link:
            if len(entries) != 1:
                raise _blocked()
            owner = (link["scope"], link["role"], link.get("section", ""), tuple(link.get("context", ())))
            if previous and owner in previous.registrations:
                before, current, _ = preview.read(path)
            else:
                if (previous or key in documents or preview.choices.unavailable
                        or key not in preview.created and (preview.wiki / path).exists()
                        or any((r.scope, r.role) == owner[:2] for d in documents.values() for r in d.references)):
                    raise _blocked()
                if link["role"] == Role.REQUIREMENTS:
                    created = preview.created | {k for k, past in preview.histories.items()
                                                 if not isinstance(past, BatchSource) and past.registrations}
                    check_first_document(preview.root, preview.wiki, inputs.inventory, task.scope,
                                         resuming=bool(created), created=created)
                before, current = None, None
                preview.links.append(link)
            body = page["markdown"].encode()
            if link.get("section"):
                extra = [{"scope": link["scope"], "root": "wiki", "path": path, "role": role,
                          "section": FEATURE_DETAILS} for role in page["detail_roles"]]
                if previous:
                    if {r[1] for r in previous.registrations if r[2] == FEATURE_DETAILS} != set(page["detail_roles"]):
                        raise _blocked()
                else:
                    preview.links.extend(extra)
                doc = DocumentChoice(path, tuple(Reference(r["scope"], Role(r["role"]), r["section"])
                                                 for r in [link, *extra]))
                if check_sections(doc, body).finding:
                    raise _blocked()
        else:
            if key not in documents or any(new for _, new in entries):
                raise _blocked()
            before, current, _ = preview.read(path)
            body = _replace_sections(current, documents[key], [p for p, _ in entries], sources)
        if check_content(body):
            raise _blocked()
        if body == current:
            continue
        preview.files[f"page-{n}"] = drafts.DraftFile.prepare(Role(page["role"]), path, before, body)
        diff = unified_diff((current or b"").decode("utf-8-sig").splitlines(), body.decode("utf-8-sig").splitlines(),
                            fromfile=path, tofile=path, n=0, lineterm="")
        plan["documents"].append({"path": path, "diff": list(diff)})
    request = preview.change["request"]
    request["document_batch"] = result["document_batch"]
    if preview.links:
        check_wiki_destinations(preview.root, preview.wiki, inputs.inventory,
                                (MAP_PATH, *(link["path"] for link in preview.links)))
        before, current = map_source(preview.wiki, inputs.inventory, preview.interrupted)
        preview.files[MAP_CHANGE] = drafts.DraftFile.prepare(
            Role.INDEX, MAP_PATH, before, registered_content(current, preview.links))
        request["registrations"] = preview.links
        plan["registration"] = {"path": MAP_PATH, "action": "modify" if before else "create", "entries": preview.links}
    if preview.files:
        plan["plan_ref"] = manuscript.fingerprint([preview.change, [f.detail for f in preview.files.values()]])
        plan["message"] = f"변경안을 확인하고 저장하려면 --draft {task.record.id} --apply를 사용하세요."
    else:
        plan.update(status="unchanged", message="저장할 변경이 없습니다. 남은 질문과 검토 결과를 확인하세요.")
    if preview.interrupted:
        preview.interrupted.resume(request, preview.files)
        plan["continue_batch"] = True
    return plan


def display(result):
    data = result.get("manuscript", result)
    print(data["review"])
    for name in ("questions", "outside", "pending" if "documents" in data else "remaining"):
        for i, text in enumerate(data[name], 1):
            label = {"questions": "확인할 질문", "outside": "범위 밖", "remaining": "남은 작업", "pending": "남은 작업"}
            print(f"  {label[name]} {i}. {text}")
    if "documents" in data:
        for page in data["documents"]:
            print("\n".join(page["diff"]))
        for link in data.get("registration", {}).get("entries", []):
            print(f"  {MAP_PATH} · {link['scope']} / {link['role']} → {link['path']}")
    else:
        print(result["security_review"])
        for candidate in result.get("decision_evidence", []):
            for item in candidate["items"]:
                print(f"  검토할 과거 변경 이유 · {item['statement']}")
        print("변경안 확인 · " + result["action"])
        number = result["record"]["id"]
        if data["questions"] or data["remaining"]:
            print(f"남은 질문은 Codex에서 $oneploom-reconstruct --resume {number} 뒤에 답을 적으세요.")
        print(f"기존 답을 바꾸려면 oneploom reconstruct --review {number} --edit를 사용하세요.")


def revise(edition, entry, scope, inputs):
    """현재 대화의 Codex가 직접 검토한 새 판본만 받는다. 다른 모델을 부르지 않는다."""
    try:
        if sys.stdin.isatty():
            raise ValueError
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError
        data = parse_json(raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw)
        if not isinstance(data, dict) or data.keys() != {"review_ref", "manuscript"}:
            raise ValueError
        if data["review_ref"] != edition.reference:
            raise review_changed()
        changed = data["manuscript"]
        manuscript.validate(changed, manuscript.MANUSCRIPT,
                            inputs.detail_sources if entry.documents_requested else inputs.materials.sources)
        for page in changed["pages"]:
            _destination(page, inputs.materials.sources, scope, entry.documents_requested)
    except (ValueError, TypeError, RecursionError) as error:
        raise manuscript.invalid() from error
    return replace(edition, revision=edition.revision + 1, manuscript=changed)


def terminal(result, entry, root, connection, args):
    """사용자 답을 명령행으로 받거나 다른 분석에 재전송하지 않는다."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Problem("terminal_required", "직접 연 터미널에서 답변하거나 Codex 대화에서 재개하세요.", 3)
    display(result)
    number = entry.id
    print(f"현재 프로젝트의 새 Codex 대화에서 기록 {number}의 원고와 질문을 읽고 답변합니다. "
          "일반 대화의 모델·권한과 사용량이 적용됩니다. 별도 분석이나 문서 저장은 시작하지 않습니다.")
    if not confirm(sys.stdin, sys.stdout, "Codex에서 이 기록을 열까요?", default=False)[1]:
        return {"operation": "wiki.reconstruct", "stage": "conversation", "status": "cancelled",
                "message": "대화를 열지 않았습니다. 검토 기록은 그대로입니다."}, 4
    mode = "--resume" if args.resume else "--review"
    prompt = (f"$oneploom-reconstruct {mode} {number} 이 기록의 원고와 남은 질문을 보여 주세요. "
              "사용자의 답변을 기다리세요. 새 분석이나 파일 저장은 시작하지 마세요.")
    with using_harness(root):
        launch = prepare_launch(root, connection, operation="start")
        code = run_launch(replace(launch, command=(*launch.command, prompt)))
    return {"operation": "wiki.reconstruct", "stage": "conversation", "status": "closed",
            "message": f"Codex 대화가 닫혔습니다. 변경 결과는 --review {number}에서 확인하세요."}, code
