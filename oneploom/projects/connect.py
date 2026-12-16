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
from ..platforms.windows.files import directory_identity, protected_root
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import profile_mismatch, windows_path
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from ..state.access import HandoffPhase
from ..state.handoff_execution import handoff_state
from ..state.handoff_cleanup import cleanup_handoff
from ..state.handoff_records import read_handoff_record
from ..state.setup import find_setup_records, reserve_setup_record
from .changes import apply_connection, check_planned_wiki
from .exclusion import protected_state_exclusion
from .folders import create_or_resume, require_new_copy
from .layout import LOCAL_DIRECTORY
from .loading import find_state_database, load_connection
from .planning import check_project, connection_values, prepare_connection, prepare_initial_connection
from .store import parse_connection_change, pending_connection_tasks, read_settings
from .reconnect import finish_catalog, pending_catalog


@dataclass(frozen=True)
class ConnectionPlan:
    state_path: Path
    review: PlanReview

    def reference(self):
        return {"state_root": str(self.state_path.parent), "db_id": self.review.db_id,
                "plans": [asdict(plan) for plan in self.review.plans], "sha256": self.review.sha256}

    def review_ref(self):
        """위치와 직전 결정까지 묶어 대화에서 원래 후보를 대조한다. 승인 자체를 뜻하지 않는다."""
        return hashlib.sha256(json_object(self.reference()).encode()).hexdigest()


def _check_owner(db, root):
    check_project(root)
    row = db.execute("SELECT project_id,project_root,project_identity FROM current_connection WHERE singleton=1").fetchone()
    if (row is None or not isinstance(row[0], str) or not row[0].strip() or not isinstance(row[1], str)
            or row[2] != directory_identity(root)):
        raise Problem("state_mismatch", "기록의 실제 작업 사본과 다릅니다. 원본을 보존하고 복사한 폴더라면 별도 작업 사본에서 새로 준비해 주세요.", 3)
    if Path(row[1]) != root:
        raise Problem("project_moved", "같은 작업 폴더의 위치가 달라졌습니다. 새 위치에서 oneploom projects reconnect --project . 으로 확인해 주세요.", 3)
    return row[0]


