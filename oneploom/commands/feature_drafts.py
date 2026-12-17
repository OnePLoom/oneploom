"""같은 분석의 첫 등록과 재개에서 공통 색인, 기능별 요구와 짧은 설명을 한 번에 제안한다."""

from collections import defaultdict
from pathlib import PureWindowsPath

from ..errors import Problem
from ..installation.wiki_edits import BatchSource
from ..wiki import detail_changes, features
from ..wiki.documents import check_document_target
from ..wiki.mapping import Role
from ..wiki.registration import (FEATURE_DETAILS, HEADING, MAP_PATH, REQUIREMENTS_PATH, binding,
                                 check_first_document, feature_requirement)
from ..wiki.screening import check_content
from ..wiki.selection import DocumentChoice, Reference
from ..wiki.sources import check_wiki_destinations
from . import drafts


def eligible(preview):
    scope = preview.task.scope
    if scope.features or scope.documents or preview.choices.unavailable:
        return False
    # 원래 비어 있던 WIKI에 같은 승인으로 만든 파일만 다시 연다.
    for doc in preview.choices.documents:
        history = preview.histories.get(PureWindowsPath(doc.path))
        if isinstance(history, BatchSource):
            history = history.previous
        if not history or history.intent["before"]:
            return False
    return not preview.choices.maps or bool(preview.histories or preview.created)


def _requirement(preview, result, link, answers):
    path, name = link["path"], link["scope"]
    ref = Reference(name, Role.REQUIREMENTS, link.get("section", ""))
    doc = DocumentChoice(path, (ref,))
    check_document_target(preview.root, preview.wiki, path, ref.role)
    key = PureWindowsPath(path)
    previous = before = None
    if key in preview.histories and key not in preview.created:
        before, current, previous = preview.read(path)
    else:
        if key not in preview.created and (preview.wiki / path).exists():
            raise Problem("draft_changed", "같은 이름의 기존 문서를 보존했습니다. 위치표를 확인하세요.", 3)
        current = HEADING.encode() if name == "common" else f"# {name}\n\n## {ref.section}\n".encode()
    partial = dict(result, feedback=dict(result["feedback"], answers=answers))
    report, file, request, _ = drafts.requirement_change(
        preview.task, partial, preview.inputs.materials.sources, doc, ref, before, current, previous)
    return report, file.content, request["answers"], before


def _compact(job, route):
    return (not route["standalone"] and len(job["targets"]) == 1
            and route["role"] in (Role.ARCHITECTURE, Role.CONTRACT, Role.DEVELOPMENT, Role.EVIDENCE))


def _section(preview, plan, link, body, jobs, before, separate):
    path = link["path"]
    existing = {ref.role: doc.path for doc in preview.choices.documents for ref in doc.references
                if ref.scope == link["scope"]}
    for job in jobs:
        role = Role(job["targets"][0]["role"])
        # 이미 별도 원본이 생겼거나 첫 저장 뒤 추가된 역할에 기존 파일을 임의 연결하지 않는다.
        if (before and role not in existing) or existing.get(role, path) != path:
            separate.append(job)
            continue
        section = FEATURE_DETAILS
        ref = Reference(link["scope"], role, section)
        owner = detail_changes.Owner(DocumentChoice(path, (ref,)), (ref,))
        current = body
        if role not in existing and not any(e["path"] == path and e.get("section") == section for e in preview.links):
            current += f"\n## {section}\n".encode()
        report, changed = detail_changes.propose(owner, job["items"], current)
        plan["documents"].append(dict(report, unit=job["unit"], held_roles=[]))
        if changed:
            body = changed
        # 같은 절에서 먼저 적은 문장을 재사용해도 해당 역할로 찾아갈 수 있어야 한다.
        if not before and (changed or report["reused"]):
            preview.links.append({"scope": link["scope"], "root": "wiki", "path": path,
                                  "role": role.value, "section": section})
    return body


def _index(report, content, title, links):
    if not links:
        return content
    report["index"] = links
    heading = f"\n## {title}\n"
    prefix = "" if heading.encode() in content else heading + "\n"
    content += (prefix + "\n".join(links) + "\n").encode()
    if check_content(content):
        raise Problem("invalid_amendment", "기능 색인을 포함한 문서의 크기와 내용을 확인하세요.", 3)
    return content


def prepare(preview, result, plan, documents):
    details = result["details"]
    routing = {row["target"]: row for row in details["coverage"]}
    if not preview.choices.documents:
        check_first_document(preview.root, preview.wiki, preview.inputs.inventory, preview.task.scope,
                             resuming=bool(preview.interrupted), created=preview.created)
    request = preview.change["request"]
    groups = details["features"]
    parents = features.layout(groups)
    assignments = {n: g["name"] for g in groups for n in g["related"]}
    answers = defaultdict(list)
    for answer in result["feedback"]["answers"]:
        answers[assignments.get(answer["item"], "common")].append(answer)
    jobs = list(documents["common"])
    links = defaultdict(list)
    plan["features"] = []
    # 저장할 하위 문서를 먼저 정해야 상위 색인에 보류한 문서의 링크가 생기지 않는다.
    roots = ({g["name"] for g in groups} | set(parents.values())) - parents.keys()
    for name in [*sorted(parents), *sorted(roots)]:
        parent = parents.get(name, "")
        link = feature_requirement(name, parent)
        selected = answers[name]
        report, content, added, before = _requirement(preview, result, link, selected)
        compact, separate = [], []
        for job in documents[name]:
            route = routing[job["targets"][0]["target"]]
            if (before or added) and _compact(job, route):
                compact.append(job)
            else:
                separate.append(job)
        if before or added or links[name]:
            key = "feature-" + name
            path = link["path"]
            plan["features"].append(report)
            if not before:
                preview.links.append(link)
                destination = path
                if parent:
                    folder = PureWindowsPath(feature_requirement(parent)["path"]).parent
                    destination = PureWindowsPath(path).relative_to(folder).as_posix()
                links[parent or "common"].append(f"- [{name}]({destination})")
                if not added:
                    content += "\n[하위 기능별 요구사항](#하위-기능)\n".encode()
            body = _section(preview, plan, link, content, compact, before, separate)
            body = _index(report, body, "하위 기능", links[name])
            if added or body != content:
                preview.files[key] = drafts.DraftFile.prepare(Role.REQUIREMENTS, path, before, body)
                request.setdefault("feature_answers", {})[key] = added
        jobs.extend(dict(job, feature=name) for job in separate)

    common = answers["common"]
    index = links["common"]
    report, content, added, before = _requirement(preview, result, binding(), common)
    plan["requirements"] = report
    content = _index(report, content, "기능별 요구사항", index)
    if index or added:
        request.update(scope="common", section="", answers=added)
        preview.files["requirements"] = drafts.DraftFile.prepare(Role.REQUIREMENTS, REQUIREMENTS_PATH, before, content)
        if not before:
            preview.links.append(binding())
    if preview.links:
        check_wiki_destinations(preview.root, preview.wiki, preview.inputs.inventory,
                                (MAP_PATH, *(e["path"] for e in preview.links)))
    return jobs
