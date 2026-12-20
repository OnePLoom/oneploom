"""현재 Codex 대화가 선택한 자료에 접근하고 원고를 제출하는 로컬 경계."""

from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field, replace
from functools import cached_property
from hashlib import sha256
import json
import sys

from ..errors import Problem
from ..installation.wiki_edits import document_history
from ..platforms.windows.files import protected_root
from ..projects.loading import load_connection
from ..wiki import citations, manuscript
from ..wiki.changes import Changes
from ..wiki.history import MAX_HISTORY_LIMIT
from ..wiki.inspection import Inspection, recheck_inputs
from ..wiki.requirements import Materials, source_lines
from ..wiki.resumption import ReviewScope, review_changed, workspace_key
from ..wiki.screening import suspect_text
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceInventory
from . import commit_notes, document_drafts, publication
from .prompts import confirm
from .reconstruction_plan import print_plan


@dataclass(frozen=True)
class Inputs:
    inventory: SourceInventory
    checks: Inspection
    choices: Choices | None
    materials: Materials
    changes: Changes | None = None
    published: tuple[dict, ...] = field(default=(), repr=False)

    @property
    def detail_sources(self):
        return self.changes.sources(self.materials.sources) if self.changes else self.materials.sources

    @cached_property
    def review_sources(self):
        """인용은 원문 번호로 대조하고 변경안과 링크에는 실제로 남는 구간을 사용한다."""
        if not self.published:
            return self.materials.sources
        sections = defaultdict(deque)
        for part in self.published:
            sections[part["path"]].append(part)
        current = []
        for source in self.materials.sources:
            path = source["path"]
            if source["root"] == "wiki" and path in sections:
                if not sections[path] or sections[path][0]["references"] != source["references"]:
                    raise _changed()
                source = {**sections[path].popleft(), "source": source["source"]}
            current.append(source)
        # 첫 승인 때 생긴 파일은 원래 분석 자료가 아니므로 인용 번호가 없다.
        for parts in sections.values():
            current.extend({**part, "source": 0} for part in parts)
        return current

    def source_reference(self, store, plan):
        # 로컬 열람은 현재 모델 목록과 무관하다. 원문과 제외, 문서별 선택은 그대로 대조한다.
        inventory = self.inventory
        selected = [store.db_id, store.project_id, store.revision, inventory.project_identity,
                    inventory.wiki_identity, inventory.includes, inventory.excludes, inventory.wiki_excludes, inventory.head,
                    plan["targets"]["features"], plan["targets"]["documents"], self.materials.sources]
        if withheld := self.checks.withheld:
            selected.append(withheld)
        if self.changes:
            selected.extend((self.changes.summary(), self.changes.parts))
        return sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def before_publication(self, store, plan, entry, wiki):
        """승인한 저장만 달라졌는지 확인한다. 이전 원문은 대조와 로컬 조회에만 쓴다."""
        histories, _ = document_history(store, entry)
        if not histories:
            return None
        sources = self.checks.publication_sources(wiki, self.materials, self.choices, histories)
        if sources is None:
            return None
        materials, published = sources
        original = replace(self, materials=materials, published=published)
        if original.source_reference(store, plan) == entry.source_ref:
            return original

    def check_current(self, root, connection, features):
        if load_connection(root) != connection:
            raise _changed()
        wiki = connection.wiki_root
        with protected_root(root), protected_root(wiki):
            recheck_inputs(root, wiki, self.inventory, self.checks.files)
            if self.choices and document_choices(wiki, self.inventory, features or ()) != self.choices:
                raise _changed()


def _changed():
    return Problem("analysis_changed", "확인한 분석 조건이 변경됐습니다. 현재 범위와 Codex 선택을 다시 확인하세요. "
                   "다른 조건에 이전 동의나 결과를 적용하지 않습니다.", 3)


_SECURITY_REVIEW = ("공유 전 인증·권한·개인정보 관련 요구와 민감 정보 포함 여부를 반드시 검토하세요. "
                    "자동 검사로 모든 민감 정보를 찾을 수는 없습니다.")


