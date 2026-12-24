"""프로젝트를 만들지 않고 사용자 명령의 현재 상태와 최초 보존 계획을 연결한다."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
import hashlib
import json
from pathlib import Path
import sys
import uuid

from ..errors import Problem
from ..plans.models import DecisionRequest, PlanDecision, PlanReference
from ..plans.review import read_review, save_review
from ..plans.store import read_current_decision
from ..plans.validation import json_object
from ..platforms.windows.environment import check_command_conflicts, read_user_path, with_command_path
from ..platforms.windows.files import directory_identity, protected_directory
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import local_app_data
from ..platforms.windows.security import private_directory
from ..releases.versions import version_key
from ..state.database import inspect_database
from ..state.initialization import initialize_database
from .environment import inspect_environment, inspect_wheel
from .files import observation
from .registration import read_registration, registration_root, verified_registration
from .store import CommandOperation, RegistrationJournal, prepare_registration, registration_task


@dataclass(frozen=True)
class RegistrationPlan:
    journal: RegistrationJournal
    review: object

    def reference(self):
        return {"state_root": str(self.journal.state_root), "db_id": self.journal.db_id,
                "plans": [asdict(plan) for plan in self.review.plans], "sha256": self.review.sha256}


def record_parent():
    return local_app_data() / "OnepLoom" / "setup" / "command"


def find_records(root):
    """외부 명령 관리 기록만 조회한다. 비어 있거나 손상된 후보도 조용히 제외하지 않는다."""
    parent = record_parent()
    try:
        parent.lstat()
    except FileNotFoundError:
        return []
    results = []
    with protected_directory(parent):
        for path in sorted(parent.iterdir()):
            with private_directory(path, create=False), inspect_database(path / "state.db") as db:
                rows = db.execute("SELECT r.task_id,r.registration_root FROM command_registrations r").fetchall()
                if len(rows) != 1:
                    raise Problem("registration_records_ambiguous", "명령 관리 기록의 대상이 불명확합니다. 기존 기록을 보존해 주세요.", 3)
                task_id, target = rows[0]
                if Path(target) != root:
                    raise Problem("registration_location_changed", "기록된 사용자 프로그램 위치가 현재 위치와 다릅니다. 이전 설치 위치를 확인해 주세요.", 3)
                db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
                results.append(RegistrationJournal(path, db_id, task_id))
    return results


def pending_plan(root):
    pending = []
    for journal in find_records(root):
        record = journal.record()
        if record["detached_at"] is not None:
            continue
        with journal.transaction() as db:
            decision = read_current_decision(db, record["plan_id"])
            review = read_review(db, [journal.task_id], operation=f"command.{record['operation']}")
        if decision is not None and decision[3] == PlanDecision.CANCELLED and not journal.effects():
            continue
        pending.append(RegistrationPlan(journal, review))
    if len(pending) > 1:
        raise Problem("registration_records_ambiguous", "동시에 남은 명령 관리 작업이 둘 이상입니다. 임의 작업을 선택하지 않습니다.", 3)
    return pending[0] if pending else None


def cleanup_targets(root):
    """실제로 생성한 환경의 고정 목록을 참조한다. 현재 폴더 전체를 새 소유 목록으로 삼지 않는다."""
    targets = []
    for journal in find_records(root):
        for effect in journal.effects():
            if effect["kind"] != "environment" or effect["result"] is None:
                continue
            relative = effect["intent"]["relative"]
            try:
                (root / relative).lstat()
            except FileNotFoundError:
                continue
            inventory = effect["result"].get("inventory")
            targets.append({**journal.pending(), "effect_id": effect["id"], "relative": relative,
                            "inventory_sha256": hashlib.sha256(json_object(inventory).encode()).hexdigest() if inventory else None})
    return targets


def removed_root(root, identity):
    """등록 파일 제거가 끝난 동일한 폴더인지 기존 완료 기록으로 확인한다."""
    for journal in find_records(root):
        record = journal.record()
        if record["operation"] == "remove" and record["detached_at"] is not None:
            if any(e["kind"] == "directory" and e["intent"]["path"] == str(root)
                   and e["result"] == {"identity": identity} for e in journal.effects()):
                return True
    return False


def _check_version(operation, installed, selected):
    if installed == selected:
        return
    if operation != CommandOperation.UPDATE:
        raise Problem("environment_version_changed", f"설치된 버전은 {installed}입니다. 갱신은 새 공식 ZIP의 command update로, "
                      "복구는 설치된 버전의 공식 ZIP에서 command repair로 진행하세요.", 3)
    current, target = version_key(installed), version_key(selected)
    if target <= current or target[0] != current[0]:
        raise Problem("update_version", "같은 주 버전의 더 높은 버전을 선택하세요. 현재 등록은 유지했습니다.", 3)


def _resolve_request(operation, wheel, *, wheel_sha256, version):
    """미리보기와 실제 준비 모두 등록 파일이 생기기 전의 보류 계획부터 확인한다."""
    operation = CommandOperation(operation)
    root = registration_root()
    pending = pending_plan(root)
    if pending is not None:
        record = pending.journal.record()
        if record["operation"] != operation:
            raise Problem("registration_pending", f"이전 작업이 남아 있습니다. 먼저 command {record['operation']} 명령으로 재개해 주세요.", 3)
        _check_package(record, version, wheel_sha256)
        return pending
    try:
        with protected_directory(root):
            root_identity = directory_identity(root)
    except Problem as error:
        if error.reason != "file_not_found":
            raise
        root_identity = None
    registered, receipt = read_registration(root)
    command = observation(root / "bin" / "oneploom.exe")
    path_before = read_user_path()
    old = registered["current"] if registered else None
    if registered and "pending" in registered:
        raise Problem("registration_pending", "이전 명령 관리 작업이 남아 있습니다. 같은 관리 명령으로 재개해 주세요.", 3)
    previously_removed = registered is None and root_identity is not None and removed_root(root, root_identity)
    if (registered is None and root_identity is not None and not previously_removed) or (registered is not None and old is None):
        raise Problem("registration_owner_unknown", "등록 정보 없는 기존 프로그램 폴더가 있습니다. 신규 설치로 덮지 않고 남은 작업 기록을 확인해야 합니다.", 3)
    cleanup = cleanup_targets(root) if operation == CommandOperation.REMOVE and (old is not None or previously_removed) else []
    if operation != CommandOperation.INSTALL and old is None and not (operation == CommandOperation.REMOVE and previously_removed and cleanup):
        if operation == CommandOperation.REMOVE and registered is None and (root_identity is None or previously_removed):
            return {"status": "unchanged", "reason": "command_not_installed", "root": str(root)}
        raise Problem("command_not_installed", "관리할 명령 등록이 없습니다. 최초 준비는 command install을 사용해 주세요.", 3)
    if old is None and command is not None:
        raise Problem("registration_owner_unknown", "기존 명령 파일의 소유를 확인하지 못했습니다. 자동으로 교체하지 않습니다.", 3)
    path_after, added = with_command_path(path_before, str(root / "bin"), remove=operation == CommandOperation.REMOVE,
                                          added=old["path"]["added"] if old else False)
    previous_version = None
    if operation != CommandOperation.REMOVE:
        check_command_conflicts(root / "bin" / "oneploom.exe", path_after)
        wheel_observed = inspect_wheel(wheel, sha256=wheel_sha256, version=version)
        if old is not None:
            records = [(journal, journal.record(), journal.effects()) for journal in find_records(root)]
            _, _, previous_version = verified_registration(root, registered, receipt, records)
            _check_version(operation, previous_version, version)
            try:
                installed = inspect_environment(root / old["environment"], version=previous_version)
                healthy = command is not None and command.sha256 == old["command_sha256"] == installed.sha256
            except Problem as error:
                if error.reason == "environment_version_changed":
                    raise  # 복구 요청을 버전 변경 허가로 바꾸지 않는다.
                healthy = False
            if healthy and path_before == path_after and version == previous_version:
                return {"status": "unchanged", "reason": "command_ready", "root": str(root)}
            if (operation == CommandOperation.INSTALL or operation == CommandOperation.UPDATE
                    and (not healthy or version == previous_version)):
                raise Problem("command_repair_required", "기존 명령에 복구가 필요합니다. 같은 배포본의 command repair를 실행해 주세요.", 3)
    else:
        wheel_observed = None
    return {"status": "plan", "operation": operation.value, "root": str(root),
            "root_identity": root_identity, "registration": registered,
            "receipt": asdict(receipt) if receipt else None, "command": asdict(command) if command else None,
            "path_before": asdict(path_before), "path_after": asdict(path_after), "path_added": added,
            "wheel": str(wheel) if wheel_observed else None,
            "wheel_observation": asdict(wheel_observed) if wheel_observed else None,
            "version": version, "previous_version": previous_version,
            "python": str(Path(sys.executable).resolve()), "cleanup": cleanup}


def _check_package(record, version, wheel_sha256):
    context = record["context"]
    if record["operation"] != CommandOperation.REMOVE and (
            version != context["version"] or wheel_sha256 != context["wheel_observation"]["sha256"]):
        raise Problem("registration_release_changed",
                      f"이전 작업과 배포 자료가 다릅니다. {context['version']} 버전의 같은 공식 ZIP에서 "
                      f"command {record['operation']} 명령을 다시 실행하세요.", 3)


def inspect_request(operation, wheel, *, wheel_sha256, version):
    """계획을 저장하거나 실행하지 않는다. 이미 일부 반영한 계획은 새 변경으로 표시하지 않는다."""
    request = _resolve_request(operation, wheel, wheel_sha256=wheel_sha256, version=version)
    if not isinstance(request, RegistrationPlan):
        return request
    if request.journal.effects():
        raise Problem("registration_pending", f"이미 변경을 시작한 작업입니다. command {operation} 명령으로 재개해 주세요.", 3)
    return request.journal.record()["context"] | {"status": "prepared"}


def prepare_request(operation, wheel, *, wheel_sha256, version):
    """같은 사용자 관리 작업의 계획을 준비/재사용하며 사용자 응답 대기 중에는 잠그지 않는다."""
    with directory_ownership(local_app_data()):
        context = _resolve_request(operation, wheel, wheel_sha256=wheel_sha256, version=version)
        if isinstance(context, RegistrationPlan) or context["status"] == "unchanged":
            return context
        root = Path(context["root"])
        task = registration_task(root, operation, context)
        db_id = uuid.uuid4().hex
        parent = record_parent()
        with ExitStack() as protection:
            for directory in (parent.parent.parent, parent.parent, parent):
                protection.enter_context(protected_directory(directory, create=True))
            path = parent / task.task_id
            protection.enter_context(private_directory(path))
            review = initialize_database(path / "state.db", db_id=db_id, task=task,
                                         prepare=lambda db: prepare_registration(db, task))
        return RegistrationPlan(RegistrationJournal(path, db_id, task.task_id), review)


def confirm_request(reference, *, operation, decision, evidence, release=None):
    """허용된 외부 기록에서 기존 계획/승인을 확인한다. 반환 뒤 실제 실행을 조합한다."""
    try:
        if set(reference) != {"state_root", "db_id", "plans", "sha256"} or len(reference["plans"]) != 1:
            raise ValueError("reference fields")
        incoming = PlanReference(**reference["plans"][0])
        journals = [r for r in find_records(registration_root())
                    if str(r.state_root) == reference["state_root"] and r.db_id == reference["db_id"] and r.task_id == incoming.task_id]
        if len(journals) != 1:
            raise ValueError("unknown record")
        journal, = journals
        record = journal.record()
        if record["operation"] != operation:
            raise ValueError("operation mismatch")
        decision = PlanDecision(decision)
        if release is not None and decision == PlanDecision.APPROVED and record["detached_at"] is None:
            _check_package(record, release.version, release.wheel_sha256)
    except (TypeError, ValueError, KeyError) as error:
        raise Problem("invalid_plan_reference", "준비 결과의 plan_ref와 동일한 관리 명령을 사용해 주세요.", 2) from error
    with directory_ownership(local_app_data()), journal.transaction(write=True) as db:
        review = read_review(db, [journal.task_id], operation=f"command.{operation}")
        if review.sha256 != reference["sha256"] or review.plans[0].plan_id != incoming.plan_id:
            raise Problem("plan_changed", "준비한 명령 관리 계획이 달라졌습니다. 현재 계획을 다시 확인해 주세요.", 3)
        identifier = hashlib.sha256(json_object({"plan_ref": reference, "decision": decision.value, "evidence": evidence}).encode()).hexdigest()
        previous = read_current_decision(db, review.plans[0].plan_id)
        if db.execute("SELECT 1 FROM command_effects WHERE task_id=? LIMIT 1", (journal.task_id,)).fetchone():
            if previous is None or previous[0] != identifier:
                raise Problem("registration_started", "이미 반영을 시작한 관리 작업입니다. 같은 관리 명령으로 재개하며 새로운 선택으로 덮지 않습니다.", 3)
        save_review(db, replace(review, plans=(incoming,)),
                    [DecisionRequest(identifier, incoming.task_id, incoming.plan_id, incoming.decision_id)],
                    decision=decision, evidence=evidence)
    return RegistrationPlan(journal, review), decision
