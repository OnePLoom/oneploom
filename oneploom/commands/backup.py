"""요청한 작업 사본에서만 로컬 복구 자료를 보관하거나 검증한다."""

from contextlib import contextmanager
from datetime import datetime

from ..backups import archive, cleanup_records, records, restore
from ..errors import Problem
from ..platforms.windows.files import protected_directory, protected_root
from ..platforms.windows.ownership import directory_ownership
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database
from ..projects.store import read_settings
from ..state.database import inspect_database
from ..state.manifest import BackupPresence
from . import backup_cleanup


def _listing(db):
    items = [{"id": request.id, "created_at": request.created} for request, _ in records.registered(db)]
    pending = records.pending(db)
    unconfirmed = list(records.unconfirmed(db))
    lines = ["등록된 백업입니다. 최신순이며 실제 복원 여부는 backup verify로 확인하세요."]
    for item in items:
        created = datetime.fromisoformat(item["created_at"]).astimezone()
        lines.append(f"  {created:%Y-%m-%d %H:%M:%S}  {item['id']}")
    if not items:
        lines = ["등록된 백업이 없습니다."]
    if pending:
        lines.append(f"준비 중 중단  {pending.id}\noneploom backup create로 같은 자료인지 확인하고 이어가세요.")
    if unconfirmed:
        lines.append("등록을 확인하지 못한 시도입니다. 남은 파일은 보존하며 복원에는 쓰지 않습니다.")
        reason = {"backup_changed": "원본 또는 사본 변경", "backup_replaced": "폴더 교체"}
        for item in unconfirmed:
            lines.append(f"  {item['id']}  {reason.get(item['reason'], '자료 확인 필요')}")
    if not pending and not items:
        lines.append("현재 작업이 끝난 뒤 oneploom backup create로 새 백업을 만드세요.")
    if len(items) > 1:
        lines.append("이전 백업을 정리하기 전에 oneploom backup cleanup <ID> --check로 영향을 확인하세요.")
    history = list(cleanup_records.history(db))
    for item in history:
        key = item["id"]
        if item["status"] == "pending":
            lines.append(f"정리 중단  {key}\n계속하려면 oneploom backup cleanup {key} --resume, "
                         f"남은 파일을 보존하려면 oneploom backup cleanup {key} --cancel을 실행하세요.")
        elif item["status"] == "cancelled":
            lines.append(f"정리 중지  {key}  남은 자료는 보존하며 복원에 쓰지 않습니다.")
        else:
            lines.append(f"정리 완료  {key}")
    return {"operation": "backup.list", "cleanup": history, "status": "ok", "backups": items,
            "pending_id": pending.id if pending else None, "unconfirmed": unconfirmed,
            "pending": pending is not None, "message": "\n".join(lines)}


def _result(action, manifest, snapshot):
    saved = sorted({item.path for item in manifest.files if item.presence == BackupPresence.PRESENT})
    missing = [item.role for item in manifest.files if item.presence == BackupPresence.ABSENT]
    unresolved = len(snapshot["unresolved"])
    if action == "create":
        message = (f"백업을 등록했습니다. {manifest.id}\n"
                   f"별도 복원 검사  oneploom backup verify {manifest.id}")
    else:
        message = f"별도 위치에 복원해 확인했습니다. {manifest.id}\n현재 연결과 작업 기록은 그대로입니다."
    message += f"\n상태 DB 1개와 복구 파일 {len(saved)}개. 코드·WIKI 전체와 이전 백업은 복사하지 않습니다."
    if any(item.role == "before_image" for item in manifest.files):
        message += "\n변경 전 파일의 보존본이 포함됩니다. 백업은 비공개로 보관하세요."
    if missing:
        message += "\n백업 당시 없던 후속 자료  " + ", ".join(
            item.original_path.rsplit("/", 1)[-1] for item in manifest.files
            if item.presence == BackupPresence.ABSENT)
    if unresolved:
        message += f"\n완료가 확인되지 않은 시도 {unresolved}개가 있습니다. 원래 작업의 실제 반영 상태를 확인하세요."
    return {"operation": "backup." + action, "status": "created" if action == "create" else "verified",
            "id": manifest.id, "file_count": len(saved), "absent": missing,
            "unresolved_count": unresolved, "message": message}


@contextmanager
def _session(root):
    with protected_root(root), directory_ownership(root), protected_state_exclusion(root):
        path = find_state_database(root)
        if path is None:
            raise Problem("state_not_found", "현재 작업 사본의 DB가 필요합니다. 연결한 프로젝트에서 실행하세요. "
                          "기존 DB가 유실됐다면 남은 자료를 보존하고 빈 DB를 만들지 마세요.", 3)
        with protected_directory(path.parent):
            yield path


def run(root, args, stream, output):
    try:
        if args.action == "cleanup":
            return backup_cleanup.run(args, lambda: _session(root), stream, output)
        with _session(root) as path:
            with inspect_database(path) as db:
                settings = read_settings(db, root=root)
                db_id, = db.execute("SELECT db_id FROM metadata").fetchone()
                if args.action == "list":
                    return _listing(db)
                if args.action == "verify":
                    selected = next(records.registered(db, args.identifier), None)
                    if not selected:
                        if args.identifier and next(records.unconfirmed(db, args.identifier), None):
                            raise Problem("backup_unconfirmed", "등록을 확인하지 못한 사본은 복원할 수 없습니다. "
                                          "남은 자료를 보존하고 oneploom backup list에서 등록본을 확인하세요.", 3)
                        raise Problem("backup_not_found", "요청한 등록 백업이 없습니다. "
                                      "oneploom backup list로 이 프로젝트의 백업을 확인하세요.", 3)
            if args.action == "create":
                result = archive.create(path, db_id)
            else:
                result = restore.verify(path.parent, selected, db_id, settings.project_id)
            return _result(args.action, *result)
    except Problem as error:
        if args.action == "cleanup" and args.edits and error.reason in (
                "file_busy", "file_access_denied", "file_not_found", "file_changed", "unsupported_file"):
            raise Problem(error.reason, f"{error} 남아 있는 자료는 직접 지우지 마세요. 사용 중이면 해당 파일을 닫고 "
                          "oneploom backup cleanup --edits --check로 확인하세요. 중단된 정리를 그만두려면 --cancel을 사용하세요.", 3) from error
        if args.action == "cleanup" and error.reason in ("file_busy", "file_access_denied"):
            raise Problem(error.reason, "정리할 파일을 열 수 없습니다. 사용 중인 프로그램을 닫고 접근 권한을 확인한 뒤 "
                          "oneploom backup list에서 상태를 확인하세요.", 3) from error
        if error.reason != "file_not_found":
            raise
        raise Problem("backup_incomplete", "필요한 복구 자료가 없습니다. 보관본을 임의로 수정하지 말고 "
                      "oneploom backup list에서 다른 백업을 확인하세요.", 3) from error
    except OSError as error:
        raise Problem("backup_io_failed", "백업 파일을 확인하거나 저장할 수 없습니다. "
                      "여유 공간과 접근 권한을 확인하고 같은 명령으로 다시 시도하세요.", 3) from error
