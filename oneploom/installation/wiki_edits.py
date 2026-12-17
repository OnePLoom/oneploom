"""같은 분석에서 승인한 문서 반영 이력을 원문 대조에 연결한다."""

from dataclasses import dataclass, replace
import json
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from ..errors import Problem
from ..plans.models import DecisionRequest, PlanChange, PlanUnit, TaskPlan, VerificationPlan
from ..plans.review import read_review, save_review
from ..plans.store import prepare_plan
from ..platforms.windows.files import FileObservation, observe_stream, protected_file
from ..state.database import inspect_database
from ..wiki.registration import MAP_CHANGE, REQUIREMENTS_PATH
from ..wiki.screening import MAX_INPUT_BYTES
from .edit_records import EditPhase, FileEditJournal, observation
from .editing import read_before_image


def _read_backup(journal, intent, progress):
    try:
        return read_before_image(journal, intent, progress)
    except Problem as error:
        if error.reason != "file_access_denied":
            raise
        raise Problem("wiki_backup_access_denied", "수정 전 사본을 열 수 없습니다. 문서를 저장했던 "
                      "Windows 계정으로 같은 기록을 다시 확인하세요. 사본은 그대로 두세요.", 3) from error


def _source_changed():
    return Problem("resume_source_changed", "복원으로 저장한 문서와 현재 원문이 다릅니다. 문서와 검토 의견을 "
                   "보존했습니다. 현재 내용과 달라진 범위를 확인한 뒤 요구사항을 다시 검토하세요.", 3)


@dataclass(frozen=True)
class DocumentHistory:
    awaiting_registration = False
    first: FileEditJournal
    intent: dict
    progress: dict
    latest: FileObservation
    answers: dict
    registrations: frozenset[tuple[str, str, str, tuple[str, ...]]]

    def original(self, current, body=None):
        """현재 문서를 되돌리지 않고 원래 분석 시점의 인용만 검증한다."""
        if current != self.latest:
            raise _source_changed()
        if self.intent["before"] is None:
            return None
        if observation(self.intent["before"]).size > MAX_INPUT_BYTES:
            raise _source_changed()
        return _read_backup(self.first, self.intent, self.progress)


@dataclass(frozen=True)
class InterruptedAmendment:
    journal: FileEditJournal
    request: dict
    intent: dict
    progress: dict

    def inspect(self):
        """원문이면 같은 승인으로 재검토하고, 저장·복원된 파일은 결과만 마무리한다."""
        intent = self.intent
        phase = EditPhase(self.progress["phase"])
        before = observation(intent["before"])
        path = Path(intent["target_root"]) / intent["path"]
        with protected_file(path, read_shared=True) as stream:
            actual, _ = observe_stream(stream, path)
        if (actual.file_id, actual.identity) != (before.file_id, before.identity):
            raise _source_changed()
        if phase in (EditPhase.WRITING, EditPhase.RESTORING):
            _read_backup(self.journal, intent, self.progress)
            if phase == EditPhase.WRITING and (actual.sha256, actual.size) == (
                    intent["after_sha256"], intent["after_size"]):
                return EditPhase.APPLIED
            if actual != before:
                backup = ".oneploom/state/" + self.progress["directory"] + "/before"
                raise Problem("edit_recovery_required",
                              f"일부 저장 또는 후속 편집일 수 있습니다. 현재 WIKI의 {intent['path']} 파일을 별도로 "
                              f"보존하고 프로젝트의 {backup} 사본과 비교하세요. 직접 수정한 내용을 덮지 마세요. "
                              "원래 내용으로 되돌리기로 결정했다면 같은 파일에 원문을 저장한 뒤 "
                              f"--draft {self.request['analysis_id']}로 다시 확인하세요.", 3)
            if phase == EditPhase.RESTORING:
                return EditPhase.RESTORED
        if actual != before or phase not in (EditPhase.PREPARING, EditPhase.READY, EditPhase.WRITING):
            raise _source_changed()
        return None

    def matches(self, request, detail):
        expected = {**detail, "path": str(PureWindowsPath(detail["path"]))}
        return request == self.request and all(self.intent.get(k) == v for k, v in expected.items())


