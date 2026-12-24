"""하네스 한 벌의 준비, 확인, 파일 적용과 재사용. 일상 실행에서는 사용자 편집을 갱신하지 않는다."""

import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4
import warnings

from .._version import __version__
from ..errors import Problem
from ..installation.edit_records import FileEditJournal, observation, pending_copies
from ..installation.editing import apply_file_edit, retry_copies
from ..plans.models import DecisionRequest, PlanChange, PlanDecision, PlanReview, PlanUnit, TaskPlan, VerificationPlan
from ..plans.review import read_review, save_review
from ..plans.store import prepare_plan, read_current_decision
from ..plans.validation import validate_decisions
from ..platforms.windows.files import observe_stream, protected_directory, protected_file, read_observed_file
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import catalog_path
from ..platforms.windows.security import private_directory
from ..projects import catalog
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import find_state_database, load_connection
from ..projects.store import read_settings
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from . import bundle
from .integration import INSTRUCTION_FILES, Integration


@dataclass(frozen=True)
class Installation:
    state_path: Path
    review: PlanReview
    completed: bool
    pending: tuple = ()
    started: bool = False

    def reference(self):
        return {"task_id": self.review.plans[0].task_id, "db_id": self.review.db_id, "sha256": self.review.sha256}

    def scope(self):
        return json.loads(self.review.scope_json)["plans"][0]


def _read(path, *, reference=False):
    try:
        if reference:
            # 제외 규칙처럼 설치가 이미 읽기 보호 중인 근거도 있다.
            # 비교에는 관측값만 필요하다. 다른 읽기만 허용하고 쓰기와 삭제는 계속 막는다.
            with protected_file(path, read_shared=True) as stream:
                return observe_stream(stream, path)
        return read_observed_file(path)
    except Problem as error:
        if error.reason == "file_not_found":
            return None, None
        raise


def _check_asset(name, body):
    if not body.removeprefix(b"\xef\xbb\xbf").strip():
        raise Problem("harness_assets_conflict", f"{name} 파일이 비어 있습니다. 팀이 공유한 원본을 확인해 주세요.", 3)
    if name == bundle.FOLLOWUP_HANDLER:
        # 등록하기 전에는 문법만 확인한다. 사용자 처리기를 실행하거나 신뢰하지 않는다.
        try:
            with warnings.catch_warnings(action="ignore", category=SyntaxWarning):
                compile(body, name, "exec")
        except (SyntaxError, ValueError, RecursionError) as error:
            raise Problem("harness_assets_conflict", "프로젝트 복구 처리기의 문법을 확인해 주세요. "
                          "기존 파일을 변경하지 않았습니다.", 3) from error


