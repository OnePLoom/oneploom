"""보존된 사본 중 설치와 해제가 모두 확인된 원본만 승인 대상으로 묶는다."""

from dataclasses import asdict, dataclass
from datetime import datetime
import json
from pathlib import PureWindowsPath
from uuid import UUID

from ..errors import Problem
from ..installation.edit_records import observation
from ..plans.validation import json_object
from ..platforms.windows.files import FileObservation
from ..state import cleanup
from . import records


def changed():
    return Problem("cleanup_changed", "정리할 사본이나 복원 의존이 달라졌습니다. 기존 파일을 보존하고 "
                   "oneploom backup cleanup --edits --check로 다시 확인하세요.", 3)


@dataclass(frozen=True)
class Copy:
    artifact: str
    directory: str
    directory_id: str
    file: FileObservation
    impact: dict

    @property
    def path(self):
        return self.directory + "/before"


@dataclass(frozen=True)
class Plan:
    context: dict
    copies: tuple[Copy, ...]

    @property
    def manifest_hash(self):
        return cleanup.digest({"context": self.context, "count": len(self.copies), "files": [
            {"id": item.artifact, "root": "state", "path": item.path,
             "parent": item.directory_id, "file": asdict(item.file)}
            for item in self.copies]})

    @property
    def impact_hash(self):
        return cleanup.digest({item.artifact: item.impact for item in self.copies})

    @property
    def reference(self):
        return cleanup.digest({"manifest": self.manifest_hash, "impact": self.impact_hash})

    def approve(self, db, channel):
        items = [(item.artifact, item.path, item.file, item.artifact, None, item.impact) for item in self.copies]
        return cleanup.approve(db, self, channel, target={"project_id": self.context["project"]},
                               operation="edit_cleanup", reason="해제한 설치의 수정 전 사본 정리",
                               context=self.context, items=items)


# 같은 경로를 다시 설치해도 해제된 설치 기록에만 연결한다. 종료 표시나 보호 행 하나로 판단하지 않는다.
_DETACHED = """
SELECT b.id,b.path,b.sha256,a.id,f.change_id,f.path,h.task_id,h.completed_at,d.task_id,
       e.intent_json,e.progress_json,e.result_json
FROM artifacts b JOIN attempts a ON a.id=b.attempt_id AND a.plan_id=b.plan_id
JOIN attempt_files f ON f.before_artifact_id=b.id AND f.attempt_id=a.id AND f.slot='target'
JOIN file_edits e ON e.attempt_id=a.id AND e.change_id=f.change_id
JOIN harness_installations h ON h.task_id=a.task_id AND h.plan_id=a.plan_id
JOIN harness_detachments d ON d.installation_id=h.task_id
JOIN harness_updates u ON u.task_id=d.task_id AND u.outcome='applied'
JOIN tasks t ON t.id=d.task_id AND json_extract(t.request_json,'$.operation')='project.detach'
JOIN plans p ON p.id=t.current_change_plan_id AND p.task_id=t.id
WHERE b.role='before_image' AND b.root='state' AND h.completed_at IS NOT NULL
AND json_extract(p.context_json,'$.binding.db_id')=:database
AND json_extract(p.context_json,'$.binding.project_id')=:project
AND json_extract(p.context_json,'$.binding.root_id')=:root
AND EXISTS (SELECT 1 FROM json_each(p.context_json,'$.binding.installations') WHERE key=h.task_id AND value=json_extract(a.input_json,'$.scope_hash'))
AND EXISTS (SELECT 1 FROM harness_events WHERE task_id=d.task_id AND event='applied')
AND a.kind='apply' AND a.state='ended' AND a.unresolved_reason IS NULL
AND NOT EXISTS (SELECT 1 FROM attempts n WHERE n.task_id=h.task_id
                AND (n.state<>'ended' OR n.unresolved_reason IS NOT NULL))
AND f.root='code' AND f.observation IN ('matched','different') AND e.result_json=f.observation_json
AND json_extract(e.progress_json,'$.after_removed')=1
AND NOT EXISTS (SELECT 1 FROM resource_holds r WHERE r.artifact_id=b.id AND r.released_at IS NULL)
AND NOT EXISTS (SELECT 1 FROM attempt_files other WHERE other.before_artifact_id=b.id AND other.rowid<>f.rowid)
AND NOT EXISTS (SELECT 1 FROM artifacts other WHERE other.root='state'
                AND other.id<>b.id AND replace(other.path,char(92),'/')=b.path COLLATE NOCASE)
AND ((:plan IS NULL AND NOT EXISTS (SELECT 1 FROM retired_artifacts r WHERE r.id=b.id)) OR EXISTS (
    SELECT 1 FROM cleanup_items i JOIN cleanup_claims c USING(plan_id,item_id)
    WHERE i.plan_id=:plan AND i.artifact_id=b.id))
ORDER BY b.id
"""


