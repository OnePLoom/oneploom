"""완성한 파일을 배치한 다음 대화 연결을 확정한다. 재개해도 외부 명령을 실행하지 않는다."""

from contextlib import ExitStack
from dataclasses import dataclass, replace
from uuid import uuid4

from ..errors import Problem
from .catalog import apply_changes, changed, changes, invalid, record_pending, task_path


DOCUMENTS = ("active.md", "scope.json")
OBSERVATIONS = ("marker.json", "precompact.json")


@dataclass(frozen=True)
class Entry:
    path: str
    before: str | None
    after: str | None
    empty: str | None

    def __post_init__(self):
        parts = self.path.split("/")
        if (parts[-1] not in DOCUMENTS + OBSERVATIONS or
                len(parts) != 1 and (len(parts) != 3 or self.path != task_path(parts[1]) + parts[-1])):
            raise invalid()

    def copy(self, operation, suffix):
        return f"{self.path}.{operation}.{suffix}"


class Batch:
    """변경할 파일과 확인만 필요한 판본을 분리한다. 본문은 이 호출의 메모리와 실제 파일에만 있다."""

    def __init__(self, workspace, previous):
        self.workspace = workspace
        self.previous = previous
        self.writes = {}
        self.guards = {}
        self.folders = {}
        self.create = set()
        self.retire = set()

    def watch(self, task, records):
        if not task.at_root:
            self.folders[task.id] = task.files["directory"]
        for name, record in records.items():
            self.guards[task.folder + name] = record.stamp

    def write(self, path, before, data, *, access=None):
        self.writes[path] = (before.stamp, data, access or before.access)
        self.guards.pop(path, None)

    def _prepare(self, target, operation, handles, reserved):
        entries, writers = [], []
        for path, (before, data, access) in self.writes.items():
            empty = after = None
            if data is not None:
                name = Entry(path, before, None, None).copy(operation, "new")
                empty, after, write = self.workspace.reserve(name, data, access, handles, reserved)
                writers.append(write)
            entries.append(Entry(path, before, after, empty))
        tasks = target.tasks.copy()
        stamps = {e.path: e.after for e in entries}
        for key, task in tasks.items():
            owned = task.files.copy()
            if key in self.create:
                owned["directory"] = self.folders[key]
            for name in DOCUMENTS + OBSERVATIONS:
                if task.folder + name in stamps:
                    owned[name] = stamps[task.folder + name]
            tasks[key] = replace(task, files=owned)
        index = target.index_stamp
        if not any(t.at_root for t in tasks.values()) and "active.md" in stamps:
            index = stamps["active.md"]
        return replace(target, index_stamp=index, tasks=tasks), entries, writers

    def commit(self, target, key, mode):
        operation = uuid4().hex
        try:
            return self._commit(target, key, mode, operation)
        except (Problem, OSError) as error:
            # 프로세스가 살아 있으면 실패한 저장의 임시 자료부터 대조한다. 확정된 연결은 되돌리지 않는다.
            state = self.workspace.load(None)
            if state.pending and state.pending["id"] == operation and state.pending["phase"] == "prepared":
                complete(self.workspace, state, cancel=True)
            if isinstance(error, OSError):
                raise Problem("followup_write_failed", "기록을 저장하지 못했습니다. 접근 권한과 남은 공간을 확인하세요.") from error
            raise

    def _commit(self, target, key, mode, operation):
        reserved = {}
        prepared = False
        try:
            with ExitStack() as handles:
                for task in sorted(self.create):
                    self.folders[task] = self.workspace.create_task(task_path(task), handles)
                target, entries, writers = self._prepare(target, operation, handles, reserved)
                delta = changes(self.previous, target)
                if (not entries and not delta["select"] and not delta["upsert"] and not delta["remove"]
                        and target.index_stamp == self.previous.index_stamp):
                    return self.previous
                pending = {"id": operation, "phase": "prepared", "version": self.workspace.version,
                           "directory": self.workspace.record_root,
                           "mode": mode, "task": key, "from": self.previous.current,
                           "session": (target.selection or self.previous.selection).session,
                           "title": (target.tasks.get(key) or self.previous.tasks[key]).title,
                           "entries": [vars(e) for e in entries], "guard": self.guards, "folders": self.folders,
                           "create": sorted(self.create), "retire": sorted(self.retire), "delta": delta}
                with self.workspace.write() as db:
                    record_pending(db, self.previous, pending)
                prepared = True
                reserved.clear()
                for write in writers:
                    write()
        finally:
            for name, stamp in reserved.items():
                if self.workspace.inspect(name).stamp == stamp:
                    self.workspace.remove(name, stamp)
            if not prepared:
                for task in self.create & self.folders.keys():
                    self.workspace.remove_empty(task_path(task), self.folders[task])
        complete(self.workspace, replace(self.previous, pending=pending))
        return replace(target, revision=operation)