def _read_review(db, task_id):
    row = db.execute("SELECT json_extract(request_json,'$.operation') FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None or row[0] != "wiki.connect":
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
    # 원본이 정리된 뒤에도 현용 DB의 동일 인계 근거로 원래 참조를 확인할 수 있다.
    if local is not None:
        with inspect_database(local) as db:
            _check_owner(db, root)
            for (identifier,) in db.execute("SELECT attempt_id FROM handoffs"):
                record = read_handoff_record(db, identifier)
                if Path(record.source.path) == requested and record.phase is HandoffPhase.ACTIVE:
                    read_settings(db, root=root)
                    return local
    if _setup_path(root) == requested:
        return requested
    raise Problem("plan_location_mismatch", "계획의 저장 위치를 이 작업 사본의 기록과 연결하지 못했습니다. 임의 DB를 읽지 않습니다.", 3)


def _bound_review(db, root, reference):
    incoming = _parse_reference(reference)
    project_id = _check_owner(db, root)
    current = _read_review(db, incoming.task_id)
    if (current.db_id != reference["db_id"] or current.sha256 != reference["sha256"]
            or current.plans[0].plan_id != incoming.plan_id):
        raise Problem("plan_changed", "준비한 연결 계획의 내용이나 식별이 달라졌습니다.", 3)
    plan, *_ = parse_connection_change(current.scope_json)
    if plan["target"] != {"project_id": project_id, "project_root": str(root)}:
        raise Problem("project_mismatch", "계획의 작업 사본이 현재 대상과 다릅니다.", 3)
    return replace(current, plans=(incoming,))


def _pending_review(db, root):
    """완료 적용과 취소는 제외한다. 둘 이상이면 임의 계획을 선택하지 않는다."""
    _check_owner(db, root)
    pending = list(pending_connection_tasks(db))
    if len(pending) > 1:
        raise Problem("connection_plans_ambiguous", "미완료 연결 계획이 여러 개입니다. 기존 작업을 먼저 확인해 주세요.", 3)
    return _read_review(db, pending[0]) if pending else None


def _setup_path(root):
    # 다른 실행 계정의 비어 있는 보존 공간을 사용자의 새 작업 사본으로 판단하지 않는다.
    if profile_mismatch():
        raise Problem("setup_profile_mismatch", "실행 계정과 사용자 프로필이 달라 최초 연결 기록을 확인하지 못했습니다. "
                      "Codex에서 이 연결 명령만 원래 Windows 계정으로 실행하도록 승인한 뒤 다시 확인해 주세요.", 3)
    records = find_setup_records(root)
    if len(records) > 1:
        raise Problem("setup_records_ambiguous", "최초 연결 기록이 여러 개입니다. 임의로 선택하지 않습니다.", 3)
    return records[0] / "state.db" if records else None


def _check_setup(db, root, path):
    _check_owner(db, root)
    # 최초 폴더의 원래 작업을 보존한다. 취소 뒤 새 계획은 별도 작업으로 같은 DB에 쌓인다.
    row = db.execute("SELECT request_json FROM tasks WHERE id=?", (path.parent.name,)).fetchone()
    if row is None or json.loads(row[0]).get("operation") != "wiki.connect":
        raise Problem("setup_task_mismatch", "최초 폴더와 원래 연결 작업이 맞지 않습니다.", 3)


def _check_cancellation(root, review, decision):
    """승인된 계획은 그대로 재개한다. 대상이 사라지거나 교체된 미적용 계획만 취소할 수 있다."""
    if decision is None or decision[3] != PlanDecision.APPROVED:
        return
    plan, _, after, *_ = parse_connection_change(review.scope_json)
    if "wiki_parent_identity" in plan["change"]["context"]:
        # 미적용 생성 계획을 취소해도 이미 생긴 폴더나 파일은 삭제하지 않는다.
        return
    try:
        check_planned_wiki(root, after, plan["change"]["context"]["wiki_identity"])
    except Problem as error:
        if error.reason in ("connection_changed", "wiki_not_found", "invalid_wiki"):
            return
        raise
    raise Problem("connection_already_approved", "이미 승인한 연결은 취소하지 않습니다. start로 재개한 뒤 새 연결을 준비해 주세요.", 3)


def read_pending_request(root: Path):
    """미확인 계획은 대상 접근 없이 읽는다. 승인된 경우에만 재개 가능 여부를 대조한다."""
    check_project(root)
    with protected_root(root), directory_ownership(root):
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
            _check_cancellation(root, review, decision)
            return ConnectionPlan(path, review)


def _reuse_plan(db, root, path, wiki_path):
    saved = read_settings(db, root=root)
    pending = _pending_review(db, root)
    if pending is None:
        return None
    plan, before, after, revision, *_ = parse_connection_change(pending.scope_json)
    context = plan["change"]["context"]
    values, observed = connection_values(root, wiki_path, saved.values, first="wiki_parent_identity" in context)
    if after != values or saved.revision != revision or saved.values != before:
        raise Problem("connection_plan_pending", "다른 미완료 계획이 있습니다. connect --cancel로 기존 계획을 확인/취소한 뒤 새 경로를 준비해 주세요.", 3)
    if not observed.items() <= context.items():
        raise Problem("connection_changed", "준비 뒤 실제 WIKI 폴더가 달라졌습니다. connect --cancel로 기존 계획을 확인/취소하고 다시 준비해 주세요.", 3)
    return ConnectionPlan(path, pending)


def prepare_request(root: Path, wiki_path: str | None = None, *, initialize_local=False):
    """계획만 보존한다. 새 로컬 준비는 명시한 경우만 허용하고 기존 자료를 초기화하지 않는다."""
    check_project(root)
    if not isinstance(wiki_path, str) or not wiki_path.strip():
        raise Problem("wiki_path_required", "연결할 WIKI 경로가 필요합니다.", 3)
    if type(initialize_local) is not bool:
        raise Problem("invalid_connection_request", "새 작업 사본의 초기 준비 여부를 확인해 주세요.", 2)
    # 입력 오류가 이전 승인의 재개를 일으키지 않도록 위치를 먼저 확인한다.
    values, observed = connection_values(root, wiki_path, {}, first=find_state_database(root) is None)
    wiki_path = values["wiki_path"]
    create_under = observed.get("wiki_parent_identity")
    with protected_root(root), directory_ownership(root) as abandoned:
        # 승인된 중단 작업을 먼저 닫는다. 옛 WIKI 부재만으로 경로 변경을 막지는 않는다.
        _resume(root, require_connection=False)
        local = find_state_database(root)
        if local and create_under:
            if load_connection(root).wiki_root == Path(wiki_path):
                return None
            raise Problem("connection_changed", "기존 연결을 확인했습니다. 새 폴더를 만들지 않습니다. "
                          "oneploom connect에서 현재 WIKI를 확인해 주세요.", 3)
        path = local or _setup_path(root)
        if path is not None:
            exclusion = protected_state_exclusion(root) if local else nullcontext()
            with exclusion, inspect_database(path) as db:
                if not local:
                    _check_setup(db, root, path)
                pending = _reuse_plan(db, root, path, wiki_path)
                db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
            if pending:
                return pending
            exclusion = protected_state_exclusion(root) if local else nullcontext()
            with exclusion, transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
                identifiers = dict(task_id=str(uuid4()), plan_id=str(uuid4()), verification_id=str(uuid4()))
                review = prepare_connection(db, root, wiki_path, **identifiers, create_under=create_under)
            return ConnectionPlan(path, review) if review else None
        if not initialize_local:
            raise Problem("local_setup_confirmation_required", "로컬 DB가 없습니다. 새 작업 사본의 첫 준비인지, 기존 기록이 유실된 것인지 먼저 확인해 주세요.", 3)
        require_new_copy(root)
        if abandoned:
            raise Problem("state_recovery_required", "이전 실행의 비정상 종료가 관측됐습니다. 남은 기록을 확인한 뒤 새 준비를 진행해 주세요.", 3)
        with reserve_setup_record(root, str(uuid4())) as folder:
            path = folder / "state.db"
            identifiers = dict(db_id=str(uuid4()), task_id=folder.name, plan_id=str(uuid4()), verification_id=str(uuid4()))
            review = prepare_initial_connection(path, root, wiki_path, **identifiers, create_under=create_under)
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
        folder = nullcontext()
        plan, *_ = parse_connection_change(review.scope_json)
        if "wiki_parent_identity" in plan["change"]["context"] and not handoffs:
            saved = read_settings(db, root=root, project_id=plan["target"]["project_id"])
            if not saved.revision and not saved.values:
                pending = _pending_review(db, root)
                if path == local or pending is None or pending.sha256 != review.sha256:
                    raise Problem("plan_changed", "현재 작업 사본의 첫 연결 계획을 다시 확인해 주세요.", 3)
                recorded = db.execute("SELECT decision_id,wiki_identity FROM wiki_creations WHERE plan_id=?",
                                      (task.plan_id,)).fetchone()
                folder = create_or_resume(path, review, decision_id, plan, recorded)
    with protected_state_exclusion(root, prepare=path != local):
        if path == local or not handoffs:
            with folder, transaction(path, db_id=review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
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
    check_project(root)
    _parse_reference(reference)
    try:
        decision = PlanDecision(decision)
    except (TypeError, ValueError) as error:
        raise Problem("invalid_decision", "approved 또는 cancelled 확인이 필요합니다.", 2) from error
    # 같은 입력은 같은 결정 ID로 연결된다. ID 자체가 사용자 확인을 증명하지는 않는다.
    decision_id = hashlib.sha256(json_object({"plan_ref": reference, "decision": decision.value, "evidence": evidence}).encode()).hexdigest()
    with protected_root(root), directory_ownership(root):
        path = _locate(root, reference)
        with inspect_database(path) as db:
            review = _bound_review(db, root, reference)
            applied = db.execute(
                "SELECT c.after_revision, s.revision FROM attempt_connections c JOIN attempts a ON a.id=c.attempt_id "
                "JOIN current_connection s ON s.singleton=1 WHERE a.plan_id=? AND a.state='ended'",
                (review.plans[0].plan_id,),
            ).fetchone()
            if applied and applied[0] != applied[1]:
                raise Problem("connection_changed", "이 요청을 적용한 뒤 WIKI 연결이 바뀌었습니다. "
                              "현재 연결을 유지합니다. 변경하려면 oneploom connect로 다시 확인해 주세요.", 3)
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
                if current is not None and current[3] == PlanDecision.APPROVED and decision is PlanDecision.CANCELLED:
                    if _pending_review(db, root) != review:
                        raise Problem("plan_changed", "현재 미완료 계획이 아닙니다. 기존 적용 기록을 보존합니다.", 3)
                    _check_cancellation(root, review, current)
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
    check_project(root)
    with directory_ownership(root):
        return _resume(root, require_connection=True)


def cleanup_request(root: Path):
    """연결 완료/관리 재개에서 현재 작업 사본에 기록된 최초 중복 사본만 정리한다."""
    try:
        with protected_root(root), directory_ownership(root), protected_state_exclusion(root):
            target = root / LOCAL_DIRECTORY / "state/state.db"
            with inspect_database(target) as db:
                _check_owner(db, root)
                pending = pending_catalog(db, root)
            if pending:
                finish_catalog(root, target, pending)
            return cleanup_handoff(target)
    except (Problem, OSError) as error:
        reason = error.reason if isinstance(error, Problem) else "cleanup_access_failed"
        return {"status": "pending", "removed": 0, "retained": [{"reason": reason}]}
