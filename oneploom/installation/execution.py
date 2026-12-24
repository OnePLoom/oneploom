"""승인된 사용자 명령 작업을 실제 파일/PATH와 짧은 DB 기록 사이에서 재개한다."""

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import uuid

from ..errors import Problem
from ..plans.validation import json_object
from ..platforms.windows.environment import UserPath, check_command_conflicts, read_user_path, with_command_path, write_user_path
from ..platforms.windows.files import FileObservation, directory_identity, protected_directory
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import local_app_data
from ..platforms.windows.security import private_directory
from .cleanup import environment_inventory, remove_environment
from .environment import inspect_environment, inspect_wheel, prepare_environment
from .files import observation, prepare_publication, publish_file
from .registration import read_registration, registration_root
from .planning import find_records
from .progress import TaskProgress
from .store import EffectKind
from .maintenance import cleanup_registration


def _body(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _effect(journal, subject):
    effects = [effect for effect in journal.effects() if effect["subject"] == subject]
    if len(effects) > 1:
        raise Problem("registration_record_conflict", "같은 등록 단계의 기록이 중복됐습니다. 기존 기록을 확인해 주세요.", 3)
    return effects[0] if effects else None


def _directory(journal, attempt, path, *, private=False):
    subject = "directory:" + str(path)
    effect = _effect(journal, subject)
    if effect is None:
        try:
            identity = directory_identity(path)
        except Problem as error:
            if error.reason != "file_not_found":
                raise
            identity = None
        effect = journal.prepare_effect(attempt, EffectKind.DIRECTORY, subject,
                                        {"path": str(path), "before": identity, "private": private})
    else:
        identity = effect["intent"]["before"]
    if effect["result"] is not None:
        if directory_identity(path) != effect["result"]["identity"]:
            raise Problem("registration_location_changed", "준비한 등록 폴더가 교체됐습니다. 현재 폴더를 보존합니다.", 3)
        return
    context = private_directory(path, create=identity is None) if private else protected_directory(path, create=identity is None, exclusive=identity is None)
    with context:
        actual = directory_identity(path)
        if identity is not None and actual != identity:
            raise Problem("registration_location_changed", "기존 등록 폴더가 바뀌었습니다.", 3)
        journal.observe(effect["id"], result={"identity": actual})


def _publish(journal, attempt, subject, target, *, before=None, body=None, source=None, detach=False):
    effect = _effect(journal, subject)
    if effect is None:
        effect = prepare_publication(journal, attempt, subject, target, before=before, body=body, source=source, detach=detach)
    if effect["result"] is not None:
        # 이후 같은 경로를 갱신한 단계가 있을 수 있다. 이전 단계로 되돌리지 않는다.
        value = effect["result"]["observation"]
        return FileObservation(**value) if value else None
    return publish_file(journal, effect)


def _environment(journal, attempt, root, context, *, progress=None):
    effects = [effect for effect in journal.effects() if effect["kind"] == EffectKind.ENVIRONMENT]
    if effects and progress is not None:
        progress.update("기존 실행 환경 확인")
    if effects and effects[-1]["result"] and "command" in effects[-1]["result"]:
        effect = effects[-1]
        path = root / effect["intent"]["relative"]
        if directory_identity(path) != effect["progress"]["identity"]:
            raise Problem("environment_changed", "준비한 Python 환경이 교체됐습니다. 현재 환경을 사용하지 않습니다.", 3)
        observed = inspect_environment(path, version=context["version"])
        if asdict(observed) != effect["result"]["command"]:
            raise Problem("environment_changed", "준비한 명령이 변경됐습니다. 현재 파일을 보존해 주세요.", 3)
        if progress is not None:
            progress.complete()
        return path, observed
    if effects and effects[-1]["result"] is None:
        effect = effects[-1]
        path = root / effect["intent"]["relative"]
        try:
            if not effect["progress"] or directory_identity(path) != effect["progress"]["identity"]:
                raise Problem("environment_unconfirmed", "환경 생성의 완료를 확인하지 못했습니다.", 3)
            observed = inspect_environment(path, version=context["version"])
        except (Problem, OSError):
            # 미완성 환경은 수정/삭제하지 않는다. 다음 후보는 또 다른 최종 위치다.
            journal.observe(effect["id"], result={"retained_incomplete": True})
        else:
            # 끊긴 동안 추가된 파일을 새 소유 목록으로 만들지 않는다.
            journal.observe(effect["id"], result={"command": asdict(observed), "inventory": None})
            if progress is not None:
                progress.complete()
            return path, observed
    relative = "envs/" + uuid.uuid4().hex
    effect = journal.prepare_effect(attempt, EffectKind.ENVIRONMENT, "environment:" + relative,
                                    {"relative": relative, "wheel": context["wheel_observation"], "version": context["version"]})
    path = root / relative
    with private_directory(path):
        journal.observe(effect["id"], progress={"identity": directory_identity(path)})
        observed = prepare_environment(path, Path(context["wheel"]),
                                       expected=FileObservation(**context["wheel_observation"]), version=context["version"],
                                       progress=progress)
    if progress is not None:
        progress.update("실행 환경 기록 확인")
    journal.observe(effect["id"], result={"command": asdict(observed), "inventory": environment_inventory(path)})
    if progress is not None:
        progress.complete()
    return path, observed


def _path(journal, attempt, context):
    current = read_user_path()
    effects = [e for e in journal.effects() if e["kind"] == EffectKind.PATH]
    effect = effects[-1] if effects else None
    before, after = journal.path_values(effect["id"]) if effect else (UserPath(**context["path_before"]), UserPath(**context["path_after"]))
    added = effect["intent"]["added"] if effect else context["path_added"]
    if effect and current == after and (effect["result"] is None or effect["result"].get("matched")):
        journal.observe(effect["id"], result={"matched": True, "added": added})
        return after, added
    if effect is None or current != before or effect["result"] is not None:
        # 승인 대상은 이 명령의 한 항목이다. 다른 프로그램의 새 항목/순서를 현재 값에서 보존한다.
        old = context["registration"]["current"] if context["registration"] else None
        proven_added = bool(old and old["path"]["added"]) or any(e["result"] and e["result"].get("matched") and e["result"].get("added") for e in effects)
        before = current
        after, added = with_command_path(before, str(Path(context["root"]) / "bin"),
                                          remove=context["operation"] == "remove", added=proven_added)
        if effect and effect["result"] is None:
            journal.observe(effect["id"], result={"matched": False, "superseded": True})
        effect = journal.prepare_effect(attempt, EffectKind.PATH, f"user-path:{len(effects) + 1}",
                                        {"added": added}, path_values=(before, after))
    if context["operation"] != "remove":
        check_command_conflicts(Path(context["root"]) / "bin" / "oneploom.exe", after)
    write_user_path(before, after)
    journal.observe(effect["id"], result={"matched": True, "added": added})
    return after, added


def _cleanup(journal, attempt, root, context):
    import hashlib

    records = {r.task_id: r for r in find_records(root)} if context["cleanup"] else {}
    removed_all = True
    for target in context["cleanup"]:
        relative = Path(target["relative"])
        if len(relative.parts) != 2 or relative.parts[0] != "envs" or relative.is_absolute():
            raise Problem("invalid_environment_inventory", "환경 제거 대상이 등록 범위를 벗어납니다.", 3)
        path = root / relative
        if Path(sys.executable).resolve().is_relative_to(path):
            raise Problem("environment_in_use", "현재 관리 도구의 Python을 제거할 수 없습니다. 외부 배포본과 별도 Python으로 실행해 주세요.", 3)
        effect = _effect(journal, "cleanup:" + target["relative"])
        if effect is None:
            effect = journal.prepare_effect(attempt, EffectKind.CLEANUP, "cleanup:" + target["relative"], target)
        result = effect["result"]
        if result is None:
            original = records.get(target["task_id"])
            if original is None or original.pending() != {k: target[k] for k in ("state_root", "db_id", "task_id")}:
                raise Problem("environment_record_missing", "환경 소유 기록을 찾지 못했습니다. 기존 자료를 보존해 주세요.", 3)
            baseline = next((e for e in original.effects() if e["id"] == target["effect_id"]), None)
            if baseline is None or baseline["intent"]["relative"] != target["relative"]:
                raise Problem("environment_record_missing", "환경 생성과 정리 대상 기록이 다릅니다.", 3)
            inventory = baseline["result"].get("inventory")
            digest = hashlib.sha256(json_object(inventory).encode()).hexdigest() if inventory else None
            if digest != target["inventory_sha256"]:
                raise Problem("environment_changed", "제거할 환경 목록이 계획 이후 달라졌습니다.", 3)
            result = remove_environment(path, inventory) if inventory else {"removed": False, "reason": "environment_inventory_missing"}
            journal.observe(effect["id"], result=result)
        removed_all = removed_all and result["removed"]
    return removed_all


def _result(journal, record, *, replayed=False):
    """같은 완료 기록의 보존 결과를 첫 실행과 재개에서 동일하게 반환한다."""
    effects = journal.effects()
    verified = next(e for e in effects if e["kind"] == EffectKind.VERIFICATION)
    current = verified["intent"]["current"]
    retained = [{"environment": e["intent"]["relative"], "reason": e["result"]["reason"]}
                for e in effects if e["kind"] == EffectKind.CLEANUP and not e["result"]["removed"]]
    result = {"status": "completed", "operation": record["operation"], "root": record["root"],
              "command": str(Path(record["root"]) / "bin" / "oneploom.exe") if current and not replayed else None,
              "previously_completed": replayed, "retained_environments": retained,
              "retained": "사용자 복원본과 필요한 작업 기록은 보존합니다."}
    if record["operation"] == "remove" and not replayed:
        # 중단 전에 제거가 끝난 뒤 다른 항목이 추가되면 마지막 재개에서는 바꿀 것이 없다.
        result["path_removed"] = any(e["path_changed"] and e["result"]["matched"]
                                     for e in effects if e["kind"] == EffectKind.PATH)
        result["removed_environments"] = sum(e["kind"] == EffectKind.CLEANUP and e["result"]["removed"] for e in effects)
    return result


def execute_registration(plan, *, progress=None, wheel=None):
    result = _apply_registration(plan, progress=progress, wheel=wheel)
    # 적용 잠금을 놓은 뒤 현재 등록을 다시 대조한다. 정리 실패로 적용을 되풀이하지 않는다.
    removed = set()
    result["cleanup"] = cleanup_registration(Path(result["root"]), progress=progress, removed_environments=removed)
    if "removed_environments" in result and removed:
        # 사용 중이던 환경이 같은 요청의 마지막 정리에서 제거됐을 수 있다.
        retained = result["retained_environments"]
        remaining = [item for item in retained if item["environment"] not in removed]
        result["removed_environments"] += len(retained) - len(remaining)
        result["retained_environments"] = remaining
    return result


def _apply_registration(plan, *, progress=None, wheel=None):
    journal = plan.journal
    with directory_ownership(local_app_data()):
        record = journal.record()
        root = registration_root()
        if Path(record["root"]) != root:
            raise Problem("registration_location_changed", "기록의 등록 위치와 현재 사용자 프로그램 위치가 다릅니다.", 3)
        if record["detached_at"] is not None:
            return _result(journal, record, replayed=True)
        context = record["context"]
        if context["root"] != str(root) or context["python"] != str(Path(sys.executable).resolve()):
            raise Problem("registration_context_changed", "계획의 설치 위치 또는 Python이 달라졌습니다. 확인한 실행 환경에서 재개해 주세요.", 3)
        if record["completed_at"] is not None:
            # 완료 뒤에는 파일/PATH/환경 단계를 다시 실행하지 않는다. 마지막 참조 해제만 관측한다.
            directory = _effect(journal, "directory:" + str(root))
            detached = _effect(journal, "detach")
            if (directory is None or directory["result"] != {"identity": directory_identity(root)} or detached is None):
                raise Problem("registration_record_missing", "완료한 등록의 폴더 또는 참조 해제 기록을 대조하지 못했습니다.", 3)
            with private_directory(root, create=False):
                publish_file(journal, detached)
                journal.detach()
            return _result(journal, record)
        if wheel is not None and context["wheel"] is not None and Path(context["wheel"]) != wheel:
            # 재실행마다 임시 경로가 바뀐다. 승인한 내용과 같은 복사본만 이번 실행에서 사용한다.
            observed = inspect_wheel(wheel, sha256=context["wheel_observation"]["sha256"], version=context["version"])
            context = context | {"wheel": str(wheel), "wheel_observation": asdict(observed)}
        if not journal.effects():
            try:
                actual_root = directory_identity(root)
            except Problem as error:
                if error.reason != "file_not_found":
                    raise
                actual_root = None
            registered, receipt = read_registration(root)
            current = observation(root / "bin" / "oneploom.exe")
            if (actual_root != context["root_identity"] or registered != context["registration"]
                    or (asdict(receipt) if receipt else None) != context["receipt"]
                    or (asdict(current) if current else None) != context["command"]):
                raise Problem("registration_changed", "확인 뒤 기존 명령/등록이 바뀌었습니다. 원래 계획으로 덮지 않습니다.", 3)
        tasks = TaskProgress(progress)
        attempt = journal.start(plan.review)
        tasks.update("등록 위치 준비")
        # Windows가 정한 Programs의 부모는 존재해야 한다. 상위 임의 경로를 재귀 생성하지 않는다.
        _directory(journal, attempt, root.parent)
        _directory(journal, attempt, root, private=True)
        with private_directory(root, create=False):
            pending_value = dict(context["registration"] or {"current": None})
            pending_value["pending"] = journal.pending()
            receipt_before = FileObservation(**context["receipt"]) if context["receipt"] else None
            pending_receipt = _publish(journal, attempt, "pending", root / "registration.json",
                                       before=receipt_before, body=_body(pending_value))
            _directory(journal, attempt, root / "bin")
            _directory(journal, attempt, root / "envs")
            tasks.complete()
            before = FileObservation(**context["command"]) if context["command"] else None
            if record["operation"] == "remove":
                tasks.update("시작 명령 제거")
                _publish(journal, attempt, "command", root / "bin" / "oneploom.exe", before=before)
                current = None
            else:
                environment, command = _environment(journal, attempt, root, context, progress=tasks)
                tasks.update("시작 명령 배치")
                _publish(journal, attempt, "command", root / "bin" / "oneploom.exe", before=before,
                         source=environment / "Scripts" / "oneploom.exe")
                current = {"environment": environment.relative_to(root).as_posix(), "command_sha256": command.sha256,
                           "path": {"entry": str(root / "bin"), "added": context["path_added"]}}
            tasks.complete()
            tasks.update("사용자 PATH 적용")
            path_after, added = _path(journal, attempt, context)
            if current is not None:
                current["path"]["added"] = added
            tasks.complete()
            if context["cleanup"]:
                tasks.update("승인한 실행 환경 정리")
                if _cleanup(journal, attempt, root, context):
                    tasks.complete()
            tasks.update("등록 결과 확인")
            active_value = {"current": current, "pending": journal.pending()}
            active_receipt = _publish(journal, attempt, "current", root / "registration.json",
                                      before=pending_receipt, body=_body(active_value))
            verified = _effect(journal, "verification")
            if verified is None:
                verified = journal.prepare_effect(attempt, EffectKind.VERIFICATION, "verification", {"current": current})
            if verified["result"] is None:
                registered, receipt = read_registration(root)
                if registered != active_value or receipt != active_receipt or read_user_path() != path_after:
                    raise Problem("registration_verification_failed", "실제 등록과 준비한 완료 상태가 다릅니다. 같은 관리 명령으로 확인해 주세요.", 3)
                if current is not None:
                    result = subprocess.run([str(root / "bin" / "oneploom.exe"), "--version"],
                                            capture_output=True, text=True, encoding="utf-8", timeout=30)
                    if result.returncode or context["version"] not in result.stdout:
                        raise Problem("command_verification_failed", "실제 노출한 명령이 실행되지 않습니다. 같은 관리 명령으로 재개해 주세요.", 3)
                elif observation(root / "bin" / "oneploom.exe") is not None:
                    raise Problem("registration_verification_failed", "제거할 명령 경로에 파일이 남아 있습니다.", 3)
                journal.observe(verified["id"], result={"matched": True})
            detached = _effect(journal, "detach")
            if detached is None:
                detached = prepare_publication(journal, attempt, "detach", root / "registration.json", before=active_receipt,
                                               body=_body({"current": current}) if current else None, detach=True)
            journal.complete(attempt)
            publish_file(journal, detached)
            journal.detach()
            result = _result(journal, record)
    tasks.complete()
    return result
