"""Codex가 고른 작업만 읽고, 읽은 판본과 선택이 유효할 때만 저장한다."""

from dataclasses import replace
import json
from uuid import uuid4

from ..errors import Problem
from .catalog import Task, changed, digest, invalid
from .journal import Batch, DOCUMENTS, OBSERVATIONS, complete


MODES = {"list", "read", "create", "select", "check", "save", "finish", "recover"}


def _text(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise invalid()
    try:
        return value.encode()
    except UnicodeError as error:
        raise invalid() from error


def _scope(store, value):
    store.validate_scope(value)
    return _text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def records(store, task, *, body=False, scope=False):
    store.check_task(task.folder, task.files.get("directory"))
    result = {name: store.inspect(task.folder + name, body=body or scope and name == "scope.json")
              for name in DOCUMENTS}
    if not all(item.stamp for item in result.values()):
        raise Problem("followup_incomplete", "등록한 작업의 메모나 파일 범위가 없습니다. 원본과 기존 보관본을 확인하세요.", 3)
    return result


def _unconfirmed(task, items):
    return any(task.files.get(name) != value.stamp for name, value in items.items())


def _edited(task, items):
    return any(not item.same_source(task.files.get(name)) for name, item in items.items())


def _reference(store, catalog, task, items):
    if task.id != catalog.current:
        return None
    selection = catalog.selection
    return digest(store.version, selection.session, selection.visit, task.id, task.revision,
                  [items[name].stamp for name in DOCUMENTS])[:32]


def require_reference(store, catalog, task, items, ref):
    if not ref or ref != _reference(store, catalog, task, items):
        raise changed()


def _memo(body):
    try:
        note = body.decode("utf-8-sig")
    except UnicodeError as error:
        raise invalid() from error
    if not note.strip() or "\x00" in note:
        raise Problem("followup_incomplete", "진행 메모가 비어 있거나 내용을 읽을 수 없습니다. 원본을 확인하세요.", 3)
    return note


def _describe(store, catalog, key, *, body=False):
    task = catalog.tasks[key]
    items = records(store, task, body=body)
    result = {**task.info(), "ref": _reference(store, catalog, task, items)}
    if result["ref"]:
        result["role_key"] = digest(task.id, catalog.selection.session)[:12]
        if key in catalog.other_selections:
            result["shared"] = True
    if _unconfirmed(task, items):
        if _edited(task, items):
            result["edited"] = True
        if any(item.access_changed(task.files.get(name)) for name, item in items.items()):
            result["access_changed"] = True
        if not body:
            result["ref"] = None
    if task.wiki_identity and task.wiki_identity != store.wiki:
        result["wiki_changed"] = True
    if body:
        result["note"] = _memo(items["active.md"].body)
        # 메모를 분리할 때 보고서까지 옮기지는 않는다. 처음 맡은 위치만 알려 주고
        # 참조할 파일과 권한은 현재 요청에서 판단한다.
        origin = task.files.get("reference_root")
        if origin is None or origin == store.record_root:
            folder = store.folder if origin else store.folder / task.folder
            result["reference_base"] = folder.relative_to(store.root).as_posix()
        try:
            result["scope"] = store.parse_scope(items["scope.json"].body)
        except Problem as error:
            # 잘못 편집한 목록을 따라가거나 유효한 메모까지 숨기지 않는다.
            if error.reason != "followup_scope_invalid":
                raise
            result["scope_unavailable"] = error.reason
    return result


def _index(batch, target):
    """표시할 내용이 바뀌었을 때만, 제품이 만든 목록만 바꾼다."""
    previous = batch.previous
    if not target.index_stamp or previous.index() == target.index() and previous.index_stamp:
        return target
    current = batch.workspace.inspect("active.md")
    if "active.md" in batch.guards and current.stamp != batch.guards["active.md"]:
        raise changed()
    if previous.index_stamp and not current.same_source(previous.index_stamp):
        return replace(target, index_stamp=None)
    batch.write("active.md", current, target.index() if target.tasks else None)
    return target


def _split(batch, task):
    # 사용자가 직접 편집한 원본은 원래 경로에 둔다. 그 경우 목록은 DB에서만 보여 준다.
    if task.keep:
        return task
    store = batch.workspace
    items = records(store, task, body=True)
    items.update({name: store.inspect(name, body=True) for name in OBSERVATIONS})
    batch.watch(task, items)
    if _unconfirmed(task, items):
        return task
    child = replace(task, at_root=False, revision=uuid4().hex,
                    files={**task.files, "reference_root": store.record_root})
    batch.create.add(child.id)
    for name, item in items.items():
        if item.stamp:
            batch.write(child.folder + name, store.missing, item.body, access=item.access)
            if name != "active.md":
                batch.write(name, item, None)
    return child


def _create(batch, data, session):
    store = batch.workspace
    previous = batch.previous
    tasks = previous.tasks.copy()
    root = next((t for t in tasks.values() if t.at_root), None)
    first = not tasks and not any(store.exists(name) for name in DOCUMENTS + OBSERVATIONS)
    scope = data.get("scope", {})
    note = data["note"]
    payload = _scope(store, scope)
    task = Task(uuid4().hex, data["title"], data.get("status", "open"), first, uuid4().hex,
                store.wiki if scope.get("wiki") else None, {"directory": store.record_root} if first else {})
    tasks[task.id] = task
    target = replace(previous, tasks=tasks).select(task.id, session)
    if not first:
        batch.create.add(task.id)
    batch.write(task.folder + "active.md", store.missing, note)
    batch.write(task.folder + "scope.json", store.missing, payload)
    if root:
        tasks[root.id] = _split(batch, root)
        if not tasks[root.id].at_root:
            target = replace(target, index_stamp="creating")
    return target


def _save(batch, task, items, data):
    store = batch.workspace
    wiki = task.wiki_identity
    payloads = {}
    if "note" in data:
        payloads["active.md"] = data["note"]
    if "scope" in data:
        payloads["scope.json"] = _scope(store, data["scope"])
        wiki = store.wiki if data["scope"].get("wiki") else None
    for name, body in payloads.items():
        if items[name].body != body:
            batch.write(task.folder + name, items[name], body)
    target = batch.previous
    files = task.files.copy()
    for name in payloads:
        if not items[name].access_changed(files.get(name)):
            files[name] = items[name].stamp
    updated = replace(task, title=data.get("title", task.title), status=data.get("status", task.status),
                      keep=task.keep or _edited(task, items), wiki_identity=wiki, files=files)
    if batch.writes or updated != task:
        updated = replace(updated, revision=uuid4().hex)
        target = replace(target, tasks={**target.tasks, task.id: updated})
    return target


def _finish(batch, task, items):
    keep = task.keep or _unconfirmed(task, items)
    for name in OBSERVATIONS:
        item = batch.workspace.inspect(task.folder + name)
        if item.stamp and item.stamp == task.files.get(name):
            batch.write(task.folder + name, item, None)
    if not keep:
        for name, item in items.items():
            batch.write(task.folder + name, item, None)
    if not task.at_root:
        batch.retire.add(task.id)
    return batch.previous.without(task.id), keep


def _fields(mode, data):
    required, allowed = {
        "list": ((), ()), "read": ((), ("id",)), "select": (("id", "base"), ()),
        "create": (("title", "note", "base"), ("scope", "status")),
        "save": (("ref",), ("title", "note", "scope", "status")), "finish": (("ref",), ()),
        "check": (("ref",), ()),
        "recover": (("base", "action"), ()),
    }[mode]
    if not isinstance(data, dict) or set(data) - set(required + allowed) or set(required) - set(data):
        raise invalid()
    if "id" in data and not isinstance(data["id"], str):
        raise invalid()
    if "title" in data:
        _text(data["title"])
    if "note" in data:
        # 저장 직후 같은 처리기로 읽지 못할 메모는 작업을 만들거나 원본을 옮기기 전에 거부한다.
        body = _text(data["note"])
        _memo(body)
        return dict(data, note=body)
    return data


def _committed(response, previous, task):
    """대기를 처음 확정한 호출만 질문한다. 이후 조회는 이미 확정된 보류를 보여 준다."""
    if task.status == "waiting" and (previous is None or previous.status != "waiting"):
        response.update(id=task.id, question="ask_once",
                        next="이 작업의 보류를 풀려면 어떤 결정이 필요한지 이번 답변에서 한 번 질문하세요.")
    return response


def run(store, session, mode, data):
    data = _fields(mode, data)
    catalog = store.load(session)
    pending = catalog.pending
    base = digest(store.version, catalog.revision, session, pending and pending["id"], pending and pending["phase"])[:32]
    if mode == "list":
        result = {"base": base, "current": catalog.current, "latest": catalog.latest,
                  "tasks": [t.info() for t in catalog.tasks.values()]}
        if pending:
            result["pending"] = {k: pending[k] for k in ("task", "mode", "phase", "from")}
            result["pending"]["same_session"] = pending["session"] == session
            result["pending"]["title"] = pending["title"]
        return result
    if "base" in data and data["base"] != base:
        raise changed()
    if mode == "recover":
        if not pending or data["action"] not in ("continue", "cancel") or not session:
            raise invalid()
        result = complete(store, catalog, cancel=data["action"] == "cancel")
        if pending["phase"] == "prepared" and result["status"] == "applied" and pending["mode"] in ("create", "save"):
            # 저장을 마친 창이 원래 창과 다를 수 있다. 이 창의 선택은 건드리지 않는다.
            key = pending["task"]
            return _committed(result, catalog.tasks.get(key), store.load(session).tasks[key])
        return result
    key = data.get("id", catalog.current)
    if pending and (mode != "read" or key in (pending["task"], pending["from"])
                    or key in pending["folders"] or catalog.tasks.get(key) and catalog.tasks[key].at_root):
        raise Problem("followup_pending", "기록하던 중에 멈췄습니다. oneploom followup list로 대상과 단계를 확인하세요. "
                      "현재 지시가 같은 경우에만 남은 저장을 이어 가세요.", 3)
    if mode != "create" and key not in catalog.tasks:
        raise changed()
    if mode == "read":
        return _describe(store, catalog, key, body=True)
    batch = Batch(store, catalog)
    keep = False
    if mode == "create":
        target = _create(batch, data, session)
        key = target.current
    else:
        task = catalog.tasks[key]
        items = records(store, task, body=mode in ("save", "select"))
        batch.watch(task, items)
        if mode != "select":
            require_reference(store, catalog, task, items, data["ref"])
        if mode == "select":
            _memo(items["active.md"].body)
            target = catalog.select(key, session)
        elif mode == "check":
            result = {"status": "current"}
            if key in catalog.other_selections:
                result["shared"] = True
            return result
        elif mode == "finish":
            target, keep = _finish(batch, task, items)
        else:
            target = _save(batch, task, items, data)
    result = batch.commit(_index(batch, target), key, mode)
    if mode == "finish":
        return {"status": "closed", "kept": keep}
    response = _describe(store, result, key, body=mode == "select")
    return _committed(response, catalog.tasks.get(key), result.tasks[key])
