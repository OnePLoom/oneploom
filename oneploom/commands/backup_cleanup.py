"""백업 정리는 사용자가 확인한 한 시점에만 적용한다."""

from datetime import datetime

from ..backups import cleanup, inventory
from ..errors import Problem
from ..projects.store import read_settings
from ..state.database import inspect_database
from .inputs import read_json
from .prompts import confirm


def _approval(source, stream):
    try:
        data = read_json(source, stream)
        if not isinstance(data, dict) or set(data) != {"plan_ref", "decision", "evidence"}:
            raise ValueError
        if data["decision"] == "cancelled":
            raise Problem("user_cancelled", "백업 정리를 취소했습니다.", 4)
        evidence = data["evidence"]
        if (data["decision"] != "approved" or not isinstance(evidence, dict)
                or set(evidence) != {"channel", "response"} or evidence["channel"] not in ("agent", "terminal")
                or not isinstance(evidence["response"], str)
                or evidence["response"].strip().casefold() not in ("y", "yes", "승인")):
            raise ValueError
        return data["plan_ref"], evidence["channel"]
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise Problem("invalid_cleanup_input", "정리 전 확인한 plan_ref와 decision, 실제 응답 "
                      "evidence(channel, response)를 --input으로 전달하세요.", 2) from error


def _summary(review):
    plan = review.plan
    completed = review.progress.completed if review.progress else frozenset()
    items = [{"path": name, "bytes": observed.size, "completed": name in completed}
             for name, observed in sorted(plan.inventory.files.items())]
    size = sum(item["bytes"] for item in items if not item["completed"])
    target = datetime.fromisoformat(review.target.created).astimezone()
    survivor = datetime.fromisoformat(review.survivor.created).astimezone()
    lines = ["프로젝트 백업 정리", "",
             f"  대상  {target:%Y-%m-%d %H:%M:%S}  .oneploom/state/backups/{plan.target}/",
             f"  남길 백업  {survivor:%Y-%m-%d %H:%M:%S}  {review.survivor.id}  (별도 복원 확인)",
             f"  남은 정리 대상  {len(items) - len(completed)}개, 최대 {size:,}바이트", ""]
    lines.extend(f"  {'처리됨' if item['completed'] else '대상'}  {item['path']}" for item in items)
    lines.extend(["", "대상 시점의 작업 기록과 보존 파일은 이 사본으로 복원할 수 없게 됩니다.",
                  "현재 DB와 작업 메모, 프로젝트 코드와 WIKI는 유지합니다."])
    if review.progress:
        lines.append(f"승인한 정리를 이어가려면 oneploom backup cleanup {plan.target} --resume을 실행하세요.")
    return {"operation": "backup.cleanup", "status": "pending" if review.progress else "available",
            "id": plan.target, "created_at": review.target.created, "plan_ref": plan.reference,
            "retained": {"id": review.survivor.id, "created_at": review.survivor.created, "verified": True},
            "files": items, "remaining_bytes": size, "message": "\n".join(lines)}


def _apply(path, review, channel):
    try:
        cleanup.apply(path, review, channel)
    except (OSError, Problem) as error:
        reason = error.reason if isinstance(error, Problem) else "backup_io_failed"
        raise Problem(reason, "정리를 끝내지 못했습니다. oneploom backup list에서 남은 범위를 확인하세요. "
                      "사용 중인 파일을 닫고 변경된 자료는 보존하세요.", 3) from error
    return {"operation": "backup.cleanup", "status": "completed", "id": review.target.id,
            "retained_id": review.survivor.id, "message": f"선택한 백업을 정리했습니다. {review.target.id}\n"
            f"남은 복원 확인본  {review.survivor.id}"}


def run(args, session, stream, output):
    approval = _approval(args.input, stream) if args.apply else None
    with session() as path:
        with inspect_database(path) as db:
            settings = read_settings(db, root=path.parent.parent.parent)
            db_id, = db.execute("SELECT db_id FROM metadata").fetchone()
        if args.cancel:
            cleanup.cancel(path, args.identifier)
            return {"operation": "backup.cleanup", "status": "cancelled",
                    "message": "추가 정리를 중지했습니다. 남은 파일은 보존하며 이미 제거한 파일은 복원하지 않습니다."}
        review = cleanup.review(path, args.identifier, db_id, settings.project_id)
        if args.resume:
            if not review.progress:
                raise Problem("cleanup_not_pending", "승인한 정리가 없습니다. --check로 먼저 확인하세요.", 3)
            return _apply(path, review, None)
        if approval:
            if review.progress or approval[0] != review.plan.reference:
                raise inventory.changed()
            return _apply(path, review, approval[1])

    result = _summary(review)
    if args.check or args.json or review.progress:
        return result
    if not stream.isatty() or not output.isatty():
        raise Problem("cleanup_confirmation_required", "정리할 범위를 --check로 확인한 뒤 "
                      "대화형 터미널에서 실행하거나 --apply와 --input으로 승인하세요.", 3)
    print(result["message"], file=output)
    _, agreed = confirm(stream, output, "위 백업 하나를 정리할까요?", default=False)
    if not agreed:
        raise Problem("user_cancelled", "백업 정리를 취소했습니다. 기존 자료를 유지합니다.", 4)
    with session() as path:
        return _apply(path, review, "terminal")
