"""등록된 범위의 파일 상태만 대조한다. 검사 결과나 승인 여부를 판단하지 않는다."""

from dataclasses import replace
import json
import time

from ..errors import Problem
from .catalog import changed, invalid
from .journal import Batch
from .requests import records, require_reference


MARKER_LIFETIME_SECONDS = 15 * 60


def _observe(store, task, items):
    scope = items["scope.json"]
    if not scope.same_source(task.files["scope.json"]):
        raise Problem("followup_scope_changed", "파일 목록이 바뀌었습니다. 새 범위를 확인하기 전에는 원문을 읽지 않습니다.", 3)
    paths = store.parse_scope(scope.body, paths=True)
    files = {name: item.source for name, item in items.items()}
    files.update(store.observe_files(paths, task.wiki_identity))
    return {"project_identity": store.identity, "wiki_identity": task.wiki_identity, "files": files}


def _saved(store, task, name, visits):
    """공유 메모와 달리 확인과 압축은 각 창에서 현재 선택한 동안만 유효하다."""
    item = store.inspect(task.folder + name, body=True)
    if not item.same_source(task.files.get(name)):
        return item, {}
    try:
        data = json.loads(item.body)
    except (ValueError, RecursionError):
        return item, {}
    if not isinstance(data, dict) or not isinstance(data.get("visits"), dict):
        return item, {}
    snapshots = {}
    for visit, record in data["visits"].items():
        if visit not in visits or not isinstance(record, dict):
            continue
        when, order, observation = record.get("recorded_at"), record.get("order"), record.get("observation")
        if (type(when) in (int, float) and when > 0 and type(order) is int and order > 0
                and isinstance(observation, dict)
                and observation.get("project_identity") == store.identity
                and observation.get("wiki_identity") == task.wiki_identity
                and isinstance(observation.get("files"), dict)):
            snapshots[visit] = record
    return item, snapshots


def _recent(snapshot, current, now):
    return (snapshot.get("observation") == current
            and 0 <= now - snapshot["recorded_at"] <= MARKER_LIFETIME_SECONDS)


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


def _reviewed_access(task, items, ref):
    updates = {name: item.stamp for name, item in items.items() if item.access_changed(task.files.get(name))}
    if updates and not ref:
        raise Problem("followup_access_changed", "진행 기록의 접근 조건이 달라졌습니다. 현재 작업을 다시 읽고 "
                      "허용된 범위를 확인한 뒤 그 판본으로 대조하세요.", 3)
    return updates


def _refresh_access(batch, task, updates):
    """확인한 작업과 표시용 목록만 갱신한다. 실제 파일의 접근 규칙은 바꾸지 않는다."""
    catalog = batch.previous
    if catalog.index_stamp:
        index = batch.workspace.inspect("active.md")
        if index.access_changed(catalog.index_stamp):
            batch.guards["active.md"] = index.stamp
            catalog = replace(catalog, index_stamp=index.stamp)
    if updates:
        task = replace(task, files=task.files | updates)
        catalog = replace(catalog, tasks={**catalog.tasks, task.id: task})
    return catalog


def observe(store, catalog, mode, data=None):
    task = catalog.tasks[catalog.current]
    visit = catalog.selection.visit
    items = records(store, task, scope=True)
    ref = None
    if data:
        if mode == "pre-compact" or set(data) != {"ref"}:
            raise invalid()
        ref = data["ref"]
        require_reference(store, catalog, task, items, ref)
    # 접근 조건이 달라진 목록은 현재 판본을 확인한 호출만 따라간다. 훅에는 판본이 없다.
    updates = _reviewed_access(task, items, ref)
    current = _observe(store, task, items)
    now = time.time()
    marker, checks = _saved(store, task, "marker.json", catalog.active_visits)
    checked = checks.get(visit, {})
    fresh = _recent(checked, current, now)
    observations = {"marker.json": marker}
    previous, compactions, compact = store.missing, {}, {}
    if task.files.get("precompact.json") or (mode == "pre-compact" and not fresh):
        previous, compactions = _saved(store, task, "precompact.json", catalog.active_visits)
        observations["precompact.json"] = previous
        compact = compactions.get(visit, {})
        if compact and compact["order"] <= checked.get("order", 0):
            compact = {}
    updates.update(_reviewed_access(task, observations, ref))
    if mode == "status":
        result = _status(current, checked, compact, fresh)
        if updates:
            result["access_changed"] = True
        return result
    batch = Batch(store, catalog)
    batch.watch(task, items)
    if mode == "mark":
        name, old, snapshots = "marker.json", marker, checks
        target = _refresh_access(batch, task, updates) if ref else catalog
        reuse = fresh and not compact
        if reuse and target == catalog:
            return {"status": "marked"}
        batch.watch(task, observations)
        if _observe(store, task, items) != current:
            raise changed()
        if reuse:
            batch.commit(target, task.id, mode)
            return {"status": "marked"}
    else:
        target = catalog
        name, old, snapshots = "precompact.json", previous, compactions
        if _recent(compact or checked, current, now):
            return {"continue": True}
    if old.stamp and old.stamp != target.tasks[task.id].files.get(name):
        raise changed()
    # 같은 선택의 저장은 직렬로 확정된다. 시각이 같거나 조정돼도 두 기록의 순서를 잃지 않는다.
    order = (compact or checked).get("order", 0) + 1
    snapshots[visit] = {"order": order, "recorded_at": now, "observation": current}
    data = json.dumps({"visits": snapshots}, ensure_ascii=False).encode()
    batch.write(task.folder + name, old, data)
    batch.commit(target, task.id, mode)
    if mode == "mark":
        return {"status": "marked"}
    return {"continue": True, "systemMessage": "압축 전 이 작업의 파일 상태를 기록했습니다."}