def inspect_assets(root, *, explainers=False, extension=False, git=False, editing=False):
    """신규 배포 자산과 기존 파일을 분리한다. 폴더 이름/본문 일치로 소유를 얻지 않는다."""
    templates = {} if extension else bundle.assets()
    before = {name: _read(root / name) for name in templates}
    present = [name for name, (observed, _) in before.items() if observed is not None]
    if present and len(present) != len(templates):
        raise Problem("harness_assets_conflict", "하네스 파일의 일부 이름이 이미 사용 중입니다. 기존 파일을 보존하고 "
                      "배치된 자산의 출처/누락을 확인해 주세요. 다른 파일을 덮거나 자동 삭제하지 않습니다.", 3)
    for name in present:
        _check_asset(name, before[name][1])
    # 완전한 기존 적용본은 사용 후보로만 재사용한다. 공식 과거 원본/소유로 편입하지 않는다.
    candidates = {} if present else templates.copy()
    preserved = {name: asdict(observed) for name, (observed, _) in before.items() if observed}
    if explainers:
        name = bundle.EXPLAINER
        before[name] = _read(root / name)
        observed, body = before[name]
        desired = bundle.assets(explainers=True)[name]
        if observed is None:
            candidates[name] = desired
        elif body == desired:
            preserved[name] = asdict(observed)
        else:
            raise Problem("explainer_conflict", "설명 스킬 경로에 기존 파일이 있습니다. 원본을 보존했습니다. "
                          "기존 스킬을 확인하거나 --explainers 없이 기본 설치를 진행하세요.", 3)
    if git:
        for name, desired in bundle.git_assets().items():
            before[name] = _read(root / name)
            observed, _ = before[name]
            if observed is None:
                candidates[name] = desired
            else:
                # 사용자 스킬의 존재와 이 기능을 실행할 수 있는지는 별개다.
                preserved[name] = asdict(observed)
    if extension:
        docs = ".agents/skills/oneploom-docs/SKILL.md"
        existing, _ = _read(root / docs)
        if existing is None:
            raise Problem("docs_skill_missing", "기본 문서 스킬을 확인할 수 없습니다. 기존 하네스 연결을 먼저 확인하세요.", 3)
        preserved[docs] = asdict(existing)
    else:
        before[".codex/config.toml"] = _read(root / ".codex/config.toml")
        config, config_body = before[".codex/config.toml"]
        preserved[".codex/config.toml"] = asdict(config) if config else None
        before[".codex/hooks.json"] = _read(root / ".codex/hooks.json")
        existing, body = before[".codex/hooks.json"]
        generated = bundle.hooks(body, config_body)
        if generated != body:
            candidates[".codex/hooks.json"] = generated
        else:
            preserved[".codex/hooks.json"] = asdict(existing) if existing else None
    if candidates or editing:
        # 팀 구성을 등록만 할 때는 파일을 추가하지 않는다. 첫 복사 때 고지를 먼저 둔다.
        before[bundle.NOTICE] = _read(root / bundle.NOTICE)
        observed, body = before[bundle.NOTICE]
        original = bundle.notice(body)
        if observed is None:
            candidates = {bundle.NOTICE: original, **candidates}
        else:
            preserved[bundle.NOTICE] = asdict(observed)
    for source in candidates:
        preserved.pop(source, None)
    return before, candidates, preserved


def read_installation(root, *, explainers=False, git=False, check_files=True, starting=False):
    """기본 설치와 각 선택 기능의 추가 계획을 구별한다."""
    path = find_state_database(root)
    if path is None:
        raise Problem("connection_setup_required", "먼저 connect로 이 작업 사본의 WIKI 연결을 준비해 주세요.", 3)
    with inspect_database(path) as db:
        read_settings(db, root=root)
        rows = db.execute("SELECT h.task_id,h.completed_at,json_extract(t.request_json,'$.extension') "
                          "FROM harness_installations h JOIN tasks t ON t.id=h.task_id WHERE NOT EXISTS ("
                          "SELECT 1 FROM harness_detachments WHERE installation_id=h.task_id) AND NOT EXISTS ("
                          "SELECT 1 FROM plan_decisions d WHERE d.plan_id=h.plan_id AND d.decision='cancelled' "
                          "AND NOT EXISTS (SELECT 1 FROM plan_decisions n WHERE n.previous_id=d.id))").fetchall()
        plans = {name: (task, done) for task, done, name in rows}
        if not rows:
            if starting and db.execute("SELECT 1 FROM harness_detachments LIMIT 1").fetchone():
                raise Problem("harness_detached", "이 프로젝트는 하네스 적용을 해제했습니다. 일반 대화는 codex로 시작하고 "
                              "다시 적용하려면 이 폴더에서 oneploom init을 실행하세요.", 3)
            return None
        if None not in plans or len(rows) != len(plans) or set(plans) - {None, "explainers", "git"}:
            raise Problem("harness_plans_ambiguous", "설치 기준이 여러 개입니다. 현재 기록을 확인해 주세요.", 3)
        if git and "git" not in plans:
            if not plans[None][1]:
                raise Problem("harness_plan_pending", "먼저 oneploom init으로 기본 하네스 준비를 마쳐 주세요.", 3)
            return None
        task, completed = plans["git"] if git else plans.get("explainers" if explainers else None, plans[None])
        review = read_review(db, [task], operation="project.install")
        if json.loads(review.scope_json)["plans"][0]["request"].get("component") != "harness":
            raise Problem("harness_plan_mismatch", "기록이 프로젝트 하네스 준비를 가리키지 않습니다.", 3)
        pending = pending_copies(db)
        started = completed is None and db.execute(
            "SELECT 1 FROM attempts WHERE plan_id=? AND kind='apply' LIMIT 1", (review.plans[0].plan_id,)
        ).fetchone() is not None
    plan = Installation(path, review, completed is not None, pending, started)
    if explainers and not plan.scope()["request"].get("explainers"):
        if not completed:
            raise Problem("harness_plan_pending", "기본 설치가 진행 중입니다. init으로 먼저 마친 뒤 "
                          "init --explainers로 설명 스킬을 추가하세요.", 3)
        return None
    if check_files and explainers and completed and _read(root / bundle.EXPLAINER)[0] is None:
        raise Problem("explainer_missing", "설명 스킬 설치 기록과 파일이 다릅니다. "
                      "기존 변경을 확인하고 원본을 복구한 뒤 다시 확인하세요.", 3)
    return plan


