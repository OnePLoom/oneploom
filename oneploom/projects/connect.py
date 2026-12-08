"""연결 계획의 준비, 사용자 확인, 저장과 최초 상태 인계를 조합한다."""

from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from ..errors import Problem
from ..plans.models import DecisionRequest, PlanDecision, PlanReference, PlanReview
from ..plans.review import read_review, save_review
from ..plans.store import read_current_decision
from ..plans.validation import is_identifier, json_object
from ..platforms.windows.files import directory_identity
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import windows_path
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from ..state.access import HandoffPhase
from ..state.handoff_execution import handoff_state
from ..state.handoff_records import read_handoff_record
from ..state.setup import find_setup_records, reserve_setup_record
from .changes import apply_connection
from .discovery import find_module, resolve_project
from .exclusion import protected_state_exclusion
from .layout import LOCAL_DIRECTORY
from .loading import find_state_database, load_connection
from . import local_setup
from .planning import connection_module, connection_values, prepare_connection, prepare_initial_connection
from .store import parse_connection_change, read_settings


@dataclass(frozen=True)
class ConnectionPlan:
    state_path: Path
    review: PlanReview

    def reference(self):
        return {"state_root": str(self.state_path.parent), "db_id": self.review.db_id,
                "plans": [asdict(plan) for plan in self.review.plans], "sha256": self.review.sha256}


def _project(root):
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "확인한 프로젝트 루트에서 연결을 진행해 주세요.", 3)
    return find_module(root)


def _check_owner(db, root):
    module = _project(root)
    row = db.execute("SELECT project_id,project_root,project_identity FROM current_connection WHERE singleton=1").fetchone()
    if (row is None or row[0] != module.project_id or not isinstance(row[1], str) or Path(row[1]) != root
            or row[2] != directory_identity(root)):
        raise Problem("state_mismatch", "계획의 실제 작업 사본과 현재 프로젝트가 다릅니다.", 3)


