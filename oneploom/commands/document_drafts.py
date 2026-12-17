"""한 분석에서 승인할 본문과 위치 연결을 모으고 저장이 끝난 파일을 건너뛴다."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import PureWindowsPath

from ..errors import Problem
from ..installation.editing import apply_file_edit
from ..installation.wiki_edits import BatchSource, approve_documents, document_history
from ..platforms.windows.files import protected_root, read_observed_file
from ..wiki import detail_changes, features
from ..wiki.amendments import requirement_target
from ..wiki.documents import check_document_target
from ..wiki.mapping import Role, registered_entries
from ..wiki.registration import (FIRST_DOCUMENT, HEADING, MAP_CHANGE, MAP_PATH, REFERENCE,
                                 binding, check_first_document, registered_content)
from ..wiki.screening import MAX_INPUT_BYTES
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceStatus, check_wiki_destinations
from . import document_analysis, drafts, feature_drafts
from .requirements import PREVIEW_LIMIT


def _changed():
    return Problem("draft_changed", "분석이나 원문, 대상 문서가 달라졌습니다. 기존 자료를 보존했습니다. "
                   "--draft 번호로 현재 변경안과 미완료 저장을 대조하세요.", 3)


def _fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _map_source(wiki, inventory, interrupted):
    entry = next((e for e in inventory.entries if e.root == "wiki" and e.path.casefold() == MAP_PATH), None)
    current = (None, None)
    if entry:
        if entry.status != SourceStatus.AVAILABLE or entry.size > MAX_INPUT_BYTES:
            raise _changed()
        current = read_observed_file(wiki / MAP_PATH)
    if interrupted and MAP_CHANGE in interrupted.entries:
        return interrupted.entries[MAP_CHANGE].before(*current)
    return current


class Preview:
    def __init__(self, store, wiki, task, inputs, histories, interrupted):
        self.root, self.wiki = store.root, wiki
        self.task, self.inputs = task, inputs
        self.histories, self.interrupted = histories, interrupted
        self.change = drafts.change_request(store, wiki, inputs, task)
        self.files = {}
        self.links = []
        self.created = set()
        if interrupted:
            self.created = {PureWindowsPath(source.edit.intent["path"]) for source in interrupted.entries.values()
                            if not source.edit.intent["before"]}
        has_map = any(e.root == "wiki" and e.path.casefold() == MAP_PATH for e in inputs.inventory.entries)
        choices = inputs.choices or Choices((), (), (), 0, ())
        if not inputs.choices and has_map and PureWindowsPath(MAP_PATH) not in self.created:
            choices = document_choices(wiki, inputs.inventory, ())
        # 위치표를 쓴 직후 결과 기록이 끊겨도 승인 시점의 원래 소유 위치로 대조한다.
        self.choices = replace(choices, documents=tuple(
            d for d in choices.documents if PureWindowsPath(d.path) not in self.created))

    def read(self, name):
        current = drafts.read_current(self.wiki, name, self.inputs)
        history = self.histories.get(PureWindowsPath(name))
        if isinstance(history, BatchSource):
            before, body = history.before(*current)
            return before, body, history.previous
        return *current, history

    def _requirement(self, result):
        if not result["feedback"]["answers"]:
            return None
        scope = self.task.scope
        if any(r.role == Role.REQUIREMENTS for d in self.choices.documents for r in d.references):
            doc, ref = requirement_target(self.choices, scope)
            before, current, previous = self.read(doc.path)
        else:
            check_first_document(self.root, self.wiki, self.inputs.inventory, scope,
                                 resuming=bool(self.interrupted), created=self.created)
            doc, ref, before, current, previous = FIRST_DOCUMENT, REFERENCE, None, HEADING.encode(), None
        plan, file, request, _ = drafts.requirement_change(
            self.task, result, self.inputs.materials.sources, doc, ref, before, current, previous)
        if request["answers"]:
            check_document_target(self.root, self.wiki, doc.path, ref.role)
            self.change["request"].update(request)
            self.files["requirements"] = file
            if before is None:
                plan["heading"] = HEADING.strip()
                self.links.append(binding())
        return plan

    def _detail(self, job, routing):
        supported = detail_changes.supported_targets(job, routing, self.inputs.detail_sources)
        held_roles = [g["role"] for g in job["targets"] if g not in supported]
        if supported:
            job = {**job, "targets": supported}
        elif any(not item["held"] for item in job["items"]):
            raise Problem("detail_target_unclear", "공동 문서의 근거와 등록할 역할을 대조하세요.", 3)
        # 본문을 직접 만든 뒤 재조회하면 원래 선별 결과에는 경로가 없다.
        if not job["path"]:
            keys = {(g["role"], g["scope"]) for g in job["targets"]}
            owned = [d for d in self.choices.documents if PureWindowsPath(d.path) in self.histories
                     and PureWindowsPath(d.path) not in self.created
                     and keys.issubset({(r.role, r.scope) for r in d.references})]
            if len(owned) == 1:
                job = {**job, "path": owned[0].path}
        owner = detail_changes.owner(self.root, self.wiki, self.choices, job, routing,
                                     selected=bool(self.task.scope.documents))
        path = owner.document.path
        before, current = None, None
        if owner.heading:
            check_wiki_destinations(self.root, self.wiki, self.inputs.inventory, (path, MAP_PATH))
            if PureWindowsPath(path) not in self.created and (self.wiki / path).exists():
                raise Problem("detail_target_unclear", "같은 이름의 기존 파일을 보존했습니다. 위치표를 확인하세요.", 3)
        else:
            before, current, _ = self.read(path)
        report, body = detail_changes.propose(owner, job["items"], current)
        report["held_roles"] = held_roles
        if body is not None:
            if any(PureWindowsPath(f.detail["path"]) == PureWindowsPath(path) for f in self.files.values()):
                raise Problem("detail_target_unclear", "한 파일 안에서 함께 바꿀 다른 절이 있습니다. 소유 위치를 확인하세요.", 3)
            key = f"document-{job['unit']}"
            if job.get("feature"):
                key += "-" + job["feature"]
            self.files[key] = drafts.DraftFile.prepare(owner.references[0].role, path, before, body)
            self.links.extend(owner.bindings())
        return report

    def prepare(self, result):
        details = result["details"]
        routing = {row["target"]: row for row in details["coverage"]}
        plan = {"operation": "wiki.reconstruct", "stage": "document_draft", "status": "needs_input",
                "record": self.task.record.id, "remaining": self.task.remaining, "documents": [],
                "analysis_remaining": details["remaining"], "unlinked": details["unlinked_requirements"],
                "comparison": details["comparison"], "blocked": [], "requirements": None}
        groups = details.get("features")
        jobs = details["documents"]
        plan["empty_documents"] = [{"unit": job["unit"], "roles": [g["role"] for g in job["targets"]]}
                                   for job in jobs if not job["items"]]
        jobs = [job for job in jobs if job["items"]]
        if groups and feature_drafts.eligible(self):
            jobs = feature_drafts.prepare(self, result, plan, features.distribute(jobs, groups))
        else:
            try:
                plan["requirements"] = self._requirement(result)
            except Problem as error:
                if error.reason not in ("requirement_target_unclear", "registration_unclear"):
                    raise
                plan["blocked"].append({"unit": "requirements", "reason": str(error)})
        for job in jobs:
            try:
                report = self._detail(job, routing)
            except Problem as error:
                if error.reason not in ("detail_target_unclear", "invalid_wiki_document", "wiki_target_excluded"):
                    raise
                plan["blocked"].append({"unit": job["unit"], "reason": str(error)})
            else:
                plan["documents"].append({"unit": job["unit"], **report})

        request = self.change["request"]
        request["document_batch"] = result["document_batch"]
        if self.links:
            before, body = _map_source(self.wiki, self.inputs.inventory, self.interrupted)
            self.files[MAP_CHANGE] = drafts.DraftFile.prepare(
                Role.INDEX, MAP_PATH, before, registered_content(body, self.links))
            request["registrations"] = self.links
            plan["registration"] = {"path": MAP_PATH, "entries": self.links, "action": "modify" if before else "create"}
        if self.files:
            plan["plan_ref"] = _fingerprint([self.change, [f.detail for f in self.files.values()]])
            plan["message"] = f"변경안을 확인한 뒤 --draft {self.task.record.id} --apply로 함께 승인하세요."
        else:
            plan.update(status="unchanged", message="지금 반영할 새 문장이 없습니다. 보류와 남은 근거를 확인하세요.")
        if self.interrupted:
            self.interrupted.resume(request, self.files)
            plan["continue_batch"] = True
            plan["message"] = f"이전 승인과 일치합니다. --draft {self.task.record.id} --apply로 남은 저장을 이어가세요."
        return plan

    def verify_links(self):
        allowed = {PureWindowsPath(e.path) for e in self.inputs.inventory.entries
                   if e.root == "wiki" and e.status == SourceStatus.AVAILABLE}
        entries, _ = registered_entries(self.wiki, allowed_maps=allowed | {PureWindowsPath(MAP_PATH)})
        actual = {(e.role, e.scope, e.path, e.section, e.context) for e in entries
                  if e.root == "wiki" and e.source == MAP_PATH}
        if any((e["role"], e["scope"], e["path"], e.get("section"), tuple(e.get("context", ()))) not in actual
               for e in self.links):
            raise _changed()


def run(connection, args, store, inputs, task, result, histories, interrupted):
    root, wiki = store.root, connection.wiki_root
    with protected_root(root), protected_root(wiki):
        preview = Preview(store, wiki, task, inputs, histories, interrupted)
        plan = preview.prepare(result)
    if not args.apply:
        return plan, 0
    if not preview.files:
        if args.input:
            raise _changed()
        return plan, 0
    evidence = drafts.approval(plan, args, display=display)
    with drafts.approved_workspace(root, wiki, task):
        inputs.check_current(root, connection, task.scope.features)
        if document_history(store, task.record, draft=True) != (histories, interrupted):
            raise _changed()
        if preview.links:
            check_wiki_destinations(root, wiki, inputs.inventory, (MAP_PATH, *(e["path"] for e in preview.links)))
        files = preview.files
        if interrupted:
            journals = interrupted.resume(preview.change["request"], files)
        else:
            records = {key: file.detail for key, file in files.items()}
            journals = approve_documents(store, preview.change, records, evidence)
        cleanup = "complete"
        for journal in journals:
            if interrupted and interrupted.entries[journal.change_id].saved:
                continue
            outcome = apply_file_edit(journal, files[journal.change_id].content)
            if outcome["cleanup"] != "complete":
                cleanup = outcome["cleanup"]
        if preview.links:
            preview.verify_links()
    message = "승인한 문서 변경을 반영하고 다시 읽었습니다. 보류와 미검토는 유지했습니다. 전체 복원 완료 여부는 별도입니다."
    if cleanup != "complete":
        message += " 작업용 사본 정리가 남았습니다. 보존한 원본과 작업 기록을 직접 지우지 마세요."
    plan.update(status="applied", cleanup=cleanup, message=message)
    return plan, 0


def display(plan):
    if plan["status"] != "applied":
        if plan["requirements"]:
            drafts.display_changes(plan["requirements"])
            for link in plan["requirements"].get("index", ()):
                print("  " + link)
        for feature in plan.get("features", ()):
            drafts.display_changes(feature)
            for link in feature.get("index", ()):
                print("  " + link)
        for doc in plan["documents"]:
            print(f"상세 문서 {doc['unit']} · {doc['path']} · {doc['section'] or '본문'}")
            if doc["heading"] and doc["additions"]:
                print(doc["heading"])
            for item in doc["additions"]:
                if item["origin"] == "requirement_observation":
                    print("  첫 분석에서 확인한 구현 관찰로 보완 · 요구", *item["related"])
                print("  " + item["markdown"])
            if doc["held"]:
                print("  보류한 문장:", *(item["item"] for item in doc["held"]))
            if doc["held_roles"]:
                print("  근거가 보류되어 등록하지 않은 역할:", *doc["held_roles"])
        if plan.get("registration"):
            for link in plan["registration"]["entries"]:
                print(f"  {MAP_PATH} · {link['scope']} / {link['role']} → {link['path']}")
                if link.get("context"):
                    print("    함께 읽을 요구사항 ·", ", ".join(link["context"]))
    for empty in plan["empty_documents"]:
        document_analysis.display_empty(empty["unit"], empty["roles"])
    for blocked in plan["blocked"]:
        print(f"보류 {blocked['unit']} · {blocked['reason']}")
    if plan["analysis_remaining"]:
        print("상세 분석이 남았습니다. 원래 범위 명령으로 남은 문서를 먼저 분석하세요.")
    comparison = plan["comparison"]
    document_analysis.display_comparison(comparison, limit=PREVIEW_LIMIT)
    if (plan["remaining"] or plan["unlinked"] or plan["empty_documents"] or any(comparison.values())
            or any(doc["held"] for doc in plan["documents"])):
        print(f"검토할 요구와 연결 근거 확인 · oneploom reconstruct --review {plan['record']}")