def _has_instructions(body):
    try:
        return bool(body and body.decode("utf-8-sig").strip())
    except UnicodeError as error:
        raise Problem("harness_assets_conflict", "팀 지침을 UTF-8로 읽지 못했습니다. 파일 형식을 확인해 주세요.", 3) from error


def shared_configuration(root, *, fallback_files=None):
    """팀 적용본을 그대로 쓸 수 있는 경우만 제시한다. 의미 검토나 파일 소유를 대신하지 않는다."""
    _, candidates, preserved = inspect_assets(root)
    if candidates:
        return None

    def instructions():
        yield from INSTRUCTION_FILES
        if fallback_files:
            yield from fallback_files()

    # 빈 override는 다음 지침을 가린다. 우선 지침이 불명확하면 기존 통합 검토를 유지한다.
    for name in instructions():
        observed, body = _read(root / name)
        preserved[name] = asdict(observed) if observed else None
        if body is not None:
            if not _has_instructions(body):
                return None
            return Integration(name, preserved, {}, None)
    return None


def reused_files(preserved):
    """나중에 생긴 파일을 감지하려고 기록한 빈 경로는 재사용한 파일이 아니다."""
    return [name for name, observation in preserved.items() if observation is not None]


def preview(root, *, explainers=False, fallback_files=None):
    """변경 파일 목록만 반환한다. 원문/개인 설정 본문은 출력 자료에 복사하지 않는다."""
    load_connection(root)
    existing = read_installation(root, explainers=explainers)
    if not existing and explainers and read_installation(root):
        _, candidates, preserved = inspect_assets(root, explainers=True, extension=True)
        return {"status": "available", "changes": [{"path": name, "action": "create"} for name in candidates],
                "reused": reused_files(preserved), "message": "설명 스킬 추가 범위입니다. AI 분석이나 문서 작성은 없습니다."}
    if existing:
        scope = existing.scope()
        return {"status": "ready" if existing.completed else "prepared", "plan_ref": existing.reference(),
                "register_project": not existing.completed and scope["request"].get("register_project", False),
                "changes": [{"path": c["details"]["path"], "action": c["action"]} for c in scope["changes"]],
                "reused": reused_files(scope["change"]["context"]["preserved"])}
    shared = shared_configuration(root, fallback_files=fallback_files)
    if shared:
        candidates, preserved = {}, {}
        if explainers:
            _, candidates, preserved = inspect_assets(root, explainers=True, extension=True)
        return {"status": "shared", "changes": [{"path": name, "action": "create"} for name in candidates],
                "reused": reused_files(shared.sources | preserved),
                "register_project": True,
                "message": "기존 팀 구성을 그대로 사용할 수 있습니다. init에서 이 사본의 등록 범위를 확인하세요."}
    return {"status": "analysis_required", "changes": [], "reused": [], "register_project": True,
            "message": "최초 통합은 Codex가 기존 규칙을 분석한 뒤 변경 후보를 만듭니다. init으로 분석과 적용 전 검토를 진행해 주세요."}


