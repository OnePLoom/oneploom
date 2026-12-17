"""문서 후보의 실제 소유 위치를 정하고 근거가 있는 문장만 변경안으로 만든다."""

from dataclasses import dataclass
from pathlib import PureWindowsPath
import re

from ..errors import Problem
from .amendments import literal
from .documents import check_document_target
from .mapping import Role
from .requirements import Basis, valid_statement
from .screening import check_content
from .sections import check_sections, insertion_point, selected_excerpts
from .selection import DocumentChoice, Reference


# 소유 문서가 없는 역할만 사용한다. 최초 기능 복원의 짧은 설명은 요구사항 절과 함께 처리한다.
_LOCATIONS = {
    Role.ARCHITECTURE: ("design", "architecture", "구조와 흐름"),
    Role.CONTRACT: ("contracts", "README", "계약"),
    Role.DEVELOPMENT: ("development", "README", "개발과 실행"),
    Role.EVIDENCE: ("verification", "README", "검증 근거"),
    Role.DECISION: ("decisions", "README", "결정 근거"),
    Role.DISCUSSION: ("discussions", "README", "논의 근거"),
    Role.RUNBOOK: ("runbooks", "README", "장애 대응"),
}
_HISTORICAL = {Role.DECISION, Role.DISCUSSION, Role.RUNBOOK}


def _unclear():
    return Problem("detail_target_unclear", "기존 원본과 역할을 확인하고 --choices로 소유 문서와 절을 확인하세요.", 3)


@dataclass(frozen=True)
class Owner:
    document: DocumentChoice
    references: tuple[Reference, ...]
    heading: str = ""

    def bindings(self):
        return [{"scope": ref.scope, "role": ref.role.value, "root": "wiki", "path": self.document.path}
                for ref in self.references] if self.heading else []


def supported_targets(job, routing, sources):
    """공유 파일에서 보류한 절의 역할까지 위치표에 등록하지 않는다."""
    if job["path"] or len(job["targets"]) == 1:
        return job["targets"]
    coordinates = {}
    for item in job["items"]:
        if item["held"]:
            continue
        for ref in item["evidence"]:
            coordinates.setdefault((ref["root"], ref["path"]), []).append((ref["line"], item["related"]))
    cited = {}
    for source in sources:
        points = coordinates.get((source["root"], source["path"]))
        if points:
            first = source["first"]
            end = first + len(source["text"].splitlines())
            cited[source["source"]] = [related for line, related in points if first <= line < end]
    supported = []
    for goal in job["targets"]:
        route = routing[goal["target"]]
        related = set(route["related"])
        if any(not related or not related.isdisjoint(items)
               for n in route["sources"] for items in cited.get(n, ())):
            supported.append(goal)
    return supported


def owner(project, wiki, choices, job, routing, *, selected):
    """기존 파일의 다른 역할, 제외한 절 또는 새로 추측한 경로에 쓰지 않는다."""
    goals = job["targets"]
    scopes = {item["scope"] for item in goals}
    if len(scopes) != 1:
        raise _unclear()
    scope, = scopes
    roles = tuple(Role(item["role"]) for item in goals)
    if not valid_statement(scope) or Role.INDEX in roles:
        raise _unclear()
    if job["path"]:
        matches = [doc for doc in choices.documents if doc.path == job["path"]]
        if len(matches) != 1:
            raise _unclear()
        doc, = matches
        refs = tuple(r for r in doc.references if r.scope == scope and r.role in roles)
        if (len(refs) != len(roles) or len({r.section for r in refs}) != 1
                or any(r.section == refs[0].section for r in doc.references if r not in refs)
                or not refs[0].section and (doc.excluded_sections or len(refs) != len(doc.references))):
            raise _unclear()
        check_document_target(project, wiki, doc.path, roles[0])
        return Owner(doc, refs)
    if (selected or choices.unavailable or not re.fullmatch(r"[\w][\w.-]*", scope)
            or any(r.scope == scope and r.role in roles for doc in choices.documents for r in doc.references)):
        raise _unclear()
    directory, stem, label = _LOCATIONS[roles[0]]
    if scope != "common":
        if not job.get("feature") and roles[0] not in _HISTORICAL and not routing[goals[0]["target"]]["standalone"]:
            directory, label = "features", "기능 상세"
        stem, label = scope, f"{scope} · {label}"
    path = f"{directory}/{stem}.md"
    if any(PureWindowsPath(doc.path) == PureWindowsPath(path) for doc in choices.documents):
        raise _unclear()
    check_document_target(project, wiki, path, roles[0])
    refs = tuple(Reference(scope, role, "") for role in roles)
    return Owner(DocumentChoice(path, refs), refs, "# " + literal(label))


def _line(item):
    label = {Basis.OBSERVED: "구현 관찰", Basis.DOCUMENTED: "문서 근거",
             "historical": "과거 변경", "commit_note": "당시 설명"}[item["basis"]]
    sources = dict.fromkeys(f"{ref['root']}/{ref['path']}:{ref['line']}" for ref in item["evidence"])
    if not all(map(valid_statement, sources)):
        raise _unclear()
    return f"- **{label}** {literal(item['statement'])} (근거 · {', '.join(map(literal, sources))})"


def _selected(target, content):
    doc = target.document
    sections = check_sections(doc, content)
    if sections and sections.finding:
        raise _unclear()
    return [part.text for part in selected_excerpts(content, doc, sections)
            if target.references[0] in part.references]


def propose(target, items, current):
    """선택한 절 안에서만 추가한다. 사용자가 이미 쓴 문장이나 같은 관측을 다시 붙이지 않는다."""
    original = current if current is not None else (target.heading + "\n").encode()
    lines = {line.strip() for part in _selected(target, original) for line in part.splitlines()}
    additions, held, reused = [], [], []
    historical = any(ref.role in _HISTORICAL for ref in target.references)
    for number, item in enumerate(items, 1):
        if (item["held"] or item["basis"] not in (Basis.OBSERVED, Basis.DOCUMENTED, "historical", "commit_note")
                or historical and item["basis"] not in (Basis.DOCUMENTED, "commit_note")):
            held.append({"item": number, "related": item["held_for"]})
            continue
        markdown = _line(item)
        plain = literal(item["statement"])
        if (markdown in lines or item["statement"] in lines or plain in lines
                or any(line.startswith(("- **구현 관찰** " + plain + " (근거 · ",
                                        "- **문서 근거** " + plain + " (근거 · ")) for line in lines)):
            reused.append(number)
            continue
        lines.add(markdown)
        additions.append({"item": number, "markdown": markdown, "related": item["related"],
                          "origin": item.get("origin", "document")})
    report = {"path": target.document.path, "section": target.references[0].section,
              "heading": target.heading, "additions": additions, "held": held, "reused": reused}
    if not additions:
        return report, None
    text = original.decode("utf-8-sig")
    offset = insertion_point(text, report["section"])
    if offset is None:
        raise _unclear()
    eol = re.search(r"\r\n?|\n", text)
    newline = eol.group() if eol else "\n"
    head, tail = text[:offset], text[offset:]
    prefix = newline if head.endswith(("\r", "\n")) else newline * 2
    addition = prefix + newline.join(row["markdown"] for row in additions) + newline + (newline if tail else "")
    content = (head + addition + tail).encode("utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8")
    if check_content(content) or not any(addition in part for part in _selected(target, content)):
        raise _unclear()
    return report, content
