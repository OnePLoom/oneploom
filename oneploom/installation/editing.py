"""승인한 프로젝트/WIKI 파일을 백업하고 같은 객체에 저장하거나 중단분을 복구한다."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import base64
import hashlib
import os
from pathlib import Path
from uuid import UUID

from ..errors import Problem
from ..platforms.windows.files import (candidate_file, directory_identity, observe_stream,
                                      prepared_file_removal, protected_directory, protected_file, read_observed_file, verified_file)
from ..platforms.windows.files import write_verified as _write_body
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.security import check_private_child, private_directory
from ..projects.exclusion import protected_state_exclusion
from ..wiki.registration import MAP_CHANGE, registered_content
from .edit_records import EditPhase, FileEditJournal, observation


@contextmanager
def _workspace(journal):
    intent, _, _ = journal.record()
    root = Path(intent["project_root"])
    with directory_ownership(root), protected_state_exclusion(root), ExitStack() as targets:
        # 소유를 얻기 전에 읽은 진행 상태는 다른 실행의 마지막 저장보다 오래됐을 수 있다.
        intent, progress, result = journal.record()
        if Path(intent["project_root"]) != root:
            raise Problem("edit_record_conflict", "실행 소유를 얻는 동안 저장 대상이 달라졌습니다.", 3)
        journal.check_current(root, intent)
        target = Path(intent["target_root"])
        if target != root:
            targets.enter_context(directory_ownership(target))
            journal.check_current(root, intent)
        with _work_directory(journal, intent, progress) as work:
            yield intent, progress, result, work, EditPhase(progress["phase"])


@contextmanager
def _work_directory(journal, intent, progress):
    root = Path(intent["project_root"])
    try:
        name = progress["directory"]
        if name != "edit-" + str(UUID(name.removeprefix("edit-"))):
            raise ValueError("work directory")
        EditPhase(progress["phase"])
        observation(intent["before"])
    except (ValueError, KeyError, TypeError) as error:
        raise Problem("invalid_edit_record", "파일 저장의 중단 기록이 올바르지 않습니다. 기존 자료를 보존해 주세요.", 3) from error
    if directory_identity(root) != intent["project_identity"]:
        raise Problem("project_mismatch", "프로젝트 폴더가 바뀌었습니다. 옛 저장 기록으로 수정하지 않습니다.", 3)
    work = journal.state_root / name
    creating = "directory_identity" not in progress
    with private_directory(work, create=creating):
        identity = directory_identity(work)
        if creating:
            progress["directory_identity"] = identity
            journal.save(progress)
        elif identity != progress["directory_identity"]:
            raise Problem("edit_directory_changed", "작업 사본 폴더가 바뀌었습니다. 새 후보를 만들지 않고 보존합니다.", 3)
        yield work


def read_before_image(journal, intent, progress):
    """승인한 저장 이전의 근거를 읽기만 한다. 없어진 폴더나 사본을 만들지 않는다."""
    if "directory_identity" not in progress or "before" not in progress:
        raise Problem("edit_backup_mismatch", "보존한 원본의 기록이 없습니다. 기존 자료와 복원 기록을 확인하세요.", 3)
    with journal.transaction() as db:
        key = journal.attempt_id + ":before:" + journal.change_id
        if db.execute("SELECT 1 FROM retired_artifacts WHERE id=?", (key,)).fetchone():
            raise Problem("edit_backup_retired", "정리를 확정한 사본입니다. 복원 원본으로 다시 사용하지 않습니다.", 3)
    with _work_directory(journal, intent, progress) as work:
        before = observation(intent["before"])
        backup = observation(progress["before"])
        if (before.sha256, before.size) != (backup.sha256, backup.size):
            raise Problem("edit_backup_changed", "승인 당시 원문과 보존 기록이 다릅니다. 원문을 확인하세요.", 3)
        with protected_file(work / "before", read_shared=True) as stream:
            if os.fstat(stream.fileno()).st_size == before.size:
                actual, body = observe_stream(stream, work / "before", read_content=True)
                if actual == backup:
                    return body
    raise Problem("edit_backup_changed", "복원 직전의 사본이 변경됐습니다. 원문과 보존 기록을 확인하세요.", 3)


def _prepare_copy(journal, progress, work, name, content):
    """고정된 이름 하나를 재사용한다. 소유 불명의 기존 후보는 지우거나 늘리지 않는다."""
    path = work / name
    saved = progress.get(name)
    expected_hash = hashlib.sha256(content).hexdigest()
    if saved is not None:
        actual, body = read_observed_file(path)
        expected = observation(saved)
        if (actual.identity, actual.file_id) != (expected.identity, expected.file_id):
            raise Problem("edit_copy_changed", "작업 사본이 다른 파일로 바뀌었습니다. 현재 자료를 보존해 주세요.", 3)
        if body == content:
            # 본문 저장 뒤 DB 기록 전에 종료된 완성 사본도 재사용한다.
            progress[name] = asdict(actual)
            journal.save(progress)
            return actual
        if (progress["phase"] != EditPhase.PREPARING or expected.size != 0
                or expected.sha256 != hashlib.sha256(b"").hexdigest() or not content.startswith(body)):
            raise Problem("edit_copy_changed", "작업 사본을 준비 중인 본문으로 확인하지 못했습니다. 현재 자료를 보존해 주세요.", 3)
        # 생성 직후의 식별을 기록한 내부 파일만 재준비한다. 원본 쓰기는 아직 시작 전이며,
        # 호출자가 잠근 원본/승인 후보와 일치하는 부분 본문인지 확인한 상태다.
        check_private_child(path)
        with protected_file(path, write=True) as stream:
            if observe_stream(stream, path)[0] != actual:
                raise Problem("edit_copy_changed", "작업 사본이 확인 중 변경됐습니다.", 3)
            actual = _write_body(stream, path, content)
    else:
        # 빈 생성물의 식별을 먼저 기록한다. 기록 없는 파일을 우리 것으로 추정하지 않는다.
        with candidate_file(path) as stream:
            progress[name] = asdict(observe_stream(stream, path)[0])
            journal.save(progress)
            actual = _write_body(stream, path, content)
    if actual.sha256 != expected_hash:
        raise Problem("edit_copy_mismatch", "준비한 사본의 내용이 다릅니다.", 3)
    progress[name] = asdict(actual)
    journal.save(progress)
    return actual


def _result(journal, progress, actual, status):
    progress["phase"] = status.value
    result = {"status": status.value, "file": asdict(actual)}
    journal.save(progress, result=result)
    return result


def _cleanup(journal, progress, result, work):
    """완료된 파일 저장에 더는 필요 없는 작업용 완성본만 제거한다. 원문 사본은 유지한다."""
    if progress.get("after_removed") or "after" not in progress:
        return {**result, "cleanup": "complete"}
    reason = None
    try:
        with prepared_file_removal(work / "after", expected=observation(progress["after"])) as remove:
            remove()
    except Problem as error:
        if error.reason != "file_not_found":
            reason = error.reason
    updated = progress.copy()
    if reason:
        updated["cleanup_reason"] = reason
    else:
        updated.pop("cleanup_reason", None)
        updated["after_removed"] = True
    if updated != progress:
        try:
            journal.save(updated)
        except Problem as error:
            # 적용 결과는 이미 확정됐다. 다음 정리에서 파일이 없으면 관측만 마친다.
            reason = error.reason
    if reason:
        return {**result, "cleanup": "pending", "cleanup_reason": reason}
    return {**result, "cleanup": "complete"}


def retry_copies(root, db_id, pending):
    """현재 프로젝트의 확정된 사본만 재확인한다. 사용자 파일이나 WIKI를 다시 열지 않는다."""
    if not pending:
        return ()
    reasons = []
    try:
        with directory_ownership(root), protected_state_exclusion(root):
            for attempt, change in pending:
                journal = FileEditJournal(root / ".oneploom/state", db_id, attempt, change)
                try:
                    intent, progress, result = journal.record()
                    if progress.get("after_removed"):
                        continue
                    after = observation(progress.get("after"))
                    if (not result or not progress.get("directory_identity") or not intent.get("project_identity")
                            or (after.sha256, after.size) != (intent.get("after_sha256"), intent.get("after_size"))):
                        raise Problem("invalid_edit_record", "보관 위치와 완성본의 기록을 확인할 수 없습니다.", 3)
                    # 같은 사본의 이동 후에는 옛 경로를 열지 않고 현재 폴더 식별을 대조한다.
                    with _work_directory(journal, dict(intent, project_root=str(root)), progress) as work:
                        outcome = _cleanup(journal, progress, result, work)
                    if outcome["cleanup"] == "pending":
                        reasons.append(outcome["cleanup_reason"])
                except Problem as error:
                    reasons.append(error.reason)
    except Problem as error:
        reasons.append(error.reason)
    return tuple(reasons)


def finish_interrupted_edit(journal, outcome):
    """이미 디스크에 있는 승인본 또는 복원본을 확인한다. 쓰기 핸들로 원문을 열지 않는다."""
    with _workspace(journal) as (intent, progress, result, work, phase):
        expected = {EditPhase.WRITING: EditPhase.APPLIED, EditPhase.RESTORING: EditPhase.RESTORED}
        if result is not None or phase not in expected or outcome != expected[phase] or not intent["before"]:
            raise Problem("edit_record_conflict", "확인한 저장 단계가 달라졌습니다. 현재 상태를 다시 확인하세요.", 3)
        before = observation(intent["before"])
        backup = observation(progress["before"])
        if (backup.sha256, backup.size) != (before.sha256, before.size):
            raise Problem("edit_backup_changed", "수정 직전 사본이 달라 저장 완료를 확정하지 않습니다.", 3)
        path = Path(intent["target_root"]) / intent["path"]
        with verified_file(work / "before", expected=backup), protected_file(path, read_shared=True) as stream:
            actual, _ = observe_stream(stream, path)
            content = ((intent["after_sha256"], intent["after_size"]) if outcome == EditPhase.APPLIED
                       else (before.sha256, before.size))
            if ((actual.identity, actual.file_id) != (before.identity, before.file_id)
                    or (actual.sha256, actual.size) != content):
                raise Problem("edit_recovery_changed", "확인한 파일이 달라 완료로 기록하지 않았습니다. "
                              "현재 편집을 보존하고 저장 상태를 다시 확인하세요.", 3)
            saved = _result(journal, progress, actual, outcome)
        return _cleanup(journal, progress, saved, work)


def _preserve_interrupted(journal, progress, actual, body, recovery):
    """확인한 중단 본문만 로컬 기록에 보존한다. 이 관측 자체가 사용자 동의는 아니다."""
    if actual != observation(recovery["current"]):
        raise Problem("edit_recovery_changed", "확인 뒤 파일이 변경됐습니다. 현재 편집을 보존하고 다시 확인해 주세요.", 3)
    progress.setdefault("recoveries", []).append({"current": asdict(actual), "body": base64.b64encode(body).decode("ascii"),
                                                 "evidence": recovery["evidence"]})
    journal.save(progress)


def apply_file_edit(journal, content: bytes, *, recovery=None):
    """실제 파일 변경과 재읽기까지 수행한다. 반환은 파일 결과이며 단위/설치 완료가 아니다.

    설치 계획의 후보 바이트를 그대로 전달한다. 중단 뒤 같은 입력은 기록된 백업/대상과
    비교하며, 부분 본문이나 후속 사용자 편집을 추측해서 덮지 않는다. 모든 전원 장애의
    원자성이나 늦은 하드 링크 생성을 막는 기능은 아니다. recovery는 호출자가 현재
    파일 관측과 덮일 범위를 보여 주고 별도로 확인받은 current/evidence만 전달한다.
    """
    if not isinstance(content, bytes):
        raise Problem("invalid_edit_content", "파일 완성본에는 검토한 바이트를 전달해 주세요.", 2)
    intent, progress, _ = journal.record()
    if intent["target"] == "wiki" and journal.change_id == MAP_CHANGE:
        if recovery is not None:
            raise Problem("invalid_wiki_registration", "위치표의 다른 변경을 덮어쓰지 않습니다.", 3)
        root = Path(intent["project_root"])
        wiki = Path(intent["target_root"])
        with journal.transaction() as db:
            scope = journal.check_approval(db, root, intent)
        with ExitStack() as verified:
            for change in scope["changes"][:-1]:
                document = FileEditJournal(journal.state_root, journal.db_id, journal.attempt_id, change["id"])
                approved, _, saved = document.record()
                if not saved or saved["status"] != EditPhase.APPLIED:
                    raise Problem("document_write_pending", "승인한 문서의 저장을 먼저 확인하세요.", 3)
                document.check_current(root, approved)
                verified.enter_context(verified_file(wiki / approved["path"], expected=observation(saved["file"])))
            before = None
            if intent["before"]:
                if progress["phase"] in (EditPhase.WRITING, EditPhase.APPLIED):
                    before = read_before_image(journal, intent, progress)
                else:
                    actual, before = read_observed_file(wiki / intent["path"])
                    if observation(intent["before"]) != actual:
                        raise Problem("map_changed", "등록 직전 위치표가 바뀌었습니다. 편집 내용을 확인하세요.", 3)
            if registered_content(before, scope["request"].get("registrations")) != content:
                raise Problem("invalid_wiki_registration", "승인한 문서 연결 외의 변경은 위치표에 쓸 수 없습니다.", 3)
            return _apply(journal, intent, content, recovery=None, registration=True)
    return _apply(journal, intent, content, recovery=recovery)


def _apply(journal, intent, content, *, recovery, registration=False):
    if (hashlib.sha256(content).hexdigest(), len(content)) != (intent["after_sha256"], intent["after_size"]):
        raise Problem("edit_candidate_changed", "승인한 완성본과 현재 입력이 다릅니다. 원본을 수정하지 않습니다.", 3)
    if intent["before"] is None:
        return _create_file(journal, content, recovery=recovery)
    with _workspace(journal) as (intent, progress, result, work, phase):
        if (hashlib.sha256(content).hexdigest(), len(content)) != (intent["after_sha256"], intent["after_size"]):
            raise Problem("edit_candidate_changed", "승인한 완성본과 현재 입력이 다릅니다. 원본을 수정하지 않습니다.", 3)
        path = Path(intent["target_root"]) / intent["path"]
        before = observation(intent["before"])
        with protected_file(path, write=result is None) as stream:
            actual, body = observe_stream(stream, path, read_content=True)
            if result is not None:
                if actual != observation(result["file"]):
                    raise Problem("edit_result_changed", "저장 이후 파일이 변경됐습니다. 완료 기록을 재실행해 새 편집을 덮지 않습니다.", 3)
                return _cleanup(journal, progress, result, work)
            if (actual.identity, actual.file_id) != (before.identity, before.file_id):
                raise Problem("edit_target_changed", "파일이 다른 객체로 바뀌었습니다. 기존 저장 기록을 적용하지 않습니다.", 3)
            if recovery is not None:
                if phase not in (EditPhase.WRITING, EditPhase.RESTORING):
                    raise Problem("edit_not_started", "쓰기를 시작한 중단 기록이 아닙니다. 기존 파일을 보존합니다.", 3)
                backup, _ = read_observed_file(work / "before")
                if backup != observation(progress["before"]):
                    raise Problem("edit_backup_changed", "수정 전 사본을 확인하지 못했습니다. 현재 자료를 보존합니다.", 3)
                _preserve_interrupted(journal, progress, actual, body, recovery)
                progress["phase"] = EditPhase.WRITING.value
                journal.save(progress)
                actual = _write_body(stream, path, content)
                return _cleanup(journal, progress, _result(journal, progress, actual, EditPhase.APPLIED), work)
            wiki_batch = intent["target"] == "wiki" and journal.change_id.startswith("page-")
            if phase is EditPhase.RESTORING and not ((registration or wiki_batch) and actual == before):
                raise Problem("edit_recovery_pending", "복구 작업이 중단됐습니다. 현재 파일을 확인한 뒤 복구를 이어가 주세요.", 3)
            if phase is EditPhase.WRITING and body == content:
                # 파일 저장 완료와 DB 결과 저장 사이의 중단. 사본도 실제로 재확인한다.
                backup, _ = read_observed_file(work / "before")
                if backup != observation(progress["before"]):
                    raise Problem("edit_backup_changed", "복구 사본이 달라 저장 완료를 확정하지 않습니다.", 3)
                return _cleanup(journal, progress, _result(journal, progress, actual, EditPhase.APPLIED), work)
            if actual != before:
                raise Problem("edit_recovery_required", "원래 파일과 현재 본문이 다릅니다. 일부 저장 또는 후속 편집일 수 있습니다. "
                              "현재 파일과 수정 전 사본을 확인한 뒤 복구 여부를 선택해 주세요.", 3)
            _prepare_copy(journal, progress, work, "after", content)
            backup = _prepare_copy(journal, progress, work, "before", body)
            progress["phase"] = EditPhase.READY.value
            journal.save(progress, backup=backup)
            # 사본도 보호한 채 실제 쓰기와 결과 기록을 마친다.
            failed = None
            with verified_file(work / "before", expected=backup), verified_file(
                    work / "after", expected=observation(progress["after"])):
                progress["phase"] = EditPhase.WRITING.value
                journal.save(progress)
                try:
                    actual = _write_body(stream, path, content)
                except OSError as error:
                    progress["phase"] = EditPhase.RESTORING.value
                    journal.save(progress)
                    try:
                        restored = _write_body(stream, path, body)
                    except OSError as restore_error:
                        raise Problem("file_edit_recovery_failed", "저장과 복원을 완료하지 못했습니다. 현재 파일과 사본을 보존하고 "
                                      "쓰기 조건을 해결한 뒤 복구 상태를 확인해 주세요.", 3) from restore_error
                    if (registration or wiki_batch) and restored == before:
                        # 문서는 이미 저장됐다. 기존 표를 복원해도 연결 작업은 아직 끝나지 않았다.
                        progress["phase"] = EditPhase.READY.value
                        journal.save(progress)
                        if wiki_batch:
                            raise Problem("document_write_pending", "문서 저장에 실패해 원문을 복원했습니다. "
                                          "쓰기 문제를 해결한 뒤 --resume에서 번호를 확인하고 --draft 번호로 이어가세요.", 3) from error
                        raise Problem("registration_pending", "위치표 저장이 실패해 원문을 복원했습니다. "
                                      "--resume에서 번호를 확인한 뒤 --draft 번호로 이어가세요.", 3) from error
                    result = _result(journal, progress, restored, EditPhase.RESTORED)
                    failed = error
                else:
                    result = _result(journal, progress, actual, EditPhase.APPLIED)
            result = _cleanup(journal, progress, result, work)
            if failed is not None:
                raise Problem("file_edit_restored", "저장에 실패해 수정 직전 본문으로 복원했습니다. 원인을 해결한 뒤 새 변경 계획을 준비해 주세요.", 3) from failed
            return result


def _create_file(journal, content, *, recovery=None):
    """없는 파일만 현재 폴더 권한으로 생성한다. 중단 때 기록한 객체 외에는 재사용하지 않는다."""
    intent, _, _ = journal.record()
    root = Path(intent["project_root"])
    with directory_ownership(root), protected_state_exclusion(root), ExitStack() as parents:
        intent, progress, result = journal.record()
        journal.check_current(root, intent)
        target = Path(intent["target_root"])
        if target != root:
            parents.enter_context(directory_ownership(target))
            journal.check_current(root, intent)
        if (hashlib.sha256(content).hexdigest(), len(content)) != (intent["after_sha256"], intent["after_size"]):
            raise Problem("edit_candidate_changed", "승인한 완성본과 현재 입력이 다릅니다.", 3)
        path = target / intent["path"]
        parent = target
        for name in path.relative_to(target).parts[:-1]:
            parent = parent / name
            parents.enter_context(protected_directory(parent, create=True))
        if "created" not in progress:
            with candidate_file(path) as stream:
                progress["created"] = asdict(observe_stream(stream, path)[0])
                journal.save(progress)
                progress["phase"] = EditPhase.WRITING.value
                journal.save(progress)
                actual = _write_body(stream, path, content)
                result = _result(journal, progress, actual, EditPhase.APPLIED)
        else:
            with protected_file(path, write=result is None) as stream:
                actual, body = observe_stream(stream, path, read_content=True)
                if result is not None:
                    if actual != observation(result["file"]):
                        raise Problem("edit_result_changed", "생성 후 파일이 바뀌었습니다. 사용자 편집을 보존합니다.", 3)
                else:
                    created = observation(progress["created"])
                    if (actual.identity, actual.file_id) != (created.identity, created.file_id):
                        raise Problem("edit_target_changed", "생성한 파일이 다른 객체로 바뀌었습니다. 기존 자료를 보존합니다.", 3)
                    if body != content:
                        if recovery is not None:
                            _preserve_interrupted(journal, progress, actual, body, recovery)
                        elif actual != created or body:
                            raise Problem("edit_recovery_required", "새 파일의 일부 저장 또는 후속 편집이 남았습니다. "
                                          "현재 파일을 확인한 뒤 다시 적용할 범위를 결정해 주세요.", 3)
                        progress["phase"] = EditPhase.WRITING.value
                        journal.save(progress)
                        actual = _write_body(stream, path, content)
                    result = _result(journal, progress, actual, EditPhase.APPLIED)
        return {**result, "cleanup": "complete"}


def restore_interrupted_edit(journal, *, expected_current):
    """사용자가 복구 대상으로 확인한 현재 관측만 되돌린다. 새 편집이나 교체는 보존한다.

    호출자는 중단된 범위와 실제 현재 내용을 보여 주고 복구 선택을 먼저 받아야 한다.
    관측을 얻었다는 사실 자체는 복구 동의가 아니다. 완료된 설치의 undo 경로는 아니다.
    """
    expected = observation(asdict(expected_current))
    with _workspace(journal) as (intent, progress, result, work, phase):
        if result is not None:
            if result["status"] != EditPhase.RESTORED:
                raise Problem("edit_already_completed", "완료한 파일 저장을 중단 복구로 되돌리지 않습니다.", 3)
        elif phase not in (EditPhase.WRITING, EditPhase.RESTORING):
            raise Problem("edit_not_started", "원본 쓰기를 시작한 기록이 없습니다. 기존 자료를 그대로 유지합니다.", 3)
        before = observation(intent["before"])
        path = Path(intent["target_root"]) / intent["path"]
        with protected_file(path, write=result is None) as stream:
            current, _ = observe_stream(stream, path)
            if (current != expected or (current.identity, current.file_id) != (before.identity, before.file_id)):
                raise Problem("edit_recovery_changed", "복구 확인 뒤 파일이 변경됐습니다. 새 편집을 덮지 않고 다시 확인해야 합니다.", 3)
            if result is not None:
                if current != observation(result["file"]):
                    raise Problem("edit_recovery_changed", "복구 뒤 파일이 변경됐습니다. 다시 쓰지 않습니다.", 3)
                return _cleanup(journal, progress, result, work)
            backup, body = read_observed_file(work / "before")
            if backup != observation(progress["before"]) or (backup.sha256, backup.size) != (before.sha256, before.size):
                raise Problem("edit_backup_changed", "수정 직전 사본이 달라 복구할 수 없습니다. 현재 파일과 사본을 보존합니다.", 3)
            progress["phase"] = EditPhase.RESTORING.value
            journal.save(progress)
            try:
                restored = _write_body(stream, path, body)
            except OSError as error:
                raise Problem("file_edit_recovery_failed", "복구 중 저장을 확인하지 못했습니다. 현재 파일과 사본을 보존하고 "
                              "쓰기 가능 여부를 확인한 뒤 복구 상태를 다시 확인해 주세요.", 3) from error
            return _cleanup(journal, progress, _result(journal, progress, restored, EditPhase.RESTORED), work)