def prepare(root, *, reviewed=None, explainers=False, git=False, register_project=False):
    if find_state_database(root) is None:
        raise Problem("connection_setup_required", "먼저 init을 대화형으로 실행하거나 connect로 WIKI 연결을 준비해 주세요.", 3)
    with directory_ownership(root), protected_state_exclusion(root):
        existing = read_installation(root, explainers=explainers, git=git)
        if existing:
            return existing
        extension = (git or explainers) and read_installation(root) is not None
        if git and (not extension or explainers):
            raise Problem("harness_required", "기본 설치를 마친 뒤 oneploom git on으로 추가해 주세요.", 3)
        if not extension and reviewed is None:
            raise Problem("harness_analysis_required", "최초 통합의 Codex 분석이 필요합니다. init 또는 init --prepare로 후보를 먼저 확인해 주세요.", 3)
        load_connection(root)
        path = find_state_database(root)
        before, candidates, preserved = inspect_assets(root, explainers=explainers, extension=extension, git=git,
                                                      editing=bool(reviewed and reviewed.candidates))
        if extension:
            reviewed = None
        for source, expected in (reviewed.sources.items() if reviewed else ()):
            if source not in before:
                before[source] = _read(root / source, reference=source not in reviewed.candidates)
            actual = before[source][0]
            if (asdict(actual) if actual else None) != expected:
                raise Problem("harness_inputs_changed", "분석한 원문이 계획 저장 전에 달라졌습니다. init으로 현재 파일을 다시 확인해 주세요.", 3)
            preserved[source] = expected
        instructions_path = reviewed.instructions_path if reviewed else None
        if reviewed:
            # 하위 폴더의 변경이 유효해도 프로젝트 루트에 적용할 지침은 따로 필요하다.
            if instructions_path not in reviewed.candidates and not reviewed.sources.get(instructions_path):
                raise Problem("harness_analysis_invalid", "프로젝트에서 읽을 지침이 없거나 비어 있습니다. "
                              "선택한 지침과 분석 결과를 확인한 뒤 init으로 다시 준비하세요.", 3)
            for name in reviewed.candidates.keys() & bundle.BASE_FILES:
                _check_asset(name, reviewed.candidates[name])
            candidates.update(reviewed.candidates)
        for source in candidates:
            preserved.pop(source, None)
        identifiers = [str(uuid4()) for _ in range(3)]
        changes = tuple(PlanChange(name, i, "modify" if before.get(name, (None,))[0] else "create",
                                   {"path": name, "before": asdict(before[name][0]) if before.get(name, (None,))[0] else None,
                                    "after_sha256": hashlib.sha256(content).hexdigest(), "after_size": len(content)})
                        for i, (name, content) in enumerate(candidates.items()))
        context = {"version": __version__, "candidates": {name: base64.b64encode(body).decode("ascii") for name, body in candidates.items()},
                   "distribution": bundle.distribution(before, candidates, instructions_path,
                                                       git_preserved=preserved if git else None),
                   "preserved": preserved, "instructions_path": instructions_path, "analysis": reviewed.review if reviewed else None,
                   "analysis_settings_key": reviewed.settings_key if reviewed else None}
        with inspect_database(path) as db:
            db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
            project_id = db.execute("SELECT project_id FROM current_connection WHERE singleton=1").fetchone()[0]
        request = {"operation": "project.install", "component": "harness"}
        if reviewed and reviewed.review is None:
            request["shared"] = True
        if explainers:
            request["explainers"] = True
        if extension:
            request["extension"] = "git" if git else "explainers"
        elif register_project:
            request["register_project"] = True
        task = TaskPlan(identifiers[0], identifiers[1], {"project_id": project_id, "project_root": str(root)},
                        request, "Git 스킬 추가" if git else "설명 스킬 추가" if extension else "조건부 하네스 자산 준비",
                        context, {})
        checks = VerificationPlan(identifiers[2], "파일 적용/재읽기. 호스트 신뢰와 AI 사용은 별도 확인", {}, {}, ())
        unit = PlanUnit("harness", "required", "not_required", "not_required",
                        {"scope": "파일 생성/보존/재읽기", "pending": "Codex 프로젝트/훅 신뢰와 실제 사용"}, changes)
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            prepare_plan(db, task, revision=0, verification=checks, units=(unit,))
            db.execute("INSERT INTO harness_installations(task_id,plan_id) VALUES(?,?)", (task.task_id, task.plan_id))
            review = read_review(db, [task.task_id], operation="project.install")
        return Installation(path, review, False)


