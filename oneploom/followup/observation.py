"""등록된 범위의 파일 상태만 대조한다. 검사 결과나 승인 여부를 판단하지 않는다."""

import json
import time

from ..errors import Problem
from .catalog import changed
from .journal import Batch
from .requests import records


MARKER_LIFETIME_SECONDS = 15 * 60


def _observe(store, task, items):
    if items["scope.json"].stamp != task.files["scope.json"]:
        raise Problem("followup_scope_changed", "파일 목록이 바뀌었습니다. 새 범위를 확인하기 전에는 원문을 읽지 않습니다.", 3)
    paths = store.parse_scope(items["scope.json"].body, paths=True)
    files = {name: item.stamp for name, item in items.items()}
    files.update(store.observe_files(paths, task.wiki_identity))
    return {"project_identity": store.identity, "wiki_identity": task.wiki_identity, "files": files}


def _saved(store, task, name, visit):
    item = store.inspect(task.folder + name, body=True)
    if not item.stamp or item.stamp != task.files.get(name):
        return item, {}
    try:
        data = json.loads(item.body)
        if (isinstance(data, dict) and type(data.get("recorded_at")) in (int, float)
                and data.get("visit") == visit):
            return item, data
    except (ValueError, RecursionError):
        pass
    return item, {}


def observe(store, catalog, mode):
    task = catalog.tasks[catalog.current]
    visit = catalog.selection.visit
    items = records(store, task, scope=True)
    current = _observe(store, task, items)
    marker, checked = _saved(store, task, "marker.json", visit)
    now = time.time()
    fresh = (now - MARKER_LIFETIME_SECONDS <= checked.get("recorded_at", 0) <= now
             and checked.get("observation") == current)
    if mode == "status":
        result = {"status": "current" if fresh else "stale"}
        _, saved = _saved(store, task, "precompact.json", visit)
        reference = checked
        if saved and checked.get("recorded_at", 0) < saved["recorded_at"] <= now:
            result.update(precompact=saved["recorded_at"], unchanged=saved["observation"] == current)
            reference = saved
        if reference:
            before = reference["observation"]["files"]
            after = current["files"]
            differences = sorted(key for key in before.keys() | after.keys()
                                 if key not in before or key not in after or before[key] != after[key])
            if differences:
                result["changed"] = differences
        return result
    if mode == "mark":
        name, old = "marker.json", marker
        if fresh:
            return {"status": "marked"}
        if _observe(store, task, items) != current:
            raise changed()
    else:
        if fresh:
            return {"continue": True}
        name = "precompact.json"
        old, last = _saved(store, task, name, visit)
        if (last.get("observation") == current
                and checked.get("recorded_at", 0) < last["recorded_at"] <= now
                and now - last["recorded_at"] <= MARKER_LIFETIME_SECONDS):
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
