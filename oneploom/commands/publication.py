"""Codex의 최종 원고를 미리 보고 승인한 WIKI 구간에만 기록한다."""

from dataclasses import replace
from difflib import SequenceMatcher
import io
import json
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
from .reconstruction_plan import print_withheld


# 셸이 원고를 ASCII로 변환해도 JSON은 유효할 수 있다. 같은 입력으로 돌아오는 참조에만 표시한다.
REVIEW_MARK = "✓"


def _blocked():
    return Problem("manuscript_target", "선택한 WIKI 경로나 절에만 저장할 수 있습니다. "
                   "--choices로 기존 위치를 확인하고 Codex에서 변경안을 고쳐 주세요. 파일은 그대로입니다.", 3)


def editable_reference(ref, features, full):
    return ((ref["role"] in manuscript.ROLES if full else ref["role"] == Role.REQUIREMENTS)
            and (not features or ref["scope"] in features))


def mark_read_only(documents, features, full):
    """표시용 복사본에만 저장과 같은 기준을 적용한다. 원문과 검토 기록의 식별값은 유지한다."""
    for document in documents:
        if document.get("references"):
            document["references"] = [ref if editable_reference(ref, features, full) else dict(ref, read_only=True)
                                      for ref in document["references"]]


def review_context(result, sources, scope, full):
    """변경 예정인 본문과 함께 읽어야 할 기존 절을 같은 검토 기록에서 보여 준다."""
    pages = result["manuscript"]["pages"]
    proposed = {page["source"]: page["markdown"] for page in pages if page["source"]}
    created = {(page["scope"], page["role"]) for page in pages if not page["source"]}
    unchanged = []
    changes = []
    for source in sources:
        if source["root"] != "wiki" or not source["references"]:
            continue
        if not source["source"] and any((ref["scope"], ref["role"]) in created for ref in source["references"]):
            continue
        if source["source"] in proposed:
            edit = source["first"] - 1, source["text"], proposed[source["source"]]
            changes.append({"path": source["path"], "diff": _section_diff(source["path"], [edit])})
            continue
        unchanged.append({"source": source["source"], "path": source["path"], "first": source["first"],
                          "references": source["references"], "markdown": source["text"]})
    mark_read_only(unchanged, scope.features, full)
    return {"unchanged_wiki": unchanged, "removed_lines": removed_lines(changes), **result}


def _deletions(diff):
    return [s[1:] for s in diff[2:] if s.startswith("-")]


def removed_lines(documents):
    """검토 중인 절과 최종 저장 차이에서 원문 쪽 줄만 모은다."""
    removed = {}
    for document in documents:
        if lines := _deletions(document["diff"]):
            removed.setdefault(document["path"], []).extend(lines)
    return removed


def _page_target(page):
    return page["source"] or (page["scope"], page["parent"], page["role"])


def previous_removed_lines(before, after):
    """아직 파일에 없는 답도 검토하도록 같은 대상의 직전 본문과 대조한다."""
    previous = {_page_target(page): page["markdown"] for page in before}
    removed = {}
    for number, page in enumerate(after, 1):
        original = previous.get(_page_target(page))
        if original is None or original == page["markdown"]:
            continue
        diff = _section_diff(str(number), [(0, original, page["markdown"])])
        if lines := _deletions(diff):
            removed[str(number)] = lines
    return removed


def _destination(page, sources, scope, full):
    number, role, name = page["source"], Role(page["role"]), page["scope"]
    if not editable_reference(page, scope.features, full):
        raise _blocked()
    if number:
        if not 1 <= number <= len(sources) or page["parent"]:
            raise _blocked()
        source = sources[number - 1]
        if (source["root"] != "wiki" or source["source"] != number
                or not any(r["scope"] == name and r["role"] == role for r in source["references"])):
            raise _blocked()
        return source["path"], None
    if scope.documents:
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


def _visible_lines(text):
    """미리보기에는 줄 끝 기호를 표시하지 않는다. 이 차이만으로는 파일도 바꾸지 않는다."""
    return [line.removesuffix("\n") for line in io.StringIO(text, newline=None)]


def _section_diff(path, edits):
    """허용한 절 안에서만 줄을 맞춘다. 절 사이로 문장을 옮겨도 중간 원문은 비교에 쓰지 않는다."""
    def span(offset, count):
        # Unified diff에서 빈 구간은 그 직전 줄을 가리킨다.
        if count == 0:
            return f"{offset},0"
        return str(offset + 1) if count == 1 else f"{offset + 1},{count}"

    diff = [f"--- {path}", f"+++ {path}"]
    shift = 0
    for offset, original, edited in edits:
        before, after = _visible_lines(original), _visible_lines(edited)
        for kind, i, end_i, j, end_j in SequenceMatcher(None, before, after).get_opcodes():
            if kind == "equal":
                continue
            old = span(offset + i, end_i - i)
            new = span(offset + shift + j, end_j - j)
            diff.append(f"@@ -{old} +{new} @@")
            diff.extend("-" + line for line in before[i:end_i])
            diff.extend("+" + line for line in after[j:end_j])
        shift += len(after) - len(before)
    return diff


