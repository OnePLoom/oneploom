"""현재 사본에 실제로 적용한 변경의 역방향만 계획한다. 파일 이름이나 내용 일치만으로 소유하지 않는다."""

import base64
from hashlib import sha256
import json
from pathlib import PureWindowsPath

from ..errors import Problem
from ..harness import bundle
from ..harness.integration import read_source
from ..installation.edit_records import FileEditJournal
from ..installation.editing import read_before_image
from ..plans.models import PlanDecision
from ..plans.store import read_current_decision
from ..platforms.windows.metadata import check_data_streams
from ..projects.config import parse_json
from ..state.database import inspect_database
from ..wiki.screening import check_content
from .comparison import Comparison, CONFIG, DETACH, HANDLER, HOOKS
from .merge import merge
from .origin import origin


def conflict(name):
    return Problem("detach_conflict", f"{name}에서 설치한 부분과 현재 변경을 구별할 수 없습니다. "
                   "팀 편집을 별도로 보존하고 설치 기록과 실제 파일을 비교한 뒤 oneploom detach --check로 다시 확인하세요.", 3)


def _edits(root, basis):
    with inspect_database(basis.database) as db:
        for plan in basis.plans.values():
            ref, = plan.review.plans
            decision = read_current_decision(db, ref.plan_id)
            if not decision or decision[3:5] != (PlanDecision.APPROVED, plan.review.sha256):
                raise conflict("설치 승인 기록")
            scope = plan.scope()
            context = scope["change"]["context"]
            for change in scope["changes"]:
                details = change["details"]
                name = details["path"]
                path = PureWindowsPath(name)
                if (name != change["id"] or path.anchor or path.as_posix() != name or ":" in name
                        or any(part.casefold() in ("..", ".git", ".oneploom") for part in path.parts)):
                    raise conflict("설치 대상")
                rows = db.execute("SELECT f.attempt_id,f.intent_json,f.progress_json,f.result_json FROM file_edits f "
                                  "JOIN attempts a ON a.id=f.attempt_id WHERE a.plan_id=? AND f.change_id=? "
                                  "AND json_extract(f.result_json,'$.status')='applied'", (ref.plan_id, name)).fetchall()
                if len(rows) != 1:
                    raise conflict(name)
                attempt, intent, progress, result = rows[0]
                intent = json.loads(intent)
                saved = json.loads(result)["file"]
                candidate = base64.b64decode(context["candidates"][name], validate=True)
                if (intent["target"] != "code" or intent["project_identity"] != basis.binding["root_id"]
                        or intent["path"] != str(path) or intent["before"] != details["before"]
                        or saved["sha256"] != details["after_sha256"] or sha256(candidate).hexdigest() != saved["sha256"]):
                    raise conflict(name)
                original = None
                if intent["before"] is not None:
                    journal = FileEditJournal(basis.database.parent, plan.review.db_id, attempt, name)
                    # 사본 자체가 이동했다면 같은 폴더 식별을 새 경로에서 대조한다.
                    original = read_before_image(journal, dict(intent, project_root=str(root)), json.loads(progress))
                yield name, original, candidate, saved, context["distribution"]


def _instructions(name, original, installed, current):
    if current == installed:
        return original
    # 하단에 추가한 구간 양쪽의 팀 편집은 줄바꿈까지 그대로 둔다.
    prefix = original or b""
    if installed.startswith(prefix):
        addition = installed[len(prefix):]
        if addition and current.count(addition) == 1:
            start = current.index(addition)
            end = start + len(addition)
            if (not start or current[start - 1:start] == b"\n") and (
                    end == len(current) or addition.endswith(b"\n") or current[end:end + 1] in (b"\n", b"\r")):
                return current[:start] + current[end:]
    if original is None:
        raise conflict(name)
    try:
        return merge(name, installed, current, original)
    except (Problem, UnicodeError) as error:
        raise conflict(name) from error


def _hooks(basis, original, installed, current, config):
    value, registered = bundle.hook_settings(current, config)
    earlier = parse_json(original.decode("utf-8-sig")) if original else {}
    groups = value.get("hooks", {})
    for event, entry in basis.hook_entries.items():
        if len(registered.get(event, [])) != 1 or groups.get(event, []).count(entry) != 1:
            raise conflict(HOOKS)
        groups[event].remove(entry)
        if not groups[event] and event not in earlier.get("hooks", {}):
            del groups[event]
    if not groups and "hooks" not in earlier:
        value.pop("hooks", None)
    if current == installed or value == earlier:
        return original
    # 새로 추가된 설정과 사용자 이벤트는 남긴다.
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if b"\r\n" in current:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8-sig" if current.startswith(b"\xef\xbb\xbf") else "utf-8")


def compare_detach(root, *, pending=None):
    basis = origin(root, detaching=True)
    if not basis:
        return None
    observed, bodies, changes = {}, {}, {}
    for name in (CONFIG, HOOKS):
        observed[name], bodies[name] = read_source(root, name)
    seen = set()
    for name, original, candidate, saved, distribution in _edits(root, basis):
        if name in seen:
            raise conflict(name)
        seen.add(name)
        if pending and name in pending.images:
            actual, current = pending.details["inputs"][name], pending.images[name]
            if sha256(current).hexdigest() != actual["sha256"]:
                raise conflict(name)
        else:
            actual, current = read_source(root, name)
        if not actual or any(actual[key] != saved[key] for key in ("identity", "file_id")):
            raise conflict(name)
        observed[name], bodies[name] = actual, current
        if name in basis.assets:
            if original is not None or current != basis.assets[name]:
                raise conflict(name)
            target = None
        elif check_content(current) or (original is not None and check_content(original)):
            raise conflict(name)
        elif name == HOOKS:
            target = _hooks(basis, original, candidate, current, bodies[CONFIG])
        else:
            if name == basis.instructions and basis.managed_block:
                old = distribution["template"].encode()
                new = basis.template
                if b"\r\n" in candidate:
                    old, new = (part.replace(b"\n", b"\r\n") for part in (old, new))
                if candidate.count(old) != 1:
                    raise conflict(name)
                candidate = candidate.replace(old, new)
            target = _instructions(name, original, candidate, current)
        if current != target:
            if target is None and not pending:
                check_data_streams(root / name)
            changes[name] = target
    if (set(basis.assets) - seen) or (basis.hook_entries and HOOKS not in seen):
        raise conflict("설치 범위")
    if HANDLER in changes and changes[HANDLER] is None:
        _, remaining = bundle.hook_settings(changes.get(HOOKS, bodies[HOOKS]), bodies[CONFIG])
        if remaining:
            raise Problem("detach_handler_in_use", "사용자가 등록한 훅이 복구 처리기를 사용합니다. "
                          "프로젝트의 hooks.json과 config.toml에서 해당 연결을 먼저 확인하세요.", 3)
    return Comparison(basis, {}, {}, observed,
                      {name: bodies[name] for name in changes}, changes, operation=DETACH)
