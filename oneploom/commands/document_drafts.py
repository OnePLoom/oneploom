"""한 분석에서 승인할 본문과 위치 연결을 모으고 저장이 끝난 파일을 건너뛴다."""

from dataclasses import replace
from pathlib import PureWindowsPath

from ..errors import Problem
from ..installation.editing import apply_file_edit
from ..installation.wiki_edits import BatchSource, approve_documents, document_history
from ..platforms.windows.files import protected_root, read_observed_file
from ..wiki import completion
from ..wiki.mapping import registered_entries
from ..wiki.registration import MAP_PATH, MAP_CHANGE
from ..wiki.screening import MAX_INPUT_BYTES
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceStatus, check_wiki_destinations
from . import drafts, publication


def _changed():
    return Problem("draft_changed", "분석이나 원문, 대상 문서가 달라졌습니다. 기존 자료를 보존했습니다. "
                   "--draft 번호로 현재 변경안과 미완료 저장을 대조하세요.", 3)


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

    def verify_links(self):
        allowed = {PureWindowsPath(e.path) for e in self.inputs.inventory.entries
                   if e.root == "wiki" and e.status == SourceStatus.AVAILABLE}
        entries, _ = registered_entries(self.wiki, allowed_maps=allowed | {PureWindowsPath(MAP_PATH)})
        actual = {(e.role, e.scope, e.path, e.section, e.context) for e in entries
                  if e.root == "wiki" and e.source == MAP_PATH}
        if any((e["role"], e["scope"], e["path"], e.get("section"), tuple(e.get("context", ()))) not in actual
               for e in self.links):
            raise _changed()


def validate_revision(connection, store, inputs, task, result):
    """저장할 수 없는 구간을 답변으로 받으면 기존 대화의 판본을 유지한다."""
    with protected_root(store.root), protected_root(connection.wiki_root):
        histories, interrupted = document_history(store, task.record)
        preview = Preview(store, connection.wiki_root, task, inputs, histories, interrupted)
        plan = publication.prepare(preview, result, _map_source)
        inputs.check_current(store.root, connection, task.scope.features)
    return plan["documents"]


def run(connection, args, store, inputs, task, result, histories, interrupted):
    root, wiki = store.root, connection.wiki_root
    with protected_root(root), protected_root(wiki):
        preview = Preview(store, wiki, task, inputs, histories, interrupted)
        plan = publication.prepare(preview, result, _map_source)
    if not args.apply:
        return plan, 0
    if not preview.files:
        if args.input:
            raise _changed()
        return plan, 0
    evidence = drafts.approval(plan, args, display=publication.display)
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
    plan["completion"] = completion.outcome(result, result["completion"], phase="applied")
    return plan, 0
