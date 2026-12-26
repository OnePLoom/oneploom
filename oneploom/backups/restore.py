"""등록된 사본을 격리된 위치에 풀고 실제 복원 결과에서 목록을 재구성한다."""

from ..errors import Problem
from ..platforms.windows.files import observe_file, verified_file
from ..state.database import inspect_database
from . import archive, contents, records
from .workspace import workspace


def _mismatch():
    return Problem("backup_mismatch", "백업에 필요한 기록이나 파일이 등록 내용과 다릅니다. "
                   "backup list에서 다른 보관본을 선택하거나 현재 상태를 새로 백업하세요.", 3)


def _restore(folder, work, restore, manifest, request, db_id, project_id):
    # 완성된 일반 사본만 읽는다. 운영 DB 생성에는 SQLite Backup API를 사용한다.
    database = folder / "state.db"
    saved = observe_file(database)
    if (saved.sha256, saved.size) != (manifest.database.sha256, manifest.database.size):
        raise _mismatch()
    restored = restore(database, "state/state.db", saved)
    with inspect_database(work / "state/state.db") as db:
        snapshot = records.snapshot(db, request)
        if snapshot["source"]["db_id"] != db_id or snapshot["source"]["project_id"] != project_id:
            raise _mismatch()
        files = contents.sources(db)
        required = contents.required_task_files(db)

    # 목적지는 복구 전용 상대경로만 사용한다. 목록의 original_path는 실행 지시가 아니다.
    inputs = contents.observe_sources(folder / "files", files)
    if contents.manifest_body(request, snapshot, files, inputs, saved) != manifest.body:
        raise _mismatch()
    for relative, observed in inputs.items():
        if observed is not None:
            restore(folder / "files" / relative, relative, observed)

    actual = contents.observe_sources(work, files)
    if required != {path for path, saved_file in actual.items() if path.startswith("followup/") and saved_file}:
        raise _mismatch()
    if (contents.manifest_body(request, snapshot, files, actual, restored) != manifest.body
            or observe_file(work / "state/state.db") != restored or observe_file(database) != saved
            or contents.observe_sources(folder / "files", files) != inputs):
        raise _mismatch()
    return snapshot


def verify(state, registration, db_id, project_id):
    request, digest = registration
    folder = state / "backups" / request.id
    with archive.open_archive(folder, request):
        manifest, observed = archive.read_archive(folder, request, digest)
        with verified_file(folder / "manifest.json", expected=observed), workspace(state, manifest, digest) as (work, restore):
            snapshot = _restore(folder, work, restore, manifest, request, db_id, project_id)
    return manifest, snapshot