@dataclass(frozen=True)
class InterruptedRegistration:
    awaiting_registration = True
    document: InterruptedAmendment
    index: InterruptedAmendment
    saved: FileObservation | None

    def original(self, current, body=None):
        """이번 승인으로 직접 만든 본문만 이전 분석 입력에서 뺀다."""
        if not self.saved:
            self._check_created(self.document, current)
        elif self.saved != current:
            raise _source_changed()
        return None

    @staticmethod
    def _check_created(edit, current):
        created = edit.progress.get("created")
        if current is None and not created:
            return
        if current is None or not created:
            raise _source_changed()
        first = observation(created)
        if (current.file_id, current.identity) != (first.file_id, first.identity):
            raise _source_changed()
        if current != first and (current.sha256, current.size) != (edit.intent["after_sha256"], edit.intent["after_size"]):
            raise _source_changed()

    def index_before(self, current, body):
        edit = self.index
        if not edit.intent["before"]:
            self._check_created(edit, current)
            return None, None
        before = observation(edit.intent["before"])
        if current == before:
            return before, body
        if (current is None or edit.progress["phase"] != EditPhase.WRITING
                or (current.identity, current.file_id) != (before.identity, before.file_id)
                or (current.sha256, current.size) != (edit.intent["after_sha256"], edit.intent["after_size"])):
            raise _source_changed()
        return before, _read_backup(edit.journal, edit.intent, edit.progress)


def _registration(db, store, state, rows):
    """한 승인 안의 두 파일을 함께 확인한다. 첫 파일만 저장돼도 작업은 미완료다."""
    if len(rows) != 2 or rows[0][0] != rows[1][0] or rows[0][1] != "requirements":
        raise _source_changed()
    edits = []
    for attempt, change, raw_intent, progress, _, request in rows:
        journal = FileEditJournal(state, store.db_id, attempt, change)
        intent = json.loads(raw_intent)
        journal.check_approval(db, store.root, intent)
        edits.append(InterruptedAmendment(journal, json.loads(request), intent, json.loads(progress)))
    saved = json.loads(rows[0][4]) if rows[0][4] else None
    if saved and saved["status"] != EditPhase.APPLIED:
        raise _source_changed()
    return InterruptedRegistration(*edits, observation(saved["file"]) if saved else None)


@dataclass(frozen=True)
class BatchSource:
    """검토한 원문과 이번 묶음 직전 원문이 다른 경우에도 두 시점을 분리한다."""

    edit: InterruptedAmendment
    saved: FileObservation | None
    previous: DocumentHistory | None

    @property
    def awaiting_registration(self):
        return not self.edit.intent["before"]

    def before(self, current, body):
        intent = self.edit.intent
        if self.saved and self.saved != current:
            raise _source_changed()
        if not intent["before"]:
            InterruptedRegistration._check_created(self.edit, current)
            return None, None
        first = observation(intent["before"])
        if current == first and not self.saved:
            return first, body
        if (not current or (current.identity, current.file_id) != (first.identity, first.file_id)
                or (current.sha256, current.size) != (intent["after_sha256"], intent["after_size"])
                or self.edit.progress["phase"] not in (EditPhase.WRITING, EditPhase.APPLIED)):
            raise _source_changed()
        return first, _read_backup(self.edit.journal, intent, self.edit.progress)

    def original(self, current, body=None):
        before, body = self.before(current, body)
        if self.previous:
            return self.previous.original(before)
        return body


@dataclass(frozen=True)
class InterruptedBatch:
    entries: dict

    def resume(self, request, files):
        if list(files) != list(self.entries):
            raise _source_changed()
        for key, source in self.entries.items():
            if not source.edit.matches(request, files[key].detail):
                raise _source_changed()
        return tuple(src.edit.journal for src in self.entries.values())


def _batch(db, store, state, rows, histories):
    entries = {}
    for attempt, change, raw, progress, result, request in rows:
        journal = FileEditJournal(state, store.db_id, attempt, change)
        intent = json.loads(raw)
        journal.check_approval(db, store.root, intent)
        edit = InterruptedAmendment(journal, json.loads(request), intent, json.loads(progress))
        saved = json.loads(result) if result else None
        if saved and saved["status"] != EditPhase.APPLIED:
            raise _source_changed()
        path = PureWindowsPath(intent["path"])
        source = BatchSource(edit, observation(saved["file"]) if saved else None, histories.get(path))
        entries[change] = source
        if change != MAP_CHANGE and (intent["before"] or "created" in edit.progress or saved):
            histories[path] = source
    return InterruptedBatch(entries)


