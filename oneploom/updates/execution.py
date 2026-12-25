"""한 요청의 승인·실제 상태와 파일별 의도를 맞춘 뒤 단위별 반영 또는 역순 복원을 진행한다."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass
from hashlib import sha256

from ..errors import Problem
from ..harness import bundle
from ..harness.integration import read_source
from ..plans.validation import json_object
from ..platforms.windows.files import (FileObservation, UnstableFileLink, candidate_file, directory_identity,
                                      observe_stream, prepared_file_removal, protected_file, protected_root,
                                      write_verified)
from ..platforms.windows.ownership import directory_ownership, harness_activity
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database
from . import removal
from .comparison import Comparison, DETACH, compare
from .detach import compare_detach, conflict, present
from .host import verify_host
from .origin import upgrade_available
from .records import Pending, begin, read_pending


def _changed(name):
    return Problem("update_changed", f"{name}의 파일 식별이나 내용이 확인한 상태와 다릅니다. "
                   "추가 편집을 별도로 보존하고 원래 파일과 승인 범위를 대조하세요. 같은 배포본에서 "
                   "update --check로 다시 확인할 때까지 현재 파일과 복원 기록을 덮지 마세요.", 3)


@dataclass(frozen=True)
class Review:
    plan: Comparison
    pending: Pending | None
    applied: frozenset

    @property
    def instruction_review(self):
        # 중단된 요청은 최초 동의에 묶인 원문과 실제 파일을 대조한 뒤 선택만 다시 받는다.
        return None if self.pending else self.plan.instruction_review

    def reference(self, action):
        intent = {"scope": self.plan.details(), "action": action, "applied": sorted(self.applied),
                  "task": self.pending.task if self.pending else None,
                  "revision": self.pending.revision if self.pending else 0}
        return sha256(json_object(intent).encode()).hexdigest()

    def actions(self):
        if self.pending and self.pending.cleaning:
            return ("retry",)
        if not self.pending and self.plan.operation == DETACH:
            return ("apply",)
        if not self.pending:
            return ("apply",) if upgrade_available(self.plan.origin.versions, self.plan.release["version"]) else ()
        return ("restore",) if self.pending.restoring else ("retry", "restore")


def inspect(root, release):
    path = find_state_database(root)
    if path is None:
        raise Problem("update_install_required", "이 작업 사본에 설치 기록이 없습니다. 처음이면 oneploom init으로 준비하세요.", 3)
    pending = read_pending(path)
    if pending and release.options != pending.details["release"]:
        raise Problem("update_release_changed", "중단된 갱신이 있습니다. 시작할 때 선택한 동일한 배포본에서 update --check를 실행하세요.", 3)
    return _review(root, compare(root, release, pending=pending), pending)


def inspect_detach(root):
    path = find_state_database(root)
    if path is None:
        return None
    pending = read_pending(path, operation=DETACH)
    plan = compare_detach(root, pending=pending)
    if not plan:
        if pending:
            raise conflict("설치 기록")
        return None
    return _review(root, plan, pending)


def _review(root, plan, pending):
    applied = set()
    changed = conflict if plan.operation == DETACH else _changed
    if pending:
        if pending.details != plan.details():
            raise changed("설치 기준 또는 연관 설정")
        for name in plan.after:
            if plan.after[name] is None:
                if removal.moved(root, plan, pending, name):
                    applied.add(name)
                continue
            actual, body = read_source(root, name)
            before = plan.observed[name]
            step = pending.steps.get(name)
            if before is None:
                if actual is None:
                    continue
                if (step not in ("writing", "written", "undoing")
                        or actual != pending.created.get(name) or body != plan.after[name]):
                    raise Problem("update_changed", f"{name}이 갱신하려던 파일과 다릅니다. "
                                  "현재 파일을 확인하고 다른 위치로 옮겨 보관한 뒤 같은 배포본에서 "
                                  "update --check로 재시도 또는 복원 방법을 확인하세요.", 3)
                applied.add(name)
                continue
            if not actual or (actual["identity"], actual["file_id"]) != (before["identity"], before["file_id"]):
                raise changed(name)
            if body == plan.after[name] and step in ("writing", "written", "undoing"):
                applied.add(name)
            elif actual != before or step == "written":
                raise changed(name)
    return Review(plan, pending, frozenset(applied))


def _verify(root, plan, applied, *, created, final=None, deferred=None):
    """관측과 최종 판정 사이에 다른 쓰기가 끼지 않도록 기존 항목을 읽기 공유로 고정한다."""
    changed = conflict if plan.operation == DETACH else _changed
    with ExitStack() as handles:
        for name, expected in plan.observed.items():
            if name == deferred:
                # 최종 정리에서 같은 원본을 삭제용 핸들로 보호하며 직접 대조한다.
                continue
            if expected is None and name in applied:
                expected = created[name]
            if not expected or (name in applied and plan.after[name] is None):
                if present(root / name):
                    raise changed(name)
                continue
            stream = handles.enter_context(protected_file(root / name, read_shared=True))
            current, body = observe_stream(stream, root / name, read_content=True)
            if name in applied:
                if ((current.identity, current.file_id) != (expected["identity"], expected["file_id"])
                        or body != plan.after[name]):
                    raise changed(name)
            elif asdict(current) != expected:
                raise changed(name)
        if final:
            final()


def _create(path, journal, name, applied, *, undo):
    """설치 당시 없던 파일만 생성하고, 복원은 같은 파일과 본문에 한정한다."""
    if undo:
        with prepared_file_removal(path, expected=FileObservation(**journal.created[name])) as remove:
            journal.event("undoing", path=name)
            remove()
        applied.remove(name)
        del journal.created[name]
        journal.event("undone", path=name)
        return
    target = journal.plan.after[name]
    with candidate_file(path) as stream:
        empty, _ = observe_stream(stream, path)
        expected = asdict(empty) | {"size": len(target), "sha256": sha256(target).hexdigest()}
        journal.event("writing", path=name, created=expected)
        try:
            actual = write_verified(stream, path, target)
        except OSError:
            # 같은 배타 핸들이 아직 열려 있을 때만 이번에 쓴 부분까지 복원 대상으로 삼는다.
            journal.created[name] = asdict(observe_stream(stream, path)[0])
            applied.add(name)
            raise
        journal.created[name] = asdict(actual)
        applied.add(name)
        journal.event("written", path=name, sha256=actual.sha256)


def _save(root, journal, name, applied, *, undo):
    path = root / name
    plan = journal.plan
    if plan.observed[name] is None:
        _create(path, journal, name, applied, undo=undo)
        return
    if plan.after[name] is None:
        removal.move(root, journal, name, undo=undo)
        if undo:
            applied.remove(name)
        else:
            applied.add(name)
        return
    changed = conflict if plan.operation == DETACH else _changed
    expected = plan.observed[name]
    current, target = plan.before[name], plan.after[name]
    if undo:
        current, target = target, current
    with protected_file(path, write=True) as stream:
        observed, body = observe_stream(stream, path, read_content=True)
        if (body != current or observed.identity != expected["identity"] or observed.file_id != expected["file_id"]):
            raise changed(name)
        journal.event("undoing" if undo else "writing", path=name)
        try:
            actual = write_verified(stream, path, target)
        except OSError:
            # 아직 동일한 배타 핸들을 유지한 처리 중 오류만 직전 상태로 돌릴 수 있다.
            write_verified(stream, path, current)
            journal.event("written" if undo else "undone", path=name)
            raise
        if undo:
            applied.remove(name)
        else:
            applied.add(name)
        journal.event("undone" if undo else "written", path=name, sha256=actual.sha256)


def _operate(root, journal, applied, *, restore, deferred, notify):
    plan = journal.plan
    complete = []
    units = tuple(plan.units())
    for group, names in reversed(units) if restore else units:
        if restore:
            names.reverse()
        try:
            for name in names:
                if name != deferred and (name in applied) == restore:
                    _save(root, journal, name, applied, undo=restore)
            _verify(root, plan, applied, created=journal.created)
            journal.event("verified", unit=group, restore=restore)
            complete.append(group)
        except (Problem, OSError) as error:
            notify(f"{group} 처리 실패. 확인된 묶음은 {', '.join(complete) or '없음'}입니다. 남은 반영을 멈춥니다.")
            journal.event("failed", unit=group, reason=getattr(error, "reason", "io"))
            if isinstance(error, UnstableFileLink):
                # 연결이 안정되기 전에는 묶음 전체의 복원 조건을 확인할 수 없다.
                raise
            if not restore and plan.operation != DETACH:
                for name in reversed(names):
                    if name in applied:
                        _save(root, journal, name, applied, undo=True)
                _verify(root, plan, applied, created=journal.created)
                notify(f"{group}의 이번 변경을 직전 상태로 복원했습니다.")
            raise


def execute(root, release, action, reference, evidence, *, notify):
    return _execute(root, lambda: inspect(root, release), action, reference, evidence, notify)


def execute_detach(root, action, reference, evidence, *, notify):
    return _execute(root, lambda: inspect_detach(root), action, reference, evidence, notify)


def _execute(root, inspect_current, action, reference, evidence, notify):
    with (protected_root(root), directory_ownership(root),
          harness_activity(directory_identity(root), updating=True), protected_state_exclusion(root)):
        review = inspect_current()
        if not review or action not in review.actions() or reference != review.reference(action):
            if not review or review.plan.operation == DETACH:
                raise conflict("해제 대상 또는 진행 상태")
            raise Problem("update_review_changed", "갱신 대상이나 선택이 달라졌습니다. update --check로 다시 확인하세요.", 3)
        plan = review.plan
        if review.instruction_review and evidence.get("input_ref") != reference:
            raise Problem("update_review_required", "팀 지침이 새 필수 동작을 지원하는지 먼저 확인해 주세요.", 3)
        applied = set(review.applied)
        restore = action == "restore"
        detaching = plan.operation == DETACH and not restore
        # 고지는 실행 파일이 아니다. 복원 가능한 동안에는 원래 위치에 남긴다.
        deferred = bundle.NOTICE if detaching and bundle.NOTICE in plan.after and bundle.NOTICE not in applied else None
        if not review.pending:
            verify_host(root, plan, previous=True)
        _verify(root, plan, applied, created=review.pending.created if review.pending else {})
        journal = begin(plan, review.pending, action, evidence, reference)
        try:
            _operate(root, journal, applied, restore=restore, deferred=deferred, notify=notify)
            # 호스트 조회는 파일을 다시 여므로 배타 쓰기가 끝난 뒤 실행한다.
            try:
                verify_host(root, plan, previous=restore)
            except Problem as error:
                journal.event("failed", check="host", reason=error.reason)
                raise

            def finish():
                if detaching:
                    removal.cleanup(root, journal, deferred=deferred,
                                    continuing=bool(review.pending and review.pending.cleaning))
                journal.finish(restore=restore)

            _verify(root, plan, applied, created=journal.created, final=finish, deferred=deferred)
        except (OSError, Problem) as error:
            reason = getattr(error, "reason", "update_io_failed")
            cause = str(error) if isinstance(error, Problem) else "파일을 저장하지 못했습니다. 사용 중인 파일과 권한을 확인하세요."
            if plan.operation == DETACH:
                raise Problem(reason, f"{cause} 해제가 끝나지 않았습니다. 하네스 실행을 보류하고 "
                              "oneploom detach --check로 가능한 재개 방법을 확인하세요.", 3) from error
            choice = "--restore" if restore else "--retry 또는 --restore"
            raise Problem(reason, f"{cause} 갱신 미완료. 같은 배포본의 update --check로 상태를 확인하고 "
                          f"{choice}를 선택하세요. 완료 전에는 해당 하네스를 사용하지 마세요.", 3) from error
        return "restored" if restore else "applied"
