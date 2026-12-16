"""백업 정리의 승인 범위, 소비 차단과 실제 파일별 결과를 구별해 저장한다."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json

from ..errors import Problem
from ..plans.validation import json_object
from ..platforms.windows.files import FileObservation
from ..state import cleanup
from . import records
from .inventory import Inventory, changed


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Plan:
    context: dict
    inventory: Inventory
    impact: dict

    @property
    def target(self):
        return self.context["target"]

    @property
    def manifest_hash(self):
        items = [{"id": name, "root": "state", "path": f"backups/{self.target}/{name}",
                  "backup": self.target, "file": asdict(observed)}
                 for name, observed in sorted(self.inventory.files.items())]
        return cleanup.digest({"context": self.context, "directories": self.inventory.directories,
                       "count": len(items), "items": items})

    @property
    def impact_hash(self):
        return cleanup.digest({name: self.impact for name in self.inventory.files})

    @property
    def reference(self):
        return cleanup.digest({"manifest": self.manifest_hash, "impact": self.impact_hash})


def history(db):
    rows = db.execute(
        "SELECT DISTINCT i.backup_id,d.decision,a.state FROM cleanup_items i "
        "JOIN cleanup_claims c USING(plan_id,item_id) JOIN cleanup_decisions d USING(plan_id) "
        "JOIN attempts a ON a.plan_id=i.plan_id JOIN tasks t ON t.id=a.task_id "
        "WHERE t.request_json=? AND NOT EXISTS (SELECT 1 FROM cleanup_decisions n WHERE n.previous_id=d.id) "
        "AND NOT EXISTS (SELECT 1 FROM attempts n WHERE n.plan_id=a.plan_id AND n.sequence>a.sequence)",
        (json_object({"operation": "backup_cleanup"}),))
    for key, decision, state in rows:
        status = "cancelled" if decision != "approved" else "completed" if state == "ended" else "pending"
        yield {"id": key, "status": status}


def require_unused(db, key):
    # 사본의 과거 ID 참조와 달리, 진행 중인 복구와 미해제 보호는 실제 파일에 의존한다.
    needed = db.execute(
        "SELECT 1 FROM resource_holds WHERE backup_id=? AND released_at IS NULL "
        "UNION ALL SELECT 1 FROM transitions WHERE backup_id=? AND activated_at IS NULL "
        "UNION ALL SELECT 1 FROM backup_repairs r JOIN attempts a ON a.id=r.attempt_id "
        "WHERE (r.backup_id=? OR r.source_backup_id=?) AND (a.state<>'ended' OR a.unresolved_reason IS NOT NULL) "
        "UNION ALL SELECT 1 FROM backups WHERE id<>? AND manifest_path=? LIMIT 1",
        (key, key, key, key, key, f"backups/{key}/manifest.json")).fetchone()
    if needed or records.pending(db):
        raise Problem("backup_in_use", "사용 중인 백업이거나 끝나지 않은 준비가 있습니다. "
                      "해당 작업을 마친 뒤 정리 범위를 다시 확인하세요.", 3)


def _current(db, key):
    return db.execute(
        "SELECT p.id,p.task_id,d.id,a.id,a.sequence,d.decision,a.state,p.context_json,"
        "cp.item_count,cp.manifest_sha256,cp.impact_sha256 "
        "FROM cleanup_plans cp JOIN plans p ON p.id=cp.plan_id "
        "JOIN cleanup_decisions d ON d.plan_id=p.id JOIN attempts a ON a.plan_id=p.id "
        "WHERE EXISTS (SELECT 1 FROM cleanup_items i WHERE i.plan_id=p.id AND i.backup_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM cleanup_decisions n WHERE n.previous_id=d.id) "
        "ORDER BY a.sequence DESC LIMIT 1", (key,)).fetchone()


def load(db, key):
    row = _current(db, key)
    if not row:
        return None
    plan_id, task, decision, attempt, sequence, choice, state, raw, count, manifest, impact = row
    if state == "ended" or choice != "approved":
        raise Problem("backup_retired", "이미 정리를 마쳤거나 중지한 백업입니다. "
                      "oneploom backup list에서 남은 등록본을 확인하세요.", 3)
    items = db.execute(
        "SELECT i.item_id,i.path,i.identity_json,i.sha256,i.bytes,i.impact_json FROM cleanup_items i "
        "JOIN cleanup_claims c USING(plan_id,item_id) WHERE i.plan_id=? AND i.backup_id=? "
        "AND i.root='state' ORDER BY i.item_id", (plan_id, key)).fetchall()
    if len(items) != count:
        raise changed()
    try:
        context = json.loads(raw)
        files = {}
        for name, path, identity, sha, size, effect in items:
            if path != f"backups/{key}/{name}" or effect != items[0][-1]:
                raise changed()
            files[name] = FileObservation(**json.loads(identity), sha256=sha, size=size)
        inventory = Inventory(files, context.pop("directories"))
        plan = Plan(context, inventory, json.loads(items[0][-1]))
        if plan.target != key or plan.manifest_hash != manifest or plan.impact_hash != impact:
            raise changed()
    except (TypeError, ValueError, KeyError) as error:
        raise changed() from error
    return plan, cleanup.Progress(plan_id, task, decision, attempt, sequence, cleanup.completed(db, plan_id))


def _approve(db, plan, channel):
    items = [(name, f"backups/{plan.target}/{name}", file, None, plan.target, plan.impact)
             for name, file in plan.inventory.files.items()]
    current = cleanup.approve(db, plan, channel, target={"backup_id": plan.target}, operation="backup_cleanup",
                              reason="선택한 백업 정리", context=plan.context | {"directories": plan.inventory.directories},
                              items=items)
    # 중단 중 새 백업이 등록돼도 승인 당시 남기기로 한 사본이 재개 시점까지 필요하다.
    db.execute("INSERT INTO resource_holds(id,task_id,backup_id,reason,created_at) VALUES(?,?,?,?,?)",
               (current.plan_id, current.task_id, plan.impact["retained"], "정리에 필요한 복원본", _now()))
    return current


def claim(db, plan, previous, channel, attempt, assessment):
    """이미 승인한 목록 전체를 한 트랜잭션에서 복원 대상에서 제외한다."""
    require_unused(db, plan.target)
    if previous:
        if load(db, plan.target) != (plan, previous):
            raise changed()
        current = previous
    else:
        if _current(db, plan.target) or not channel:
            raise changed()
        current = _approve(db, plan, channel)
    return cleanup.begin(db, plan, current, attempt, assessment)


def check_attempt(db, plan, progress):
    row = _current(db, plan.target)
    if (not row or row[:5] != (progress.plan_id, progress.task_id, progress.decision_id, progress.attempt_id,
                               progress.sequence) or row[5:7] != ("approved", "prepared")):
        raise changed()
    if not db.execute("SELECT 1 FROM resource_holds WHERE id=? AND task_id=? AND backup_id=? AND released_at IS NULL",
                      (progress.plan_id, progress.task_id, plan.impact["retained"])).fetchone():
        raise changed()
    require_unused(db, plan.target)


def finish(db, plan, progress, *, cancel=False):
    if cancel:
        if load(db, plan.target) != (plan, progress):
            raise changed()
        cleanup.cancel(db, progress, plan.manifest_hash, plan.impact_hash)
    else:
        check_attempt(db, plan, progress)
        if not db.execute("SELECT 1 FROM observed_cleanups WHERE plan_id=?", (progress.plan_id,)).fetchone():
            raise changed()
    now = _now()
    released = db.execute("UPDATE resource_holds SET released_at=?,release_reason=? "
                          "WHERE id=? AND task_id=? AND backup_id=? AND released_at IS NULL",
                          (now, "정리 취소" if cancel else "정리 완료", progress.plan_id, progress.task_id,
                           plan.impact["retained"]))
    if released.rowcount != 1:
        raise changed()
    cleanup.end(db, progress)