def _read_review(db, task_id):
    row = db.execute("SELECT json_extract(request_json,'$.operation') FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None or row[0] not in ("wiki.connect", local_setup.OPERATION):
        raise Problem("connection_plan_mismatch", "이 작업은 연결 변경이나 첫 로컬 준비가 아닙니다.", 3)
    return read_review(db, [task_id], operation=row[0])


def _parse_reference(value):
    try:
        if not isinstance(value, dict) or set(value) != {"state_root", "db_id", "plans", "sha256"}:
            raise ValueError("reference fields")
        windows_path(value["state_root"], absolute=True)
        if (not is_identifier(value["db_id"]) or not isinstance(value["sha256"], str)
                or len(value["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in value["sha256"])
                or not isinstance(value["plans"], list) or len(value["plans"]) != 1):
            raise ValueError("single connection plan")
        item, = value["plans"]
        if (not isinstance(item, dict) or set(item) != {"task_id", "plan_id", "decision_id"}
                or not all(is_identifier(item[k]) for k in ("task_id", "plan_id"))
                or item["decision_id"] is not None and not is_identifier(item["decision_id"])):
            raise ValueError("plan fields")
        json_object(value)
        return PlanReference(**item)
    except (ValueError, TypeError, Problem) as error:
        raise Problem("invalid_plan_reference", "준비 결과의 plan_ref를 변경하지 않고 전달해 주세요.", 2) from error


def _locate(root, reference):
    """허용된 현용/최초 위치만 연다. 입력 경로가 있다는 이유로 임의 DB를 열지 않는다."""
    requested = Path(reference["state_root"]) / "state.db"
    local = find_state_database(root)
    if local == requested:
        return local
    records = find_setup_records(root)
    if len(records) == 1 and records[0] / "state.db" == requested:
        return requested
    # 원본이 정리된 뒤에도 현용 DB의 동일 인계 근거로 원래 참조를 확인할 수 있다.
    if local is not None:
        with inspect_database(local) as db:
            _check_owner(db, root)
            for (identifier,) in db.execute("SELECT attempt_id FROM handoffs"):
                record = read_handoff_record(db, identifier)
                if Path(record.source.path) == requested and record.phase is HandoffPhase.ACTIVE:
                    read_settings(db, project_id=find_module(root).project_id, root=root)
                    return local
    raise Problem("plan_location_mismatch", "계획의 저장 위치를 이 작업 사본의 기록과 연결하지 못했습니다. 임의 DB를 읽지 않습니다.", 3)


def _bound_review(db, root, reference):
    incoming = _parse_reference(reference)
    _check_owner(db, root)
    current = _read_review(db, incoming.task_id)
    if (current.db_id != reference["db_id"] or current.sha256 != reference["sha256"]
            or current.plans[0].plan_id != incoming.plan_id):
        raise Problem("plan_changed", "준비한 연결 계획의 내용이나 식별이 달라졌습니다.", 3)
    if current.operation == local_setup.OPERATION:
        plan, = json.loads(current.scope_json)["plans"]
    else:
        plan, *_ = parse_connection_change(current.scope_json)
    module = find_module(root)
    if plan["target"] != {"project_id": module.project_id, "project_root": str(root),
                          "module_path": module.path.relative_to(root).as_posix()}:
        raise Problem("project_mismatch", "계획의 설치 위치가 현재 대상과 다릅니다.", 3)
    return replace(current, plans=(incoming,))


def _pending_review(db, root):
    """완료 적용과 취소는 제외한다. 둘 이상이면 임의 계획을 선택하지 않는다."""
    _check_owner(db, root)
    pending = []
    for task_id, plan_id in db.execute(
            "SELECT t.id,t.current_change_plan_id FROM tasks t WHERE "
            "json_extract(t.request_json,'$.operation') IN ('wiki.connect','local.prepare') AND NOT EXISTS "
            "(SELECT 1 FROM attempts a JOIN attempt_connections c ON c.attempt_id=a.id "
            "WHERE a.plan_id=t.current_change_plan_id AND a.state='ended') AND NOT EXISTS "
            "(SELECT 1 FROM attempts a JOIN handoffs h ON h.attempt_id=a.id "
            "WHERE a.plan_id=t.current_change_plan_id AND h.state='active')"):
        decision = read_current_decision(db, plan_id)
        if decision is None or decision[3] != PlanDecision.CANCELLED:
            pending.append(_read_review(db, task_id))
            if len(pending) > 1:
                raise Problem("connection_plans_ambiguous", "미완료 연결 계획이 여러 개입니다. 기존 작업을 먼저 확인해 주세요.", 3)
    return pending[0] if pending else None


def _setup_path(root):
    records = find_setup_records(root)
    if len(records) > 1:
        raise Problem("setup_records_ambiguous", "최초 연결 기록이 여러 개입니다. 임의로 선택하지 않습니다.", 3)
    return records[0] / "state.db" if records else None


def _check_setup(db, root, path):
    _check_owner(db, root)
    # 최초 폴더의 원래 작업을 보존한다. 취소 뒤 새 계획은 별도 작업으로 같은 DB에 쌓인다.
    row = db.execute("SELECT request_json FROM tasks WHERE id=?", (path.parent.name,)).fetchone()
    if row is None or json.loads(row[0]).get("operation") not in ("wiki.connect", local_setup.OPERATION):
        raise Problem("setup_task_mismatch", "최초 폴더와 원래 연결 작업이 맞지 않습니다.", 3)


def read_pending_request(root: Path):
    """미확인 계획을 다시 읽는다. WIKI 접근, 생성, 승인이나 중단 재개는 하지 않는다."""
    _project(root)
    with directory_ownership(root):
        local = find_state_database(root)
        path = local or _setup_path(root)
        if path is None:
            return None
        with inspect_database(path) as db:
            if not local:
                _check_setup(db, root, path)
            _check_owner(db, root)
            handoffs = db.execute("SELECT attempt_id FROM handoffs").fetchall()
            if len(handoffs) > 1:
                raise Problem("handoff_record_conflict", "최초 인계가 여러 개입니다. 원본을 보존하고 확인해 주세요.", 3)
            if any(read_handoff_record(db, identifier).phase is not HandoffPhase.ACTIVE
                   for (identifier,) in handoffs):
                raise Problem("handoff_pending", "이미 인계 중인 연결은 취소하지 않습니다. start로 승인된 작업을 재개해 주세요.", 3)
            review = _pending_review(db, root)
            if review is None:
                return None
            decision = read_current_decision(db, review.plans[0].plan_id)
            if decision is not None and decision[3] == PlanDecision.APPROVED:
                raise Problem("connection_already_approved", "이미 승인한 연결은 취소하지 않습니다. start로 재개한 뒤 새 연결을 준비해 주세요.", 3)
            return ConnectionPlan(path, review)


def _reuse_plan(db, root, path, module, wiki_path):
    saved = read_settings(db, project_id=module.project_id, root=root)
    pending = _pending_review(db, root)
    if pending is None:
        return None
    if pending.operation == local_setup.OPERATION:
        local_setup.local_target(root, module, wiki_path)
        local_setup.check_local_review(db, root, pending)
        return ConnectionPlan(path, pending)
    plan, before, after, revision, *_ = parse_connection_change(pending.scope_json)
    values, mapping = connection_values(root, module, wiki_path, saved.values)
    if after != values or saved.revision != revision or saved.values != before:
        raise Problem("connection_plan_pending", "다른 미완료 계획이 있습니다. connect --cancel로 기존 계획을 확인/취소한 뒤 새 경로를 준비해 주세요.", 3)
    context = plan["change"]["context"]
    if context["wiki"] != module.wiki or context["map"] != mapping:
        raise Problem("connection_changed", "준비 뒤 WIKI 설정 또는 위치표가 달라졌습니다. connect --cancel로 기존 계획을 확인/취소하고 다시 준비해 주세요.", 3)
    return ConnectionPlan(path, pending)


def prepare_request(root: Path, wiki_path: str | None = None, *, initialize_local=False):
    """계획만 보존한다. 새 로컬 준비는 명시한 경우만 허용하고 기존 자료를 초기화하지 않는다."""
    module = _project(root)
    internal = module.wiki["path"] is not None
    if internal:
        local_setup.local_target(root, module, wiki_path)
    else:
        if not isinstance(wiki_path, str) or not wiki_path.strip():
            raise Problem("wiki_path_required", "외부 WIKI에는 연결할 경로가 필요합니다.", 3)
        module = connection_module(root)
        values, _ = connection_values(root, module, wiki_path, {})
        wiki_path = values["wiki_path"]
    if type(initialize_local) is not bool:
        raise Problem("invalid_connection_request", "새 작업 사본의 초기 준비 여부를 확인해 주세요.", 2)
    with directory_ownership(root) as abandoned:
        # 승인된 중단 작업을 먼저 닫는다. 옛 WIKI 부재만으로 경로 변경을 막지는 않는다.
        _resume(root, require_connection=False)
        local = find_state_database(root)
        path = local or _setup_path(root)
        if path is not None:
            exclusion = protected_state_exclusion(root) if local else nullcontext()
            with exclusion, inspect_database(path) as db:
                if not local:
                    _check_setup(db, root, path)
                pending = _reuse_plan(db, root, path, module, wiki_path)
                db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
            if pending:
                return pending
            if internal and local:
                load_connection(root)
                return None
            exclusion = protected_state_exclusion(root) if local else nullcontext()
            with exclusion, transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                identifiers = dict(task_id=str(uuid4()), plan_id=str(uuid4()), verification_id=str(uuid4()))
                review = (local_setup.prepare_local(db, root, **identifiers) if internal else
                          prepare_connection(db, root, wiki_path, **identifiers))
            return ConnectionPlan(path, review) if review else None
        if not initialize_local:
            raise Problem("local_setup_confirmation_required", "로컬 DB가 없습니다. 새 작업 사본의 첫 준비인지, 기존 기록이 유실된 것인지 먼저 확인해 주세요.", 3)
        if abandoned:
            raise Problem("state_recovery_required", "이전 실행의 비정상 종료가 관측됐습니다. 남은 기록을 확인한 뒤 새 준비를 진행해 주세요.", 3)
        with reserve_setup_record(root, str(uuid4())) as folder:
            path = folder / "state.db"
            identifiers = dict(db_id=str(uuid4()), task_id=folder.name, plan_id=str(uuid4()), verification_id=str(uuid4()))
            review = (local_setup.prepare_initial_local(path, root, **identifiers) if internal else
                      prepare_initial_connection(path, root, wiki_path, **identifiers))
        return ConnectionPlan(path, review)


def _apply_saved(root, path, review, decision_id):
    task = review.plans[0]
    identifier = hashlib.sha256((review.db_id + ":" + task.plan_id + ":" + decision_id).encode()).hexdigest()
    local = root / LOCAL_DIRECTORY / "state/state.db"
    with inspect_database(path) as db:
        _check_owner(db, root)
        decision = read_current_decision(db, task.plan_id)
        if decision is None or (decision[0], decision[3], decision[4]) != (decision_id, PlanDecision.APPROVED, review.sha256):
            raise Problem("connection_not_approved", "같은 범위의 최신 승인이 아닙니다. 기존 결정을 되살리지 않습니다.", 3)
        handoffs = db.execute("SELECT attempt_id FROM handoffs").fetchall()
        internal = review.operation == local_setup.OPERATION
        if internal and path != local:
            local_setup.check_local_review(db, root, review)
        if internal and path == local:
            if handoffs != [("handoff-" + identifier,)] or read_handoff_record(db, handoffs[0][0]).phase is not HandoffPhase.ACTIVE:
                raise Problem("local_setup_incomplete", "첫 로컬 준비의 인계가 완료되지 않았습니다. 원래 기록으로 재개해 주세요.", 3)
    with protected_state_exclusion(root, prepare=path != local):
        if not internal and (path == local or not handoffs):
            with transaction(path, db_id=review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                apply_connection(db, root, review, decision_id=decision_id, attempt_id=identifier)
        if path != local:
            handoff_id = "handoff-" + identifier
            if not handoffs:
                with transaction(path, db_id=review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                    if db.execute("SELECT 1 FROM attempts WHERE id=?", (handoff_id,)).fetchone() is None:
                        now = datetime.now(timezone.utc).isoformat()
                        sequence = db.execute("SELECT coalesce(max(sequence),0)+1 FROM attempts WHERE task_id=?", (task.task_id,)).fetchone()[0]
                        db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,state,reason,created_at) "
                                   "VALUES(?,?,?,'handoff',?,?,'prepared','최초 연결 기록 인계',?)",
                                   (handoff_id, task.task_id, task.plan_id, sequence,
                                    json_object({"decision_id": decision_id, "scope_hash": review.sha256}), now))
            elif handoffs != [(handoff_id,)]:
                raise Problem("handoff_record_conflict", "연결 확인과 같은 최초 인계가 아닙니다.", 3)
            handoff_state(path, local, db_id=review.db_id, handoff_id=handoff_id)
    return load_connection(root)


def apply_request(root: Path, reference: dict, *, decision, evidence):
    """전달한 범위의 결정 저장/취소와 실제 연결 저장을 수행한다. 입력 대기는 하지 않는다."""
    _project(root)
    _parse_reference(reference)
    try:
        decision = PlanDecision(decision)
    except (TypeError, ValueError) as error:
        raise Problem("invalid_decision", "approved 또는 cancelled 확인이 필요합니다.", 2) from error
    # 같은 입력은 같은 결정 ID로 연결된다. ID 자체가 사용자 확인을 증명하지는 않는다.
    decision_id = hashlib.sha256(json_object({"plan_ref": reference, "decision": decision.value, "evidence": evidence}).encode()).hexdigest()
    with directory_ownership(root):
        path = _locate(root, reference)
        with inspect_database(path) as db:
            review = _bound_review(db, root, reference)
            handoffs = db.execute("SELECT attempt_id FROM handoffs").fetchall()
            frozen = bool(handoffs) and read_handoff_record(db, handoffs[0][0]).phase is not HandoffPhase.ACTIVE
            current = read_current_decision(db, review.plans[0].plan_id)
        if frozen:
            # 준비된 인계의 DB 내용은 동결돼 있다. 이미 저장한 같은 승인만 소비한다.
            if decision is not PlanDecision.APPROVED or current is None or current[0] != decision_id:
                raise Problem("handoff_pending", "인계를 시작한 기록은 기존 확인을 바꾸지 않고 재개해야 합니다.", 3)
        else:
            plan, = review.plans
            exclusion = protected_state_exclusion(root) if path == root / LOCAL_DIRECTORY / "state/state.db" else nullcontext()
            with exclusion, transaction(path, db_id=review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                save_review(db, review, [DecisionRequest(decision_id, plan.task_id, plan.plan_id, plan.decision_id)],
                            decision=decision, evidence=evidence)
        if decision is PlanDecision.CANCELLED:
            return None
        return _apply_saved(root, path, review, decision_id)


def _resume_setup(root, path, *, require_connection, interrupted_target=None):
    with inspect_database(path) as db:
        _check_setup(db, root, path)
        handoffs = db.execute("SELECT attempt_id FROM handoffs").fetchall()
        if len(handoffs) > 1:
            raise Problem("handoff_record_conflict", "최초 인계가 여러 개입니다. 원본을 보존하고 확인해 주세요.", 3)
        if interrupted_target is not None:
            if not handoffs or Path(read_handoff_record(db, handoffs[0][0]).target.path) != interrupted_target:
                raise Problem("setup_recovery_required", "불완전한 DB를 기록된 인계 대상과 연결하지 못했습니다. 자동 덮어쓰지 않습니다.", 3)
        pending = _pending_review(db, root)
        if pending is None:
            # 적용 뒤 인계 전 중단도 같은 적용 기록을 사용한다. 최근 시각으로 고르지 않는다.
            applied = db.execute("SELECT DISTINCT a.task_id FROM attempts a JOIN attempt_connections c ON c.attempt_id=a.id "
                                 "JOIN current_connection s ON s.revision=c.after_revision WHERE a.state='ended'").fetchall()
            if len(applied) != 1:
                if require_connection:
                    raise Problem("connection_not_approved", "최초 연결 계획을 확인해야 합니다. connect를 다시 실행해 같은 경로의 계획을 확인해 주세요. 자동 승인하지 않습니다.", 3)
                return None
            pending = _read_review(db, applied[0][0])
        current = read_current_decision(db, pending.plans[0].plan_id)
    if current is None or current[3] != PlanDecision.APPROVED:
        if require_connection:
            raise Problem("connection_not_approved", "최초 연결 계획의 확인이 필요합니다. connect를 다시 실행해 같은 경로의 계획을 확인해 주세요. 자동 승인하지 않습니다.", 3)
        return None
    return _apply_saved(root, path, pending, current[0])


def _resume(root, *, require_connection):
    path = find_state_database(root)
    if path is not None:
        try:
            with inspect_database(path) as db:
                _check_owner(db, root)
                rows = db.execute("SELECT attempt_id FROM handoffs").fetchall()
                record = read_handoff_record(db, rows[0][0]) if len(rows) == 1 else None
                ordinary = not rows or record is not None and record.phase is HandoffPhase.ACTIVE
                pending = _pending_review(db, root) if ordinary else None
                current = read_current_decision(db, pending.plans[0].plan_id) if pending else None
        except Problem as error:
            if error.reason != "state_database_failed":
                raise
            source = _setup_path(root)
            if source is None:
                raise
            # 불완전 DB는 원본에 기록한 대상 식별을 handoff_state가 증명할 때만 재개한다.
            return _resume_setup(root, source, require_connection=require_connection, interrupted_target=path)
        if ordinary:
            if current is not None and current[3] == PlanDecision.APPROVED:
                return _apply_saved(root, path, pending, current[0])
            return load_connection(root) if require_connection else None
        source = _setup_path(root)
        if record is None or source != Path(record.source.path):
            raise Problem("setup_recovery_required", "미완료 인계와 원본의 관계를 확인하지 못했습니다.", 3)
        return _resume_setup(root, source, require_connection=require_connection, interrupted_target=path)
    source = _setup_path(root)
    if source is not None:
        return _resume_setup(root, source, require_connection=require_connection)
    return load_connection(root) if require_connection else None


def resume_connection(root: Path):
    """승인된 미완료 연결만 마무리한다. 정상 운영은 외부 최초 기록을 찾지 않는다."""
    _project(root)
    with directory_ownership(root):
        return _resume(root, require_connection=True)