def display_consent(result):
    print_plan(result)
    for source in result["sources"]:
        suffix = " · 미커밋" if source.get("uncommitted") else ""
        print(f"  {source['root']}/{source['path']} · {source['first']}~{source['last']}줄{suffix}")
    print(result["notice"])


def _consent(plan, inputs, args, ref, chat, continuing):
    result = {**plan, "stage": "analysis_consent", "status": "needs_input", "required": "analysis_consent",
              "analysis_ref": ref, "sources": list(inputs.materials.source_ranges()),
              "source_bytes": inputs.materials.size, "omitted_guidance": len(inputs.materials.omitted),
              "mode": "documents" if args.full else "requirements",
              "message": "Codex 대화에서 복원할 자료를 확인하세요. 아직 원문을 전달하지 않았습니다.",
              "conditions": "선택한 자료를 Codex 대화에서 읽고 검토합니다. 대화에 사용 중인 모델과 권한을 따릅니다. "
                            "외부에 제공할 수 없는 자료는 --exclude로 제외하세요. 원고는 로컬에 남고 WIKI 저장은 별도입니다. "
                            + _SECURITY_REVIEW}
    if inputs.changes and inputs.changes.parts and args.full:
        result["conditions"] += (" 선택한 코드의 Git 변경 전후와 인접 문맥도 포함합니다. "
                                 "작성자와 커밋 제목·본문은 제외합니다. 현재 자료만 쓰려면 --no-history를 사용하세요.")
    if args.recheck:
        result["recheck_of"] = args.recheck
    if chat:
        result["model_help"] = "모델이나 추론 강도를 바꾸려면 이 대화에서 /model로 선택한 뒤 복원을 요청하세요."
        result["chat_consent"] = "같은 대화에서 직접 요청한 후속 범위에도 허용한 종류의 자료만 사용할 수 있습니다."
        if continuing:
            result.update(stage="analysis_ready", status="ready", required="continue_analysis")
    return result


def _selected_sources(parts, numbers, lines):
    """Codex가 지정한 번호와 원문 줄만 반환한다. 다른 경로를 열지 않는다."""
    selected = []
    for number in dict.fromkeys(numbers):
        if not 1 <= number <= len(parts) or parts[number - 1]["source"] != number:
            raise Problem("invalid_source", "--review로 확인한 자료 번호를 지정하세요.", 3)
        part = parts[number - 1]
        if lines:
            first, last = map(int, lines.split("-"))
            allowed = source_lines(part)
            if first > last or first not in allowed or last not in allowed:
                raise Problem("invalid_source", "선택한 자료의 시작 줄과 끝 줄을 확인하세요.", 3)
            body = "".join(line for n, (_, line) in enumerate(citations.numbered_lines(part), allowed.start)
                           if first <= n <= last)
            part = dict(part, first=first, text=body)
        selected.append(part)
    return citations.numbered_sources(selected)


def _select_records(records, number):
    matches = records if number is None else [entry for entry in records if entry.id == number]
    if not matches:
        raise Problem("review_not_found", "현재 연결과 원문에 일치하는 기록이 없습니다. 처음 사용한 --scope, "
                      "--exclude, 기능과 문서 선택을 확인하세요. 새 분석은 시작하지 않았습니다.", 3)
    return matches