def eligible(db, context, *, plan=None):
    if records.pending(db):
        raise Problem("backup_in_use", "먼저 중단된 프로젝트 백업을 확인하세요. 필요한 원본을 보존합니다.", 3)
    for row in db.execute(_DETACHED, context | {"plan": plan}):
        key, path, sha, attempt, change, source, install, created, detach, intent, progress, result = row
        try:
            intent, progress, result = map(json.loads, (intent, progress, result))
            datetime.fromisoformat(created)
            folder = progress["directory"]
            file = observation(progress["before"])
            original = observation(intent["before"])
            actual = observation(result["file"])
            expected = original if result["status"] == "restored" else observation(progress["after"])
            if (folder != "edit-" + str(UUID(folder.removeprefix("edit-"))) or path != folder + "/before"
                    or key != attempt + ":before:" + change or file.sha256 != sha
                    or (original.sha256, original.size) != (file.sha256, file.size)
                    or (actual.sha256, actual.size) != (expected.sha256, expected.size)
                    or intent["project_identity"] != context["root"] or intent["target"] != "code"
                    or source != intent["path"] or PureWindowsPath(source).as_posix() != change
                    or not change.isprintable() or PureWindowsPath(source).anchor or ".." in PureWindowsPath(source).parts):
                raise changed()
            impact = {"installation": install, "installed_at": created, "detachment": detach, "source": change}
            yield Copy(key, folder, progress["directory_identity"], file, impact)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise changed() from error


def history(db):
    return db.execute(
        "SELECT c.plan_id,c.item_count,c.manifest_sha256,c.impact_sha256,t.id,d.id,d.decision,a.id,a.sequence,a.state "
        "FROM cleanup_plans c JOIN plans p ON p.id=c.plan_id JOIN tasks t ON t.id=p.task_id "
        "JOIN cleanup_decisions d ON d.plan_id=p.id JOIN attempts a ON a.plan_id=p.id "
        "WHERE t.request_json=? AND NOT EXISTS (SELECT 1 FROM cleanup_decisions n WHERE n.previous_id=d.id) "
        "AND NOT EXISTS (SELECT 1 FROM attempts n WHERE n.plan_id=p.id AND n.sequence>a.sequence) "
        "ORDER BY p.rowid DESC", (json_object({"operation": "edit_cleanup"}),)).fetchall()


def pending(db):
    rows = [row for row in history(db) if row[6] == "approved" and row[9] != "ended"]
    if not rows:
        return None
    if len(rows) != 1 or rows[0][9] != "prepared":
        raise changed()
    key, count, manifest, impact, task, decision, _, attempt, sequence, _ = rows[0]
    ids = frozenset(row[0] for row in db.execute(
        "SELECT i.artifact_id FROM cleanup_items i JOIN cleanup_claims c USING(plan_id,item_id) "
        "WHERE i.plan_id=? AND i.item_id=i.artifact_id", (key,)))
    if len(ids) != count:
        raise changed()
    return cleanup.Progress(key, task, decision, attempt, sequence, cleanup.completed(db, key)), ids, manifest, impact


def select(db, context):
    previous = pending(db)
    if not previous:
        return Plan(context, tuple(eligible(db, context))), None
    progress, ids, manifest, impact = previous
    plan = Plan(context, tuple(item for item in eligible(db, context, plan=progress.plan_id) if item.artifact in ids))
    if plan.manifest_hash != manifest or plan.impact_hash != impact:
        raise changed()
    return plan, progress