def _replace_sections(current, document, pages, sources, record):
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
    deltas = {}
    detail_changed = False
    for page in pages:
        part = allowed.get(page["source"])
        if not part or part.first in changes:
            raise _blocked()
        start = part.first
        body = page["markdown"]
        before, after = _visible_lines(part.text), _visible_lines(body)
        end = start - 1 + len(before)
        if before == after:
            body = part.text
        elif page["role"] != Role.REQUIREMENTS:
            detail_changed = True
        if end < len(lines) and not body.endswith(("\r", "\n")):
            raise _blocked()
        changes[start] = (end, body)
        deltas[start] = len(after) - len(before)
    edits = []
    for start, (end, body) in sorted(changes.items(), reverse=True):
        edits.append((start - 1, "".join(lines[start - 1:end]), body))
        lines[start - 1:end] = [body]
    updated = "".join(lines).encode("utf-8-sig" if current.startswith(b"\xef\xbb\xbf") else "utf-8")
    if checked:
        # 허용한 줄 수 변화만 반영한다. 같은 제목이 이웃 문단까지 포함하게 되면 거부한다.
        expected = []
        shift = 0
        for span in checked.spans:
            first = span.first + shift
            shift += deltas.get(span.first, 0)
            expected.append(replace(span, first=first, last=span.last + shift))
        selected = check_sections(document, updated)
        if selected.finding or selected.spans != tuple(expected):
            raise Problem("manuscript_target", f"{document.path}에서 수정 후 선택되는 구간이 달라집니다. "
                          f"Codex에서 $oneploom-reconstruct --review {record} 뒤에 "
                          "원래 제목의 단계와 코드 블록 등 문단 경계를 확인해 달라고 요청하세요. "
                          "파일은 그대로입니다.", 3)
    return updated, list(reversed(edits)), detail_changed


