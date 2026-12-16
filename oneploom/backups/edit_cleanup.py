"""해제된 하네스의 원본 사본만 승인 목록에 따라 정리한다."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from ..errors import Problem
from ..platforms.windows.files import (directory_identity, observe_file, prepared_file_removal,
                                      protected_directory, remove_empty_directory)
from ..platforms.windows.metadata import check_data_streams
from ..projects.store import read_settings
from ..state import cleanup
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from . import edit_inventory as inventory


@dataclass(frozen=True)
class Review:
    plan: inventory.Plan
    progress: cleanup.Progress | None
    files: list[dict]
    history: list[dict]


def _folder(state, item):
    folder = state / item.directory
    if directory_identity(folder) != item.directory_id:
        raise inventory.changed()
    return folder


def _inspect(state, item, *, resuming):
    path = _folder(state, item) / "before"
    try:
        if observe_file(path) != item.file:
            raise inventory.changed()
    except Problem as error:
        if resuming and error.reason == "file_not_found":
            return "absent"
        raise
    check_data_streams(path)
    return "present"


def _context(path, db_id, project_id):
    return {"database": db_id, "project": project_id,
            "root": directory_identity(path.parent.parent.parent, operating_root=True),
            "state": directory_identity(path.parent)}


def review(path, db_id, project_id):
    context = _context(path, db_id, project_id)
    with inspect_database(path) as db:
        plan, progress = inventory.select(db, context)
        history = [{"id": row[0], "count": row[1],
                    "status": "cancelled" if row[6] != "approved" else "completed" if row[9] == "ended" else "pending"}
                   for row in inventory.history(db)]
    files = []
    for item in plan.copies:
        if progress and item.artifact in progress.completed:
            state = "completed"
        else:
            state = _inspect(path.parent, item, resuming=bool(progress))
        files.append({"path": item.path, "bytes": item.file.size, "state": state, **item.impact})
    return Review(plan, progress, files, history)


@contextmanager
def _prepared(state, plan, previous):
    """모든 남은 파일을 확정 전에 연다. 다른 이름이나 새 파일을 대상에 추가하지 않는다."""
    with ExitStack() as stack:
        handles = {}
        for item in plan.copies:
            if previous and item.artifact in previous.completed:
                continue
            folder = state / item.directory
            stack.enter_context(protected_directory(folder))
            target = _folder(state, item) / "before"
            handle = stack.enter_context(ExitStack())
            try:
                remove = handle.enter_context(prepared_file_removal(target, expected=item.file))
            except Problem as error:
                if not previous or error.reason != "file_not_found":
                    raise
            else:
                handles[item.artifact] = remove, handle
        yield handles


def _check(db, plan, previous):
    current, progress = inventory.select(db, plan.context)
    if current != plan or progress != previous:
        raise inventory.changed()


def _claim(path, plan, previous, channel):
    with inspect_database(path) as db:
        _check(db, plan, previous)
    details = {"operation": "edit_cleanup", "detached": sorted({c.impact["detachment"] for c in plan.copies})}
    with cleanup.assessment(path.parent, plan, details) as (attempt, digest), cleanup.write(path, plan) as db:
        _check(db, plan, previous)
        current = previous or plan.approve(db, channel)
        return cleanup.begin(db, plan, current, attempt, digest)


def _verify_attempt(db, plan, progress):
    current, latest = inventory.select(db, plan.context)
    if (current != plan or not latest or latest.attempt_id != progress.attempt_id
            or latest.decision_id != progress.decision_id):
        raise inventory.changed()
    return latest.completed


def apply(path, review, channel):
    plan, previous = review.plan, review.progress
    if not plan.copies or (previous is None) != (channel is not None):
        raise inventory.changed()
    # 대화형 확인 동안에는 운영 루트와 상태 폴더의 핸들을 유지하지 않는다.
    if _context(path, plan.context["database"], plan.context["project"]) != plan.context:
        raise inventory.changed()
    with _prepared(path.parent, plan, previous) as handles:
        progress = _claim(path, plan, previous, channel)
        for item in plan.copies:
            if item.artifact in progress.completed:
                continue
            with inspect_database(path) as db:
                if item.artifact in _verify_attempt(db, plan, progress):
                    raise inventory.changed()
            cleanup.remove(path, plan, progress, item.artifact, path.parent / item.path, handles.get(item.artifact))

    # 파일별 관측이 먼저다. 낯선 자식이 있으면 그대로 두고 상위 폴더를 지우지 않는다.
    for item in plan.copies:
        folder = path.parent / item.directory
        try:
            with protected_directory(folder):
                if directory_identity(folder) != item.directory_id or any(folder.iterdir()):
                    continue
            remove_empty_directory(folder, expected_identity=item.directory_id)
        except Problem as error:
            if error.reason != "file_not_found":
                raise
    with cleanup.write(path, plan) as db:
        completed = _verify_attempt(db, plan, progress)
        if len(completed) != len(plan.copies):
            raise inventory.changed()
        cleanup.end(db, progress)


def cancel(path, db_id, project_id):
    # 파일이 바뀌어 재개가 막힌 경우에도 추가 제거를 중지할 수 있다.
    with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
        read_settings(db, root=path.parent.parent.parent, project_id=project_id)
        saved = inventory.pending(db)
        if not saved:
            raise Problem("cleanup_not_pending", "중단된 사본 정리가 없습니다.", 3)
        progress, _, manifest, impact = saved
        cleanup.cancel(db, progress, manifest, impact)
        cleanup.end(db, progress)