def reopen(connection, args, plan, inputs, store, *, pending=None):
    """현재 연결과 원문에 일치하는 기록만 로컬에서 검토한다. 실행기나 계정 조회는 하지 않는다."""
    source_ref = inputs.source_reference(store, plan)
    if pending and pending.record.source_ref != source_ref:
        raise Problem("resume_source_changed", "원문이나 선택한 범위가 바뀌어 이전 승인을 적용하지 않았습니다. "
                      "기존 문서와 의견을 보존했습니다. 원래 범위로 새 복원을 요청하고 현재 원문과 "
                      "이전에 정한 조건을 대조한 뒤 변경안을 확인하세요.", 3)
    records = store.records(source_ref)
    if not pending and args.review_id is None:
        scope = ReviewScope.capture(store, inputs.inventory, args)
        match = store.latest_publication(ReviewScope(**scope), None) if scope else None
        if match and match[0] not in records:
            original = inputs.before_publication(store, plan, match[0], connection.wiki_root)
            if original:
                records.append(match[0])
                inputs = original
    matches = _select_records(records, args.review_id)
    if len(matches) > 1:
        return {"operation": "wiki.reconstruct", "stage": "reviews", "status": "needs_input",
                "required": "review_id", "records": [r.summary() for r in matches],
                "message": "여러 기록이 있습니다. --review 번호로 하나를 선택하세요."}, 3
    entry = matches[0]
    inputs.check_current(store.root, connection, args.feature)
    if not pending:
        workspace = workspace_key(store, inputs.inventory.project_identity, inputs.inventory.wiki_identity)
        tasks = store.reviews(workspace, entry.id, pending_only=False)
        if not tasks:
            raise review_changed()
        pending, = tasks
    if pending.record != entry:
        raise review_changed()
    if args.edit:
        return publication.terminal(store.root, connection, args, entry.id)
    visible = inputs.detail_sources if entry.documents_requested else inputs.materials.sources
    if args.source or args.notes is not None:
        if args.source:
            parts = _selected_sources(visible, args.source, args.lines)
            publication.mark_read_only(parts, pending.scope.features, entry.documents_requested)
        else:
            parts = commit_notes.read(store, entry, inputs, args.notes)
        return {"operation": "wiki.reconstruct", "stage": "sources", "status": "ready",
                "record": entry.id, "sources": parts}, 0
    if entry.received:
        saved = store.load(entry)
        edition = saved["feedback"]
        if pending.scope != saved["scope"] or pending.reference != edition.reference:
            raise review_changed()
        manuscript.validate(edition.manuscript, visible)
    else:
        edition = None
        if args.draft:
            raise Problem("manuscript_required", "아직 원고가 없습니다. Codex에서 이 기록을 이어서 작성하세요.", 3)
    review_ref = publication.REVIEW_MARK + pending.reference
    changed = None
    if args.input and not args.draft:
        changed = publication.revise(edition, entry, pending.scope, inputs, review_ref)
    result = {"operation": "wiki.reconstruct", "stage": "manuscript", "status": "review",
              "record": entry.summary(), "review_ref": review_ref, "security_review": _SECURITY_REVIEW,
              "message": "현재 검토 기록입니다. 원고 제출과 WIKI 저장은 별개입니다.",
              "action": f"oneploom reconstruct --draft {entry.id}",
              "mode": "documents" if entry.documents_requested else "requirements"}
    if withheld := inputs.checks.withheld:
        result["withheld"] = withheld
    if changed is not None and (edition is None or changed != edition.manuscript):
        result["manuscript"] = changed
        documents = document_drafts.validate_revision(connection, store, inputs, pending, result)
        result["removed_lines"] = publication.removed_lines(documents)
        if edition is None:
            entry = store.save_first(entry, {"scope": asdict(pending.scope), "manuscript": changed},
                                     unpublished=bool(documents))
            edition = store.load(entry)["feedback"]
        else:
            result["previous_removed_lines"] = publication.previous_removed_lines(
                edition.manuscript["pages"], changed["pages"])
            updated = replace(edition, revision=edition.revision + 1, manuscript=changed)
            store.save_feedback(entry, edition, updated, unpublished=bool(documents))
            edition = updated
        result.update(review_saved=True, record=entry.summary(), review_ref=publication.REVIEW_MARK + edition.reference)
    elif changed is not None:
        result["review_saved"] = False
    if edition:
        result.update(manuscript=edition.manuscript, revision=edition.revision)
    else:
        result.update(stage="materials", status="ready", message="선택한 자료를 읽고 이 대화에서 원고를 작성하세요.")
    if (args.review or args.resume) and not args.input:
        # 경로와 제외 조건은 원문 재확인에만 쓴다. 대화에는 아래 자료 목록으로 실제 범위를 알린다.
        result["scope"] = {"features": pending.scope.features, "documents": pending.scope.documents,
                           "max_documents": pending.scope.max_documents, "change_limit": pending.scope.change_limit}
        result["targets"] = manuscript.destinations(inputs.materials.sources, vars(pending.scope),
                                                    entry.documents_requested)
        result["sources"] = [{**{k: v for k, v in s.items() if k != "text"}, "last": source_lines(s).stop - 1}
                             for s in visible]
        publication.mark_read_only(result["sources"], pending.scope.features, entry.documents_requested)
    if edition and (args.review or args.resume):
        result = publication.review_context(result, inputs.review_sources, pending.scope, entry.documents_requested)
    return result, 0