def _ready(store, entry, operation):
    """대상, 이전 파일, 준비본이 이번 이동의 같은 지점인지 확인한다."""
    actual = store.inspect(entry.path).stamp
    old = store.inspect(entry.copy(operation, "old")).stamp
    new = store.inspect(entry.copy(operation, "new")).stamp
    if entry.empty and new == entry.empty and new != entry.after:
        raise Problem("followup_unwritten", "준비한 파일에 내용이 저장되기 전에 멈췄습니다. 기존 기록은 그대로입니다. "
                      "해당 저장을 취소한 뒤 원래 요청과 기록을 확인해 다시 저장하세요. 실행을 반복하지 마세요.", 3)
    if (actual, old, new) not in ((entry.before, None, entry.after), (None, entry.before, entry.after),
                                  (entry.after, entry.before, None)):
        raise changed()
    return actual


def _apply(store, previous, entries):
    pending = previous.pending
    operation = pending["id"]
    if pending["version"] != store.version:
        raise changed()
    with ExitStack() as handles:
        for path, expected in pending["guard"].items():
            Entry(path, None, None, None)
            if store.inspect(path, hold=handles).stamp != expected:
                raise changed()
        # 먼저 모든 판본을 확인한다. 준비가 덜 됐으면 원본 하나도 옮기지 않는다.
        for entry in entries:
            _ready(store, entry, operation)
        for entry in entries:
            now = _ready(store, entry, operation)
            if now != entry.after:
                if now:
                    store.move(entry.path, entry.copy(operation, "old"), entry.before)
                if entry.after:
                    store.move(entry.copy(operation, "new"), entry.path, entry.after)
            if store.inspect(entry.path, hold=handles).stamp != entry.after:
                raise changed()
        applied = dict(pending, phase="applied")
        with store.write() as db:
            record_pending(db, previous, applied)
            apply_changes(db, pending["delta"], operation)
    return replace(previous, revision=operation, pending=applied)


def _undo(store, entries, operation):
    """기존 기록을 모두 돌려놓기 전에는 새로 준비한 사본도 지우지 않는다."""
    for entry in reversed(entries):
        if not entry.before:
            continue
        old = entry.copy(operation, "old")
        new = entry.copy(operation, "new")
        actual = store.inspect(entry.path).stamp
        original = store.inspect(old).stamp
        if original == entry.before and actual in (None, entry.after):
            if actual:
                store.move(entry.path, new, actual)
            store.move(old, entry.path, original)
        elif not original and actual and (actual == entry.before or
                                         actual != entry.after and (not entry.after or store.exists(new))):
            # 아직 교체하지 않은 원본에는 사용자의 편집이 있을 수 있다.
            continue
        else:
            raise Problem("followup_restore_conflict", f"{entry.path}의 이전 기록을 확인할 수 없습니다. "
                          "기존 파일과 보관 위치를 확인한 뒤 취소를 이어 가세요.", 3)
    retained = []
    for entry in reversed(entries):
        if not entry.before and entry.after:
            actual = store.inspect(entry.path).stamp
            if actual == entry.after:
                store.remove(entry.path, actual)
            elif actual:
                retained.append(entry.path)
        new = entry.copy(operation, "new")
        candidate = store.inspect(new).stamp
        if candidate:
            if candidate in (entry.after, entry.empty):
                store.remove(new, candidate)
            else:
                retained.append(new)
    return retained


def complete(store, previous, *, cancel=False):
    """확인한 전환 한 건만 마친다. 연결 반영 뒤에는 응답을 잃어도 옛 선택으로 되돌리지 않는다."""
    pending = previous.pending
    operation = pending["id"]
    task_path(operation)
    store.check_task("", pending["directory"])
    # 적용, 취소, 정리 모두 같은 폴더에서만 이어 간다. 정리 직후 종료됐다면
    # 이미 비워서 제거한 폴더만 없어도 된다.
    retired = {"cancelling": pending["create"], "applied": pending["retire"]}.get(pending["phase"], ())
    for key, identity in pending["folders"].items():
        folder = task_path(key)
        if key not in retired or store.exists(folder):
            store.check_task(folder, identity)
    entries = [Entry(**item) for item in pending["entries"]]
    if pending["phase"] == "prepared":
        if cancel:
            with store.write() as db:
                record_pending(db, previous, dict(pending, phase="cancelling"))
            previous = replace(previous, pending=dict(pending, phase="cancelling"))
        else:
            previous = _apply(store, previous, entries)
    phase = previous.pending["phase"]
    if phase == "cancelling":
        retained = _undo(store, entries, operation)
        remove = pending["create"]
    elif phase == "applied" and previous.revision == operation:
        retained = []
        for entry in entries:
            old = entry.copy(operation, "old")
            actual = store.inspect(old).stamp
            if actual:
                if actual == entry.before and store.inspect(entry.path).stamp == entry.after:
                    store.remove(old, actual)
                else:
                    retained.append(old)
        remove = pending["retire"]
    else:
        raise invalid()
    for key in remove:
        store.remove_empty(task_path(key), pending["folders"][key])
    with store.write() as db:
        record_pending(db, previous, None)
    return {"status": "cancelled" if phase == "cancelling" else "applied", "preserved": retained}
