"""같은 분석에서 승인한 문서 반영 이력을 원문 대조에 연결한다."""

from dataclasses import dataclass, replace
import json
from pathlib import PureWindowsPath

from ..errors import Problem
from ..platforms.windows.files import FileObservation
from ..state.database import inspect_database
from ..wiki.screening import MAX_INPUT_BYTES
from .edit_records import EditPhase, FileEditJournal, observation
from .editing import read_before_image


def _source_changed():
    return Problem("resume_source_changed", "복원으로 저장한 문서와 현재 원문이 다릅니다. 문서와 검토 의견을 "
                   "보존했습니다. 현재 내용과 달라진 범위를 확인한 뒤 요구사항을 다시 검토하세요.", 3)


@dataclass(frozen=True)
class DocumentHistory:
    first: FileEditJournal
    intent: dict
    progress: dict
    latest: FileObservation

    def original(self, current):
        """현재 문서를 되돌리지 않고 원래 분석 시점의 인용만 검증한다."""
        if current != self.latest:
            raise _source_changed()
        if self.intent["before"] is None:
            return None
        if observation(self.intent["before"]).size > MAX_INPUT_BYTES:
            raise _source_changed()
        return read_before_image(self.first, self.intent, self.progress)


def document_history(store, record):
    """처음 승인한 사본부터 마지막 재읽기까지 연속된 경우에만 묶는다."""
    state = store.root / ".oneploom" / "state"
    histories = {}
    with inspect_database(state / "state.db") as db:
        if db.execute("SELECT db_id FROM metadata").fetchone() != (store.db_id,):
            raise _source_changed()
        rows = db.execute(
            "SELECT f.attempt_id,f.change_id,f.intent_json,f.progress_json,f.result_json "
            "FROM file_edits f JOIN attempts a ON a.id=f.attempt_id JOIN tasks t ON t.id=a.task_id "
            "WHERE json_extract(t.request_json,'$.operation')='wiki.reconstruct' "
            "AND json_extract(t.request_json,'$.analysis_id')=? AND json_extract(t.request_json,'$.analysis_ref')=? "
            "ORDER BY f.rowid", (record.id, record.input_ref))
        for attempt, change, raw_intent, raw_progress, raw_result in rows:
            if raw_result is None:
                raise Problem("document_write_pending", "완료를 확인하지 못한 문서 저장이 있습니다. "
                              "이 작업의 저장 상태를 먼저 확인하세요. 원문과 의견은 보존했습니다.", 3)
            result = json.loads(raw_result)
            if result["status"] == EditPhase.RESTORED:
                continue
            journal = FileEditJournal(state, store.db_id, attempt, change)
            intent = json.loads(raw_intent)
            journal.check_approval(db, store.root, intent)
            latest = observation(result.get("file"))
            path = PureWindowsPath(intent["path"])
            if (result["status"] != EditPhase.APPLIED or intent["target"] != "wiki"
                    or (latest.sha256, latest.size) != (intent["after_sha256"], intent["after_size"])):
                raise _source_changed()
            previous = histories.get(path)
            if previous is None:
                histories[path] = DocumentHistory(journal, intent, json.loads(raw_progress), latest)
            elif observation(intent["before"]) == previous.latest:
                histories[path] = replace(previous, latest=latest)
            else:
                raise _source_changed()
    return histories