def run(connection, args, plan, inputs, store, chat, context, *, recheck=None):
    inputs.materials.require_code()
    scope = ReviewScope.capture(store, inputs.inventory, args)
    if scope is None or any(suspect_text(ref["scope"]) or suspect_text(ref["section"])
                            for source in inputs.materials.sources for ref in source["references"]):
        raise Problem("sensitive_reference", "경로와 문서 연결의 민감한 정보를 확인한 뒤 다시 선택하세요.", 3)
    source_ref = inputs.source_reference(store, plan)
    parent = None
    if args.recheck:
        if not recheck or not recheck.record.received:
            raise Problem("review_not_found", "추가 검토할 원고를 찾지 못했습니다. --review로 확인하세요.", 3)
        parent = recheck.record
        if (replace(recheck.scope, max_documents=args.max_documents) != ReviewScope(**scope)
                or parent.source_ref != source_ref and not inputs.before_publication(store, plan, parent, connection.wiki_root)):
            raise _changed()

    choice = plan["analysis"]
    transfer = [choice["model_id"], choice["model"], choice["effort"], choice["authentication"],
                context.account_key if context else None, args.forwarded]
    ref = manuscript.fingerprint(["conversation", source_ref, scope, args.full, transfer, args.recheck])
    approval = manuscript.fingerprint([ref, chat.key if chat else None])
    # 동의는 이번에 실제로 열 수 있는 자료의 종류에만 적용한다.
    history = inputs.changes.limit if args.full and inputs.changes and inputs.changes.parts else None
    permission = manuscript.fingerprint([transfer, args.full, history])
    continuing = bool(chat and chat.approved_policy in (
        permission, manuscript.fingerprint([transfer, True, MAX_HISTORY_LIMIT])))
    supplied = args.approve_analysis or args.continue_analysis
    if supplied and (supplied != approval or args.continue_analysis and not continuing):
        raise _changed()
    if not supplied:
        notice = _consent(plan, inputs, args, approval, chat, continuing)
        if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
            return notice, 0 if continuing else 3
        display_consent(notice)
        if not confirm(sys.stdin, sys.stdout, "일반 Codex 대화에서 이 범위를 복원할까요?", default=False)[1]:
            raise Problem("user_cancelled", "복원을 취소했습니다. 원문과 WIKI는 그대로입니다.", 4)

    inputs.check_current(store.root, connection, args.feature)
    entry = next((r for r in store.records(source_ref) if r.input_ref == ref), None)
    if not entry and not parent:
        published = store.latest_publication(ReviewScope(**scope), args.full)
        if published:
            candidate, saved = published
            original = inputs.before_publication(store, plan, candidate, connection.wiki_root)
            if original and candidate.input_ref == manuscript.fingerprint(
                    ["conversation", candidate.source_ref, asdict(saved), args.full, transfer, None]):
                entry = candidate
    reused = entry is not None
    entry = store.open_request(ref, source_ref, choice, scope=scope, full=args.full, parent=parent,
                               existing=entry, chat=chat if not continuing else None, permission=permission)
    if not args.json:
        return publication.terminal(store.root, connection, args, entry.id, selection=choice)
    return {"operation": "wiki.reconstruct", "stage": "materials", "status": "ready",
            "record": entry.summary(), "reused": reused,
            "message": f"기록 {entry.id}의 자료와 원고를 --review {entry.id} --json으로 확인하세요. "
                       "별도 모델은 호출하지 않았습니다."}, 0