def prepare(preview, result, map_source):
    task, inputs = preview.task, preview.inputs
    sources = inputs.materials.sources
    manuscript.validate(result["manuscript"],
                        inputs.detail_sources if task.record.documents_requested else sources)
    grouped = {}
    for page in result["manuscript"]["pages"]:
        path, link = _destination(page, sources, task.scope, task.record.documents_requested)
        if page["detail_roles"] and (not link or not link.get("section") or
                                     len(set(page["detail_roles"])) != len(page["detail_roles"])):
            raise _blocked()
        check_document_target(preview.root, preview.wiki, path, page["role"])
        grouped.setdefault(path, []).append((page, link))
    detail_count = 0
    plan = {"operation": "wiki.reconstruct", "stage": "document_draft", "status": "needs_input",
            "record": task.record.id, "message": (
                "먼저 삭제된 줄에서 없어지는 규칙과 이유를 확인하세요. 근거 없이 빠진 내용은 복구하고 "
                f"중복과 해결한 질문을 정리하세요. 승인 후 --draft {task.record.id} --apply로 저장하세요."),
            "documents": [], "remaining": task.remaining,
            "limitations": result["manuscript"]["limitations"], "security_review": result["security_review"],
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
            original = (current or b"").decode("utf-8-sig")
            body = page["markdown"].encode()
            if current is not None and _visible_lines(original) == _visible_lines(page["markdown"]):
                body = current
            edits = [(0, original, page["markdown"])]
            detail_changed = page["role"] != Role.REQUIREMENTS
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
                    headings = [link["section"]] + ([FEATURE_DETAILS] if extra else [])
                    titles = ", ".join(f"## {heading}" for heading in headings)
                    raise Problem("manuscript_target", f"새 기능 문서 {path}에서 필요한 절을 확인할 수 없습니다. "
                                  f"Codex에서 $oneploom-reconstruct --review {task.record.id} 뒤에 "
                                  f"이 문서의 {titles} 제목과 본문이 각각 한 번씩 나오도록 고쳐 달라고 요청하세요. "
                                  "저장한 파일은 없습니다.", 3)
        else:
            if key not in documents or any(new for _, new in entries):
                raise _blocked()
            before, current, _ = preview.read(path)
            body, edits, detail_changed = _replace_sections(current, documents[key], [p for p, _ in entries],
                                                           sources, task.record.id)
        if check_content(body):
            raise _blocked()
        if body == current:
            continue
        # 원고에는 앞서 저장한 답도 남아 있다. 이번에 바꾸는 상세 문서만 파일별로 센다.
        if detail_changed:
            detail_count += 1
        preview.files[f"page-{n}"] = drafts.DraftFile.prepare(Role(page["role"]), path, before, body)
        plan["documents"].append({"path": path, "diff": _section_diff(path, edits)})
    limit = task.scope.max_documents
    if limit and detail_count > limit:
        if not any(not isinstance(h, BatchSource) or h.previous for h in preview.histories.values()):
            raise Problem("document_limit", f"이번에 바꿀 수 있는 상세 문서는 {limit}개입니다. "
                          f"Codex에서 $oneploom-reconstruct --review {task.record.id}로 "
                          "이번 변경만 고르고 나머지는 남은 작업에 기록하세요. "
                          "기존 원고와 문서는 그대로입니다.", 3)
        plan["followup_notice"] = (f"첫 요청은 상세 문서 {limit}개까지였습니다. 이번 변경안은 {detail_count}개입니다. "
                                   "요청한 수와 다르면 저장을 취소하고 원고를 조정하세요.")
    request = preview.change["request"]
    request["document_batch"] = task.reference
    if preview.links:
        check_wiki_destinations(preview.root, preview.wiki, inputs.inventory,
                                (MAP_PATH, *(link["path"] for link in preview.links)))
        before, current = map_source(preview.wiki, inputs.inventory, preview.interrupted)
        preview.files[MAP_CHANGE] = drafts.DraftFile.prepare(
            Role.INDEX, MAP_PATH, before, registered_content(current, preview.links))
        if (any(link["role"] == Role.REQUIREMENTS for link in preview.links)
                and not any(r["role"] == Role.REQUIREMENTS for s in inputs.review_sources for r in s["references"])
                and not any(link["scope"] == "common" and link["role"] == Role.REQUIREMENTS for link in preview.links)):
            raise Problem("missing_entry_point", "새 기능 문서로 연결할 공통 요구사항이 빠졌습니다. "
                          f"Codex에서 $oneploom-reconstruct --review {task.record.id} 뒤에 "
                          "REQUIREMENTS.md에 기능 문서 링크를 보완해 달라고 요청하세요. 저장한 파일은 없습니다.", 3)
        request["registrations"] = preview.links
        plan["registration"] = {"path": MAP_PATH, "action": "modify" if before else "create", "entries": preview.links}
    if preview.files:
        plan["plan_ref"] = manuscript.fingerprint([preview.change, [f.detail for f in preview.files.values()]])
    else:
        plan.update(status="unchanged", message="저장할 변경이 없습니다. 남은 질문과 검토 결과를 확인하세요.")
    if preview.interrupted:
        preview.interrupted.resume(request, preview.files)
        plan["continue_batch"] = True
    if "changes" in result:
        plan["changes"] = result["changes"]
    if result.get("withheld"):
        plan["withheld"] = result["withheld"]
    return plan


def display(result):
    data = result.get("manuscript", result)
    print_withheld(result)
    if action := result.get("changes", {}).get("action"):
        print(action)
    print(data["review"])
    pending = "pending" if "documents" in data else "remaining"
    labels = {"questions": "확인할 질문", pending: "남은 작업",
              "limitations": "근거 한계", "outside": "범위 밖"}
    for name, label in labels.items():
        for i, text in enumerate(data[name], 1):
            print(f"  {label} {i}. {text}")
    print(result["security_review"])
    if "documents" in data:
        number = result["record"]
        if result.get("followup_notice"):
            print(result["followup_notice"])
        for page in data["documents"]:
            print("\n".join(page["diff"]))
        for link in data.get("registration", {}).get("entries", []):
            print(f"  {MAP_PATH} · {link['scope']} / {link['role']} → {link['path']}")
    else:
        print("변경안 확인 · " + result["action"])
        number = result["record"]["id"]
        print(f"기존 답을 바꾸려면 oneploom reconstruct --review {number} --edit를 사용하세요.")
    if data["questions"]:
        print(f"남은 질문은 Codex에서 $oneploom-reconstruct --resume {number} 뒤에 답을 적으세요.")
    elif data[pending]:
        print(f"Codex에서 $oneploom-reconstruct --resume {number}로 이어갈 수 있습니다.")


def _check_withdrawals(before, after, withdrawn):
    """본문을 해석하지 않고 같은 판본에 남기지 않은 문서 대상만 대조한다."""
    retained = {_page_target(page) for page in after}
    missing = [i for i, page in enumerate(before, 1) if _page_target(page) not in retained]
    if (not isinstance(withdrawn, list) or any(type(i) is not int for i in withdrawn)
            or sorted(withdrawn) != missing):
        positions = ", ".join(map(str, missing)) or "없음"
        raise Problem("review_pages_missing", f"직전 원고에서 빠진 문서 순번(1부터) · {positions}. "
                      "이전 원고와 WIKI는 그대로입니다. 같은 판본에서 빠진 문서를 복구하세요. "
                      "합치거나 철회하는 문서만 withdraw_pages 배열에 직전 순번을 적어 다시 제출하세요.", 3)


def revise(edition, entry, scope, inputs, review_ref):
    """현재 대화의 Codex가 직접 검토한 새 판본만 받는다. 다른 모델을 부르지 않는다."""
    try:
        if sys.stdin.isatty():
            raise ValueError
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError
        data = parse_json(raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw)
        if not isinstance(data, dict) or data.keys() - {"withdraw_pages"} != {"review_ref", "manuscript"}:
            raise ValueError
    except (ValueError, TypeError, RecursionError) as error:
        raise Problem("invalid_review_input", "수정한 원고를 받지 못했습니다. 기존 원고와 WIKI를 유지했습니다. "
                      "같은 기록의 조회 결과에서 필요한 부분을 수정하고 review_ref와 manuscript를 "
                      "UTF-8 JSON으로 --input - 의 표준 입력에 전달하세요.", 3) from error
    try:
        reference = data["review_ref"]
        if not isinstance(reference, str) or not reference.startswith(REVIEW_MARK):
            raise Problem("invalid_review_encoding", "판본 참조가 손상되었거나 이전 형식입니다. "
                          "원고와 WIKI는 그대로입니다. PowerShell에서는 조회와 전송을 같은 블록에서 "
                          "$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)로 "
                          "설정한 뒤 다시 조회해 답을 반영하세요. 작업 후 원래 인코딩을 복원하세요.", 3)
        if reference != review_ref:
            raise review_changed()
        changed = data["manuscript"]
        manuscript.validate(changed,
                            inputs.detail_sources if entry.documents_requested else inputs.materials.sources)
        for page in changed["pages"]:
            _destination(page, inputs.materials.sources, scope, entry.documents_requested)
        _check_withdrawals(edition.manuscript["pages"] if edition else [], changed["pages"], data.get("withdraw_pages", []))
    except (ValueError, TypeError, RecursionError) as error:
        raise manuscript.invalid() from error
    return changed


def terminal(root, connection, args, number, *, selection=None, notes=None):
    """일반 Codex 대화 하나에 고정된 요청과 기록 번호만 전달한다."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Problem("terminal_required", "터미널에서 실행하거나 Codex 대화에서 검토 번호로 재개하세요.", 3)
    if selection:
        prompt = (f"$oneploom-reconstruct --review {number} 터미널에서 승인한 범위를 이 대화에서 복원해 주세요. "
                  "검토 기록에 원고가 있으면 이어서 진행하세요. WIKI에 저장하기 전 변경안을 보여 주세요.")
    elif notes is not None:
        prompt = (f"$oneploom-reconstruct --review {number} --notes {notes} "
                  "터미널에서 고른 설명과 변경을 대조해 결정 문서의 변경안을 보여 주세요.")
    else:
        if not confirm(sys.stdin, sys.stdout, "현재 Codex 설정으로 이 기록을 열까요? 토큰을 사용합니다.", default=False)[1]:
            return {"operation": "wiki.reconstruct", "stage": "conversation", "status": "cancelled",
                    "message": "대화를 열지 않았습니다. 검토 기록은 그대로입니다."}, 4
        prompt = (f"$oneploom-reconstruct --review {number} 마지막으로 확인한 원고와 남은 일을 보여 주세요. "
                  "사용자가 답하면 같은 기록에서 이어서 진행하세요.")
    arguments = list(args.forwarded)
    if selection and args.model_id:
        arguments.append("--model=" + selection["model"])
        if selection["effort"]:
            arguments.append("--config=model_reasoning_effort=" + json.dumps(selection["effort"]))
    with using_harness(root):
        launch = prepare_launch(root, connection, operation="start", arguments=arguments, codex_path=args.codex)
        code = run_launch(replace(launch, command=(*launch.command, prompt)))
    return {"operation": "wiki.reconstruct", "stage": "conversation", "status": "closed",
            "message": f"기록 {number} · oneploom reconstruct --review {number}에서 원고와 남은 일을 확인하세요."}, code
