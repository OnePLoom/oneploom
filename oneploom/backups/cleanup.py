"""선택한 등록본 하나의 삭제 승인과 중단 뒤 재대조를 같은 경로로 처리한다."""

from dataclasses import asdict, dataclass

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_directory
from ..state import cleanup
from ..state.database import inspect_database
from . import archive, cleanup_records as journal, inventory, records


@dataclass(frozen=True)
class Review:
    plan: journal.Plan
    progress: cleanup.Progress | None
    target: records.Request
    survivor: records.Request
    retained: inventory.Inventory


def _registrations(db, key, previous):
    target = next(records.registered(db, key, include_retired=previous is not None), None)
    if not target:
        raise Problem("backup_not_registered", "등록이 확인된 백업만 정리할 수 있습니다. "
                      "oneploom backup list에서 대상 ID를 확인하세요.", 3)
    keep_id = previous.impact["retained"] if previous else None
    survivor = next(records.registered(db, keep_id), None)
    if not survivor or survivor[0].id == key:
        raise Problem("backup_protected", "가장 최근 등록본은 보존합니다. 새 백업이 필요하면 "
                      "oneploom backup create 후 이전 백업을 선택하세요.", 3)
    journal.require_unused(db, key)
    return target, survivor


def _context(path, key, db_id, project_id):
    return {"target": key, "database": db_id, "project": project_id,
            "root": directory_identity(path.parent.parent.parent, operating_root=True),
            "backups": directory_identity(path.parent / "backups")}


def review(path, key, db_id, project_id):
    with inspect_database(path) as db:
        saved = journal.load(db, key)
        previous, progress = saved or (None, None)
        target, survivor = _registrations(db, key, previous)
    context = _context(path, key, db_id, project_id)
    if previous and context != previous.context:
        raise inventory.changed()
    try:
        retained = inventory.inspect(path.parent, survivor, db_id, project_id)
    except (Problem, OSError) as error:
        raise Problem("backup_survivor_failed", "남길 백업의 복원을 확인하지 못했습니다. 정리를 중단했습니다. "
                      f"oneploom backup verify {survivor[0].id}로 원인을 확인하세요.", 3) from error
    impact = {"retained": survivor[0].id, "manifest": survivor[1],
              "contents": cleanup.digest(asdict(retained)), "lost": target[0].created}
    if previous:
        if impact != previous.impact:
            raise inventory.changed()
        plan = previous
    else:
        selected = inventory.inspect(path.parent, target, db_id, project_id)
        folder = path.parent / "backups" / key
        with archive.open_archive(folder, target[0]):
            inventory.check_tree(folder, selected, set(), resuming=False)
        plan = journal.Plan(context, selected, impact)
    return Review(plan, progress, target[0], survivor[0], retained)


def _claim(path, review, channel):
    plan = review.plan
    # 터미널의 승인 대기 동안 정리 범위나 의존이 바뀌면 시도 자료도 만들지 않는다.
    with inspect_database(path) as db:
        _check_registrations(db, review)
    details = {"backup": plan.target, "retained": plan.impact["retained"],
               "retained_manifest": plan.impact["manifest"], "restore": "verified"}
    with cleanup.assessment(path.parent, plan, details) as (attempt, digest), cleanup.write(path, plan) as db:
        _check_registrations(db, review)
        return journal.claim(db, plan, review.progress, channel, attempt, digest)


def _check_registrations(db, review):
    plan = review.plan
    target, survivor = _registrations(db, plan.target, plan if review.progress else None)
    if (target[0] != review.target or survivor[0] != review.survivor or survivor[1] != plan.impact["manifest"]):
        raise inventory.changed()


def _remove_files(path, plan, progress, folder, handles):
    for name in sorted(plan.inventory.files, key=lambda value: (value == "manifest.json", value)):
        if name in progress.completed:
            continue
        with inspect_database(path) as db:
            journal.check_attempt(db, plan, progress)
        cleanup.remove(path, plan, progress, name, folder / name, handles.get(name))


def apply(path, review, channel):
    plan = review.plan
    if (review.progress is None) != (channel is not None):
        raise inventory.changed()
    parent = path.parent / "backups"
    folder = parent / plan.target
    completed = review.progress.completed if review.progress else frozenset()
    with protected_directory(parent), inventory.retained(parent / review.survivor.id,
                                                        review.survivor, review.retained):
        if directory_identity(parent) != plan.context["backups"]:
            raise inventory.changed()
        try:
            folder.lstat()
        except FileNotFoundError:
            # 마지막 빈 폴더를 제거한 직후 종료된 경우에는 완료 기록만 남긴다.
            if not review.progress or completed != plan.inventory.files.keys():
                raise inventory.changed()
            progress = review.progress
        else:
            with inventory.removals(folder, review.target, plan.inventory, completed,
                                    resuming=bool(review.progress)) as handles:
                progress = _claim(path, review, channel)
                _remove_files(path, plan, progress, folder, handles)
            inventory.remove_directories(folder, plan.inventory)
        with cleanup.write(path, plan) as db:
            journal.finish(db, plan, progress)


def cancel(path, key):
    with inspect_database(path) as db:
        saved = journal.load(db, key)
    if not saved:
        raise Problem("cleanup_not_pending", "중단된 정리가 없습니다. oneploom backup list에서 상태를 확인하세요.", 3)
    plan, progress = saved
    with cleanup.write(path, plan) as db:
        journal.finish(db, plan, progress, cancel=True)