def document_history(store, record, *, draft=False):
    """처음 승인한 사본부터 마지막 재읽기까지 연속된 경우에만 묶는다."""
    state = store.root / ".oneploom" / "state"
    histories = {}
    interrupted = None
    with inspect_database(state / "state.db") as db:
        if db.execute("SELECT db_id FROM metadata").fetchone() != (store.db_id,):
            raise _source_changed()
        rows = db.execute(
            "SELECT f.attempt_id,f.change_id,f.intent_json,f.progress_json,f.result_json,t.request_json "
            "FROM file_edits f JOIN attempts a ON a.id=f.attempt_id JOIN tasks t ON t.id=a.task_id "
            "WHERE json_extract(t.request_json,'$.operation')='wiki.reconstruct' "
            "AND json_extract(t.request_json,'$.analysis_id')=? AND json_extract(t.request_json,'$.analysis_ref')=? "
            "ORDER BY f.rowid", (record.id, record.input_ref)).fetchall()
        batch = []
        if draft and rows and rows[-1][4] is None and json.loads(rows[-1][5]).get("document_batch"):
            start = next(i for i, row in enumerate(rows) if row[0] == rows[-1][0])
            rows, batch = rows[:start], rows[start:]
        elif draft and rows and rows[-1][1] == MAP_CHANGE and rows[-1][4] is None:
            interrupted = _registration(db, store, state, rows[-2:])
            if interrupted.saved or "created" in interrupted.document.progress:
                histories[PureWindowsPath(REQUIREMENTS_PATH)] = interrupted
            rows = rows[:-2]
        for attempt, change, raw_intent, raw_progress, raw_result, request in rows:
            journal = FileEditJournal(state, store.db_id, attempt, change)
            intent = json.loads(raw_intent)
            if interrupted:
                raise _source_changed()
            if raw_result is None:
                journal.check_approval(db, store.root, intent)
                if not draft or change != "requirements" or not intent["before"]:
                    raise Problem("document_write_pending", "완료를 확인하지 못한 문서 저장이 있습니다. "
                                  f"oneploom reconstruct --draft {record.id}로 저장 상태부터 확인하세요.", 3)
                previous = histories.get(PureWindowsPath(intent["path"]))
                if previous and observation(intent["before"]) != previous.latest:
                    raise _source_changed()
                interrupted = InterruptedAmendment(journal, json.loads(request), intent, json.loads(raw_progress))
                continue
            result = json.loads(raw_result)
            if result["status"] == EditPhase.RESTORED:
                continue
            journal.check_approval(db, store.root, intent)
            latest = observation(result.get("file"))
            path = PureWindowsPath(intent["path"])
            if (result["status"] != EditPhase.APPLIED or intent["target"] != "wiki"
                    or (latest.sha256, latest.size) != (intent["after_sha256"], intent["after_size"])):
                raise _source_changed()
            if change == MAP_CHANGE:
                # 위치표는 문서 개수나 분석 원문에 포함하지 않는다.
                continue
            previous = histories.get(path)
            approved = json.loads(request)
            answers = (approved.get("answers", {}) if change == "requirements" else
                       approved.get("feature_answers", {}).get(change, {}))
            if previous is None:
                links = approved.get("registrations", ())
                registrations = frozenset((e["scope"], e["role"], e.get("section", ""), tuple(e.get("context", ()))) for e in links
                                          if PureWindowsPath(e["path"]) == path)
                histories[path] = DocumentHistory(journal, intent, json.loads(raw_progress), latest,
                                                  answers, registrations)
            elif observation(intent["before"]) == previous.latest:
                histories[path] = replace(previous, latest=latest, answers=previous.answers | answers)
            else:
                raise _source_changed()
        if batch:
            interrupted = _batch(db, store, state, batch, histories)
    return histories, interrupted


def approve_amendment(store, task, detail, evidence, *, index=None):
    files = {"requirements": detail}
    if index:
        files[MAP_CHANGE] = index
    return approve_documents(store, task, files, evidence)


def approve_documents(store, task, files, evidence):
    """모든 본문과 필요한 위치 연결의 승인·저장 기록을 같은 트랜잭션으로 준비한다."""
    task_id = str(uuid4())
    plan = TaskPlan(task_id, task_id + "-plan", task["target"], task["request"],
                    "검토한 WIKI 문서 반영", {}, {})
    changes = tuple(PlanChange(key, i, "modify" if detail["before"] else "create", detail)
                    for i, (key, detail) in enumerate(files.items()))
    unit = PlanUnit("requirements", "required", "not_required", "not_required",
                    {"reason": "승인한 문서와 필요한 위치 연결의 저장. 상세 복원 완료는 별도 판단"}, changes)
    checks = VerificationPlan(task_id + "-checks", "승인한 문서의 적용과 재읽기", {}, {}, ())
    decision = task_id + "-decision"
    with store.document_transaction(task["request"]) as db:
        prepare_plan(db, plan, revision=0, verification=checks, units=(unit,))
        review = read_review(db, [task_id], operation="wiki.reconstruct")
        save_review(db, review, [DecisionRequest(decision, task_id, plan.plan_id)],
                    decision="approved", evidence=evidence)
        return tuple(FileEditJournal.start_in_transaction(db, store.root, review, decision_id=decision,
                                                          change_id=change.id) for change in changes)
