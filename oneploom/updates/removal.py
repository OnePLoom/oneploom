"""승인한 생성 파일은 해제 확인까지 같은 볼륨에 보관하고 확인한 파일만 정리한다."""

from contextlib import ExitStack
from hashlib import sha256

from ..harness import bundle
from ..harness.integration import read_source
from ..platforms.windows.files import FileObservation, place_verified_file, prepared_file_removal
from ..platforms.windows.metadata import check_data_streams
from .detach import conflict, present, remaining_asset


def _location(plan, task, name):
    key = sha256((task + "/" + name).encode()).hexdigest()
    return plan.origin.database.parent / ("detach-" + key)


def moved(root, plan, pending, name):
    """이동 후 기록 전에 멈춘 경우도 두 위치를 대조한다. 어느 쪽도 추측으로 덮지 않는다."""
    location = _location(plan, pending.task, name)
    held, _ = read_source(location.parent, location.name)
    step = pending.steps.get(name)
    expected = plan.observed[name]
    if not present(root / name):
        if step not in ("writing", "written", "undoing") or not (held == expected or pending.cleaning and not held):
            raise conflict(name)
        return True
    if held or step == "written" or (pending.cleaning and name != bundle.NOTICE):
        raise conflict(name)
    if read_source(root, name)[0] != expected:
        raise conflict(name)
    return False


def move(root, journal, name, *, undo):
    path = root / name
    held = _location(journal.plan, journal.task, name)
    source, target = (held, path) if undo else (path, held)
    expected = FileObservation(**journal.plan.observed[name])
    check_data_streams(source)
    journal.event("undoing" if undo else "writing", path=name)
    placed = place_verified_file(source, target, expected=expected)
    if placed != expected:
        raise conflict(name)
    journal.event("undone" if undo else "written", path=name)


def cleanup(root, journal, *, deferred, continuing):
    """정리 시작을 기록하기 전에는 전체 복원이 가능하다. 시작 뒤에는 남은 정리만 이어간다."""
    with ExitStack() as stack:
        removals = {}
        for name, target in journal.plan.after.items():
            if target is not None:
                continue
            location = root / name if name == deferred else _location(journal.plan, journal.task, name)
            if continuing and name != deferred and not present(location):
                continue
            expected = FileObservation(**journal.plan.observed[name])
            removals[name] = stack.enter_context(prepared_file_removal(location, expected=expected))
        if not continuing:
            journal.event("cleaning")
        remove_notice = removals.pop(bundle.NOTICE, None)
        for remove in removals.values():
            remove()
        if remove_notice:
            if deferred:
                journal.event("writing", path=deferred)
            # 처음에 비었던 경로와 이미 옮긴 자리에 새 파일이 생길 수 있다.
            asset = remaining_asset(root, bundle.ALL_FILES)
            if asset:
                raise conflict(asset)
            remove_notice()
    if deferred:
        if present(root / deferred):
            raise conflict(deferred)
        journal.event("written", path=deferred)
