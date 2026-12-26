"""등록된 범위의 파일 상태만 대조한다. 검사 결과나 승인 여부를 판단하지 않는다."""

import json
import time

from ..errors import Problem
from .catalog import changed, invalid
from .journal import Batch
from .requests import records, require_reference


MARKER_LIFETIME_SECONDS = 15 * 60


def _observe(store, task, items):
    if items["scope.json"].stamp != task.files["scope.json"]:
        raise Problem("followup_scope_changed", "파일 목록이 바뀌었습니다. 새 범위를 확인하기 전에는 원문을 읽지 않습니다.", 3)
    paths = store.parse_scope(items["scope.json"].body, paths=True)
    files = {name: item.stamp for name, item in items.items()}
    files.update(store.observe_files(paths, task.wiki_identity))
    return {"project_identity": store.identity, "wiki_identity": task.wiki_identity, "files": files}


def _saved(store, task, name, visit, now):
    item = store.inspect(task.folder + name, body=True)
    if not item.stamp or item.stamp != task.files.get(name):
        return item, {}
    try:
        data = json.loads(item.body)
        if (isinstance(data, dict) and type(data.get("recorded_at")) in (int, float)
                and 0 < data["recorded_at"] <= now and data.get("visit") == visit
                and isinstance(data.get("observation"), dict)
                and data["observation"].get("project_identity") == store.identity
                and data["observation"].get("wiki_identity") == task.wiki_identity
                and isinstance(data["observation"].get("files"), dict)):
            return item, data
    except (ValueError, RecursionError):
        pass
    return item, {}


def _status(current, checked, compact, fresh):
    result = {"status": "current" if fresh else "stale"}
    if not checked:
        result["unmarked"] = True
    if compact:
        result.update(precompact=compact["recorded_at"], unchanged=compact["observation"] == current)
    # 목록에서 빠진 경로는 다시 보여 주지 않는다. 목록 변경 자체는 scope.json으로 알린다.
    for field, snapshot in (("changed", checked), ("changed_since_precompact", compact)):
        if snapshot:
            before = snapshot["observation"]["files"]
            differences = sorted(name for name, stamp in current["files"].items()
                                 if name not in before or before[name] != stamp)
            if differences:
                result[field] = differences
    return result


def observe(store, catalog, mode, data=None):
    task = catalog.tasks[catalog.current]
    visit = catalog.selection.visit
    items = records(store, task, scope=True)
    if data:
        if set(data) != {"ref"}:
            raise invalid()
        require_reference(store, catalog, task, items, data["ref"])
    current = _observe(store, task, items)
    now = time.time()
    marker, checked = _saved(store, task, "marker.json", visit, now)
    fresh = (now - checked.get("recorded_at", 0) <= MARKER_LIFETIME_SECONDS
             and checked.get("observation") == current)
    previous, compact = store.missing, {}
    if task.files.get("precompact.json") or (mode == "pre-compact" and not fresh):
        previous, compact = _saved(store, task, "precompact.json", visit, now)
        if compact and compact["recorded_at"] <= checked.get("recorded_at", 0):
            compact = {}
    if mode == "status":
        return _status(current, checked, compact, fresh)
    if mode == "mark":
        name, old = "marker.json", marker
        if fresh and not compact:
            return {"status": "marked"}
        if _observe(store, task, items) != current:
            raise changed()
    else:
        name, old = "precompact.json", previous
        latest = compact or checked
        if (latest.get("observation") == current
                and now - latest["recorded_at"] <= MARKER_LIFETIME_SECONDS):
            return {"continue": True}
    if old.stamp and old.stamp != task.files.get(name):
        raise changed()
    data = json.dumps({"recorded_at": now, "visit": visit, "observation": current}, ensure_ascii=False).encode()
    batch = Batch(store, catalog)
    batch.watch(task, items)
    batch.write(task.folder + name, old, data)
    batch.commit(catalog, task.id, mode)
    if mode == "mark":
        return {"status": "marked"}
    return {"continue": True, "systemMessage": "압축 전 이 작업의 파일 상태를 기록했습니다."}
