"""설치 계획에서 실제로 배치한 자산과 별도로 보존한 공식 생성 입력만 사용한다."""

from dataclasses import dataclass
from pathlib import Path

from ..errors import Problem
from ..harness import bundle, installation
from ..platforms.windows.files import directory_identity
from ..projects.loading import load_connection
from ..projects.store import read_settings, pending_connection_tasks
from ..releases.versions import version_key
from ..state.database import inspect_database


@dataclass(frozen=True)
class Origin:
    database: Path
    binding: dict
    versions: dict
    assets: dict
    instructions: str
    template: bytes
    managed_block: bool
    hook_entries: dict
    plans: dict

    @property
    def newest_version(self):
        return max(self.versions.values(), key=version_key)


def upgrade_available(versions, selected):
    """모든 구성을 유지하거나 올릴 수 있고, 그중 올릴 것이 있을 때만 제안한다."""
    installed = [version_key(value) for value in versions.values()]
    target = version_key(selected)
    return min(installed) < target and max(installed) <= target


def _unknown():
    return Problem("update_baseline_unknown", "이 작업 사본에서 이전 배포 기준과 소유 범위를 확인할 수 없습니다. "
                   "원본을 유지했습니다. 최초 설치 기록이 있는 사본에서 갱신하거나 팀의 적용본을 사용해 주세요.", 3)


def origin(root, *, detaching=False):
    connection = load_connection(root)
    base = installation.read_installation(root)
    if not base:
        if detaching:
            return None
        raise _unknown()
    plans = {base.reference()["task_id"]: base}
    for options in ({"git": True}, {"explainers": True}):
        extension = installation.read_installation(root, check_files=not detaching, **options)
        if extension:
            plans[extension.reference()["task_id"]] = extension
    if not all(p.completed for p in plans.values()):
        raise Problem("harness_plan_pending", "먼저 진행 중인 하네스 설치를 마치거나 취소해 주세요.", 3)
    with inspect_database(base.state_path) as db:
        saved = read_settings(db, root=root)
        if next(pending_connection_tasks(db), None) is not None:
            action = "해제" if detaching else "갱신"
            raise Problem("connection_plan_pending", "진행 중인 WIKI 연결을 먼저 마치거나 취소해 주세요. "
                          f"그다음 하네스 {action} 범위를 다시 확인해 주세요.", 3)
        latest = installation.read_release(db)
        last_outcome = db.execute("SELECT MAX(id) FROM harness_events WHERE event IN ('applied','restored')").fetchone()[0]
    binding = {"project_root": str(root), "project_id": saved.project_id, "root_id": directory_identity(root),
               "db_id": base.review.db_id, "wiki_id": directory_identity(connection.wiki_root),
               "revision": saved.revision, "installations": {key: plan.review.sha256 for key, plan in plans.items()},
               "release": latest[0] if latest else None, "last_outcome": last_outcome}
    context = base.scope()["change"]["context"]
    try:
        name = context["instructions_path"]
        if not detaching and name not in ("AGENTS.override.md", "AGENTS.md"):
            raise _unknown()
        if latest:
            source = latest[2]
            version = latest[1]
            if not set(source["installations"]) <= set(plans) or base.reference()["task_id"] not in source["installations"]:
                raise _unknown()
            assets = {k: v.encode() for k, v in source["assets"].items()}
        else:
            source = context["distribution"]
            version = context["version"]
            assets = {}
        versions = {"harness": version}
        for key, plan in plans.items():
            if latest and key in source["installations"]:
                continue
            scope = plan.scope()
            part = scope["change"]["context"]
            generated = installation.generated_assets(part)
            if assets.keys() & generated.keys():
                raise _unknown()
            assets.update(generated)
            # 추가 설치는 해당 기능의 기준만 바꾼다. 팀이 소유한 파일은 제외한다.
            if generated and part["version"] != version:
                versions[scope["request"]["extension"]] = part["version"]
        if (not detaching and not bundle.BASE_FILES <= assets.keys()) or assets.keys() - bundle.ALL_FILES:
            raise _unknown()
        return Origin(base.state_path, binding, versions, assets, name, source["template"].encode(),
                      source["managed_block"], source["hooks"], plans)
    except (ValueError, KeyError, AttributeError, TypeError) as error:
        raise _unknown() from error