def _check_preserved(root, preserved, *, git=False):
    for name, expected in preserved.items():
        actual, _ = _read(root / name, reference=True)
        if (asdict(actual) if actual else None) != expected:
            cancel_command = "oneploom git off" if git else "준비할 때와 같은 옵션으로 init --cancel"
            raise Problem("harness_inputs_changed", f"확인 뒤 {name}이 달라졌습니다. 현재 파일을 보존합니다. "
                          f"적용 전이면 {cancel_command} 후 새 계획을 확인하세요. "
                          "적용 중이었다면 변경된 파일과 보존 기록을 먼저 대조해 주세요.", 3)


def cancel(root, reference, *, evidence, explainers=False, git=False):
    """파일 적용 전의 계획만 취소한다. 원문과 이전 계획/확인 이력은 그대로 둔다."""
    with directory_ownership(root), protected_state_exclusion(root):
        current = read_installation(root, explainers=explainers, git=git)
        if current is None or current.reference() != reference:
            check = "oneploom git status" if git else "init --cancel"
            raise Problem("harness_plan_changed", f"현재 미완료 계획이 아닙니다. {check}로 상태를 다시 확인해 주세요.", 3)
        with transaction(current.state_path, db_id=current.review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            ref, = current.review.plans
            if current.completed or db.execute("SELECT 1 FROM attempts WHERE plan_id=? AND kind='apply'",
                                               (ref.plan_id,)).fetchone():
                command = "oneploom git on" if git else "같은 init"
                raise Problem("harness_apply_started", "이미 파일 적용을 시작한 계획은 취소로 없애지 않습니다. "
                              f"{command}으로 남은 적용/복구 상태를 확인해 주세요.", 3)
            save_review(db, current.review, [DecisionRequest(str(uuid4()), ref.task_id, ref.plan_id, ref.decision_id)],
                        decision=PlanDecision.CANCELLED, evidence=evidence)


def recovery_reference(root, *, explainers=False, git=False, if_needed=False):
    """현재 설치의 미완료 쓰기 하나를 조회한다. 본문을 출력하거나 자동 덮어쓰지 않는다."""
    current = read_installation(root, explainers=explainers, git=git)
    if current is None or current.completed:
        raise Problem("harness_recovery_missing", "복구할 미완료 설치가 없습니다.", 3)
    with inspect_database(current.state_path) as db:
        rows = db.execute("SELECT f.change_id,f.intent_json,f.progress_json FROM file_edits f "
                          "JOIN attempts a ON a.id=f.attempt_id WHERE a.plan_id=? AND f.result_json IS NULL "
                          "ORDER BY a.sequence", (current.review.plans[0].plan_id,)).fetchall()
    for change_id, intent, progress in rows:
        intent, progress = json.loads(intent), json.loads(progress)
        if progress["phase"] not in ("writing", "restoring") and "created" not in progress:
            continue
        actual, _ = _read(root / intent["path"])
        original = observation(intent["before"] if intent["before"] else progress["created"])
        if actual is None or (actual.identity, actual.file_id) != (original.identity, original.file_id):
            raise Problem("edit_target_changed", "중단 뒤 파일이 삭제되거나 교체됐습니다. 해당 파일을 보존하고 원래 작업 사본인지 확인해 주세요.", 3)
        if if_needed and (actual.sha256, actual.size) == (intent["after_sha256"], intent["after_size"]):
            continue
        return {"change_id": change_id, "path": intent["path"], "current": asdict(actual)}
    if if_needed:
        return None
    raise Problem("harness_recovery_missing", "확인할 중단 쓰기 기록이 없습니다. 현재 설치 상태를 확인해 주세요.", 3)


def apply(root, reference, *, evidence=None, recovery=None, progress=None, explainers=False, git=False):
    """새 선택은 증거를 받아 저장하고, 이미 승인한 같은 범위는 중복 질문 없이 재개한다."""
    with directory_ownership(root), protected_state_exclusion(root):
        current = read_installation(root, explainers=explainers, git=git)
        if current is None or reference != current.reference():
            raise Problem("harness_plan_changed", "현재 하네스 준비의 plan_ref가 아닙니다. init --preview로 다시 확인해 주세요.", 3)
        scope = current.scope()
        if current.completed:
            return {"status": "ready", "reused": True,
                    "retained": retry_copies(root, current.review.db_id, current.pending)}
        if recovery is not None and (evidence is None or recovery != recovery_reference(root, explainers=explainers, git=git)):
            raise Problem("edit_recovery_changed", "복구 확인의 파일 관측과 현재 상태가 다릅니다. 현재 내용을 다시 확인해 주세요.", 3)
        _check_preserved(root, scope["change"]["context"]["preserved"], git=git)
        with transaction(current.state_path, db_id=current.review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            ref, = current.review.plans
            if not db.execute("SELECT 1 FROM attempts WHERE plan_id=? AND kind='apply'", (ref.plan_id,)).fetchone():
                # 첫 쓰기 전에 전체 원문을 확인한다. 뒤쪽 파일의 변경을 앞쪽 파일 저장 후 발견하지 않는다.
                _check_preserved(root, {c["details"]["path"]: c["details"]["before"] for c in scope["changes"]}, git=git)
            decision = read_current_decision(db, ref.plan_id)
            approved = decision and decision[3] == PlanDecision.APPROVED and decision[4] == current.review.sha256
            if evidence is not None:
                validate_decisions([DecisionRequest(str(uuid4()), ref.task_id, ref.plan_id, ref.decision_id)],
                                   operation=current.review.operation, decision=PlanDecision.APPROVED,
                                   scope_hash=current.review.sha256, evidence=evidence)
            if approved:
                decision_id = decision[0]
            elif evidence is not None:
                decision_id = str(uuid4())
                save_review(db, current.review, [DecisionRequest(decision_id, ref.task_id, ref.plan_id, ref.decision_id)],
                            decision=PlanDecision.APPROVED, evidence=evidence)
            else:
                raise Problem("harness_confirmation_required", "설치할 파일 범위를 확인해야 합니다. init을 대화형으로 실행해 주세요.", 3)
        candidates = scope["change"]["context"]["candidates"]
        if progress is not None and scope["changes"]:
            progress("하네스 파일 준비", 0, len(scope["changes"]))
        retained = []
        remaining = set(current.pending)
        for completed, change in enumerate(sorted(scope["changes"], key=lambda value: value["position"]), 1):
            journal = FileEditJournal.start(current.state_path.parent, root, current.review,
                                            decision_id=decision_id, change_id=change["id"])
            repair = ({"current": recovery["current"], "evidence": evidence}
                      if recovery is not None and change["id"] == recovery["change_id"] else None)
            result = apply_file_edit(journal, base64.b64decode(candidates[change["details"]["path"]], validate=True), recovery=repair)
            remaining.discard((journal.attempt_id, journal.change_id))
            if result["status"] != "applied":
                raise Problem("harness_apply_pending", "파일 적용이 남았습니다. 같은 init으로 상태를 재확인해 주세요.", 3)
            if result["cleanup"] != "complete":
                retained.append(result["cleanup_reason"])
            if progress is not None:
                progress("하네스 파일 준비", completed, len(scope["changes"]))
        if progress is not None:
            if scope["changes"]:
                progress("하네스 파일 준비", len(scope["changes"]), len(scope["changes"]), finished=True)
            progress("하네스 적용 확인")
        _check_preserved(root, scope["change"]["context"]["preserved"], git=git)
        # 본문은 AI가 필요할 때 작성한다. 설치는 Git 제외된 복구 폴더만 준비한다.
        if not scope["request"].get("extension"):
            folder = root / ".oneploom/followup"
            protection = protected_directory(folder) if folder.exists() else private_directory(folder)
            with protection:
                pass
        for change in scope["changes"]:
            actual, _ = _read(root / change["details"]["path"])
            if actual is None or (actual.sha256, actual.size) != (change["details"]["after_sha256"], change["details"]["after_size"]):
                raise Problem("harness_result_changed", "파일 적용 뒤 내용이 달라졌습니다. 사용자 편집을 덮지 않고 현재 상태를 확인해 주세요.", 3)
        result = {"status": "ready", "reused": False}
        retained.extend(retry_copies(root, current.review.db_id, remaining))
        if retained:
            result["retained"] = retained
        registered = None
        if scope["request"].get("register_project"):
            # 재읽기까지 끝난 기본 설치에만 적용한다. DB 확정 전 종료돼도 같은 등록은 중복되지 않는다.
            try:
                catalog.update(catalog_path(), root)
            except Problem as error:
                registered = False
                result["catalog"] = {"status": "incomplete", "reason": error.reason, "message": str(error)}
            else:
                registered = True
                result["catalog"] = {"status": "ready"}
        with transaction(current.state_path, db_id=current.review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            db.execute("UPDATE harness_installations SET completed_at=?,catalog_registered=? WHERE task_id=?",
                       (datetime.now(timezone.utc).isoformat(), registered, ref.task_id))
            db.execute("UPDATE attempts SET state='ended',ended_at=?,revision=revision+1 WHERE plan_id=? AND kind='apply' AND state='prepared'",
                       (datetime.now(timezone.utc).isoformat(), ref.plan_id))
        if progress is not None:
            progress("하네스 적용 확인", finished=True)
        return result


def read_release(db):
    """완료한 갱신의 배포 입력만 다음 비교와 현재 설치 역할 확인에 사용한다."""
    row = db.execute("SELECT r.task_id,r.version,r.source_json,r.sha256,u.outcome,"
                     "json_extract(p.context_json,'$.source_sha256'),json_extract(p.context_json,'$.release.version') "
                     "FROM harness_release r LEFT JOIN harness_updates u ON u.task_id=r.task_id "
                     "LEFT JOIN tasks t ON t.id=r.task_id LEFT JOIN plans p ON p.id=t.current_change_plan_id").fetchone()
    if not row:
        return None
    task, version, source, digest, outcome, expected, expected_version = row
    if (outcome != "applied" or version != expected_version or digest != expected
            or hashlib.sha256(source.encode()).hexdigest() != digest):
        raise Problem("update_release_invalid", "프로젝트의 배포 기록과 검증한 입력이 일치하지 않습니다. 설치 기록을 확인하세요.", 3)
    return task, version, json.loads(source)


def generated_assets(context):
    """현재 명령의 템플릿과 무관하게 당시 설치한 파일만 복원한다."""
    assets = {}
    for name in context["distribution"]["files"]:
        if name in assets:
            raise ValueError("duplicate installation path")
        assets[name] = base64.b64decode(context["candidates"][name], validate=True)
    return assets


def available_git_skills(root, plan, *, requested=None):
    """사용자가 같은 이름의 스킬을 두거나 편집한 경우 그 역할만 팀에 맡긴다."""
    if not plan or not plan.completed:
        return []
    context = plan.scope()["change"]["context"]
    with inspect_database(plan.state_path) as db:
        current = read_release(db)
    try:
        distribution = context["distribution"]
        if current and plan.reference()["task_id"] in current[2]["installations"]:
            templates = {name: current[2]["assets"][name].encode() for name in distribution["files"]}
        else:
            templates = generated_assets(context)
        approved = {name: bundle.skill_hashes(body) for name, body in templates.items()}
        shared = distribution.get("shared_git")
        approved.update(shared if shared is not None else bundle.shared_git_skills(context["preserved"]))
    except (ValueError, KeyError, AttributeError, TypeError) as error:
        raise Problem("git_skills_unavailable", "설치한 Git 스킬의 기준을 확인할 수 없습니다. "
                      "기존 파일을 유지하고 프로젝트의 설치 기록을 확인하세요.", 3) from error
    roles = []
    for role, name in bundle.GIT_SKILLS.items():
        if name in approved and (requested is None or requested == role):
            observed, _ = _read(root / name, reference=True)
            if observed and observed.sha256 in approved[name]:
                roles.append(role)
    return roles
