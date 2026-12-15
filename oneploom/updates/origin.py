"""설치 계획에서 실제로 배치한 자산과 별도로 보존한 공식 생성 입력만 사용한다."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import base64
import json
import re

from ..errors import Problem
from ..harness import bundle, installation
from ..platforms.windows.files import directory_identity
from ..projects.loading import load_connection
from ..projects.store import read_settings, pending_connection_tasks
from ..state.database import inspect_database


@dataclass(frozen=True)
class Origin:
    database: Path
    binding: dict
    version: str
    assets: dict
    instructions: str
    template: bytes
    managed_block: bool
    hook_entries: dict


def _unknown():
    return Problem("update_baseline_unknown", "이 작업 사본에서 이전 배포 기준과 소유 범위를 확인할 수 없습니다. "
                   "원본을 유지했습니다. 최초 설치 기록이 있는 사본에서 갱신하거나 팀의 적용본을 사용해 주세요.", 3)


def version_key(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:(\.dev|a|b|rc)(\d+))?", value)
    if not match:
        raise Problem("update_version", "지원되는 배포 버전과 현재 설치의 호환 조건을 확인해 주세요.", 3)
    major, minor, patch, phase, number = match.groups()
    return int(major), int(minor), int(patch), (".dev", "a", "b", "rc", None).index(phase), int(number or 0)


def origin(root):
    connection = load_connection(root)
    base = installation.read_installation(root)
    if not base:
        raise _unknown()
    plans = {base.reference()["task_id"]: base}
    for options in ({"git": True}, {"explainers": True}):
        extension = installation.read_installation(root, **options)
        if extension:
            plans[extension.reference()["task_id"]] = extension
    if not all(p.completed for p in plans.values()):
        raise Problem("harness_plan_pending", "먼저 진행 중인 하네스 설치를 마치거나 취소해 주세요.", 3)
    with inspect_database(base.state_path) as db:
        saved = read_settings(db, root=root)
        if next(pending_connection_tasks(db), None) is not None:
            raise Problem("connection_plan_pending", "진행 중인 WIKI 연결을 마치거나 취소한 뒤 갱신하세요.", 3)
        latest = db.execute("SELECT task_id,version,source_json,sha256 FROM harness_release").fetchone()
    binding = {"project_root": str(root), "project_id": saved.project_id, "root_id": directory_identity(root),
               "db_id": base.review.db_id, "wiki_id": directory_identity(connection.wiki_root),
               "revision": saved.revision, "installations": {key: plan.review.sha256 for key, plan in plans.items()},
               "release": latest[0] if latest else None}
    context = base.scope()["change"]["context"]
    try:
        name = context["instructions_path"]
        if name not in ("AGENTS.override.md", "AGENTS.md"):
            raise _unknown()
        if latest:
            if sha256(latest[2].encode()).hexdigest() != latest[3]:
                raise _unknown()
            source = json.loads(latest[2])
            version = latest[1]
            if not set(source["installations"]) <= set(plans) or base.reference()["task_id"] not in source["installations"]:
                raise _unknown()
            assets = {k: v.encode() for k, v in source["assets"].items()}
        else:
            source = context["distribution"]
            version = context["version"]
            assets = {}
        for key, plan in plans.items():
            if latest and key in source["installations"]:
                continue
            part = plan.scope()["change"]["context"]
            for path in part["distribution"]["files"]:
                if path in assets:
                    raise _unknown()
                assets[path] = base64.b64decode(part["candidates"][path], validate=True)
            if version_key(part["version"]) > version_key(version):
                version = part["version"]
        if not set(bundle.assets()) <= set(assets) or set(assets) - set(bundle.assets(explainers=True, git=True)):
            raise _unknown()
        return Origin(base.state_path, binding, version, assets, name, source["template"].encode(),
                      source["managed_block"], source["hooks"])
    except (ValueError, KeyError, AttributeError, TypeError) as error:
        raise _unknown() from error
