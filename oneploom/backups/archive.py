"""동일한 요청의 별도 사본을 완성한 뒤에만 운영 DB에 등록한다."""

from contextlib import ExitStack, contextmanager
import os
from uuid import uuid4

from ..errors import Problem
from ..platforms.windows.files import (candidate_file, copy_verified_file, directory_identity,
                                      observe_file, protected_directory, read_observed_file, verified_file)
from ..platforms.windows.security import check_private_child, private_directory
from ..projects.store import read_settings
from ..state.backup import backup_database
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from ..state.manifest import parse_backup_manifest
from . import contents, records


def _existing(path):
    try:
        return observe_file(path)
    except Problem as error:
        if error.reason == "file_not_found":
            return None
        raise


def _changed():
    return Problem("backup_changed", "백업 준비 뒤 원본이나 사본이 달라졌습니다. 기존 자료는 보존했습니다. "
                   "작업이 끝난 후 backup create로 다시 백업하세요.", 3)


@contextmanager
def open_archive(folder, request):
    with private_directory(folder, create=False):
        if directory_identity(folder) != request.directory:
            raise Problem("backup_replaced", "백업 폴더가 교체됐습니다. 등록한 원래 폴더를 확인하세요.", 3)
        yield


def _copy_inputs(local, folder, observations, sealed, checks):
    with ExitStack() as parents:
        opened = set()
        for relative, original in observations.items():
            if original is None:
                continue
            target = folder / "files" / relative
            for parent in reversed(target.relative_to(folder).parents[:-1]):
                if parent in opened:
                    continue
                parents.enter_context(protected_directory(folder / parent, create=not sealed))
                check_private_child(folder / parent, directory=True)
                opened.add(parent)
            saved = _existing(target)
            if saved is None and not sealed:
                saved = copy_verified_file(local / relative, target, expected=original,
                                           check_source=checks.get(relative))
            if saved is None or (saved.sha256, saved.size) != (original.sha256, original.size):
                raise _changed()
            check_private_child(target)


def _seal(folder, body):
    path = folder / "manifest.json"
    manifest = parse_backup_manifest(body)
    if _existing(path) is None:
        with candidate_file(path) as stream:
            if stream.write(body) != len(body):
                raise OSError("incomplete manifest")
            stream.flush()
            os.fsync(stream.fileno())
    check_private_child(path)
    observed, saved = read_observed_file(path)
    if saved != body:
        raise _changed()
    return manifest, observed


def _publish(path, folder, request, db_id, files, observations):
    if contents.source_digest(observations) != request.sources:
        raise _changed()
    sealed = _existing(folder / "manifest.json") is not None
    candidate = folder / "state.db"
    if not sealed and _existing(candidate) is None:
        backup_database(path, candidate, db_id=db_id)
    check_private_child(candidate)
    database = observe_file(candidate)
    with inspect_database(candidate) as db:
        snapshot = records.snapshot(db, request)
        if snapshot["source"]["db_id"] != db_id or contents.sources(db) != files:
            raise _changed()

    local = path.parent.parent
    checks = {ref.relative: ref.check_generated for ref in files if ref.generated_stamp}
    _copy_inputs(local, folder, observations, sealed, checks)
    # 목록 저장 실패는 재시도할 수 있다. 저장 뒤 원본과 사본을 다시 잠그고 등록한다.
    body = contents.manifest_body(request, snapshot, files, observations, database)
    manifest, observed = _seal(folder, body)
    with ExitStack() as guards:
        guards.enter_context(verified_file(candidate, expected=database))
        records_to_check = []
        for relative, original in observations.items():
            if original is not None:
                stream = guards.enter_context(verified_file(local / relative, expected=original))
                if relative in checks:
                    records_to_check.append((checks[relative], stream, original))
                target = folder / "files" / relative
                saved = observe_file(target)
                if (saved.sha256, saved.size) != (original.sha256, original.size):
                    raise _changed()
                guards.enter_context(verified_file(target, expected=saved))
        guards.enter_context(verified_file(folder / "manifest.json", expected=observed))
        for relative, original in observations.items():
            if original is None:
                if _existing(local / relative) is not None or _existing(folder / "files" / relative) is not None:
                    raise _changed()
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            read_settings(db, root=local.parent, project_id=snapshot["source"]["project_id"])
            records.register(db, request, snapshot["scope"]["content_sha256"], observed.sha256)
            # 본문 쓰기와 달리 접근 규칙은 핸들을 연 뒤에도 바뀔 수 있다.
            # 등록을 확정하기 전에 같은 핸들로 확인하고, 달라졌으면 등록도 취소한다.
            for check, stream, original in records_to_check:
                check(stream, original)
    return manifest, snapshot


def _inputs(path, guards):
    local = path.parent.parent
    with inspect_database(path) as db:
        request = records.pending(db)
        files = contents.sources(db)
        # 파일을 그대로 옮겨 다른 폴더에 넣어도 파일 식별자는 바뀌지 않는다.
        # 작업 폴더를 먼저 고정하고 DB의 위치와 대조한 뒤 등록까지 유지한다.
        for folder in sorted({(local / ref.relative).parent for ref in files if ref.required}):
            guards.enter_context(protected_directory(folder))
        required = contents.required_task_files(db, original=local)
        if {ref.relative for ref in files if ref.required} != required:
            raise _changed()
    return request, files, contents.observe_sources(local, files, original=True)


def create(path, db_id):
    """중단된 준비는 DB가 지정한 폴더와 같은 입력에 한해서만 이어간다."""
    with ExitStack() as guards:
        request, files, observations = _inputs(path, guards)
        guards.enter_context(protected_directory(path.parent / "backups", create=request is None))
        if request is None:
            identifier = uuid4().hex
            folder = path.parent / "backups" / identifier
            with private_directory(folder):
                identity = directory_identity(folder)
                digest = contents.source_digest(observations)
                with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                    read_settings(db, root=path.parent.parent.parent)
                    if records.pending(db) or contents.sources(db) != files:
                        raise _changed()
                    request = records.begin(db, identifier, identity, digest)
        folder = path.parent / "backups" / request.id
        try:
            with open_archive(folder, request):
                return _publish(path, folder, request, db_id, files, observations)
        except Problem as error:
            # 완료 등록과 동시에 종료된 경우에는 이미 끝난 시도를 실패로 바꾸지 않는다.
            with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                records.interrupt(db, request, error.reason)
            raise


def read_archive(folder, request, digest):
    """경로를 사용하기 전에 DB가 참조한 목록의 내용과 대상부터 확인한다."""
    path = folder / "manifest.json"
    observed, body = read_observed_file(path)
    if observed.sha256 != digest:
        raise Problem("backup_manifest_changed", "백업 목록이 등록 당시와 다릅니다. 다른 보관본을 확인하세요.", 3)
    manifest = parse_backup_manifest(body)
    if (manifest.id != request.id or manifest.attempt_id != request.id
            or manifest.database.path != "state.db"):
        raise _changed()
    return manifest, observed
