"""프로젝트별 선택과 명시적으로 요청한 GitHub 작업을 구분한다."""

from hashlib import sha256
from importlib import import_module

from ..errors import Problem
from ..harness import bundle, installation
from ..plans.validation import json_object
from ..platforms.windows.ownership import directory_ownership
from ..projects import sharing
from ..projects.exclusion import protected_state_exclusion
from ..projects.store import read_settings
from ..state.database import SCHEMA_VERSION, inspect_database, transaction
from .prompts import confirm, show


def _github(module):
    try:
        return import_module(f"..github.{module}", __package__)
    except ImportError as error:
        raise Problem("github_unavailable", "GitHub 기능을 불러올 수 없습니다. 프로젝트와 기존 작업을 유지하고 "
                      "공식 배포본에서 OnepLoom 명령 설치를 확인하세요.", 3) from error


def _base(root):
    base = installation.read_installation(root)
    if not base or not base.completed:
        raise Problem("harness_required", "먼저 oneploom init으로 프로젝트 하네스를 준비해 주세요.", 3)
    return base


def _enabled(base):
    with inspect_database(base.state_path) as db:
        row = db.execute("SELECT enabled FROM git_settings WHERE singleton=1").fetchone()
        return bool(row and row[0])


def _choose(root, base, action, restriction=None):
    with directory_ownership(root), protected_state_exclusion(root):
        with transaction(base.state_path, db_id=base.review.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            read_settings(db, root=root)
            if action in ("on", "off"):
                db.execute("INSERT INTO git_settings(singleton,enabled) VALUES(1,?) "
                           "ON CONFLICT(singleton) DO UPDATE SET enabled=excluded.enabled", (int(action == "on"),))
                return
            sharing.local_only(db, required=True)
            if restriction == "local":
                db.execute("INSERT INTO git_local_only(role) VALUES(?) ON CONFLICT DO NOTHING", (action,))
            else:
                db.execute("DELETE FROM git_local_only WHERE role=?", (action,))


def _activate(root, base, *, approval=None, terminal=None, stream=None, output=None):
    plan = installation.prepare(root, git=True)
    recovery = installation.recovery_reference(root, git=True, if_needed=True) if plan.started else None
    reference = plan.review.sha256
    message = "기존 파일은 보존합니다."
    if recovery:
        reference = sha256(json_object({"plan": plan.reference(), "recovery": recovery}).encode()).hexdigest()
        message = (f"중단된 파일 {recovery['path']}의 현재 내용을 확인해 주세요. "
                   "승인하면 현재 본문을 로컬 DB에 보존한 뒤 처음 설치하려던 내용으로 다시 저장합니다.")
        if terminal is not None:
            show(output, "", message)
            terminal, yes = confirm(stream, output, "현재 내용을 보관하고 다시 저장할까요?", default=False)
            if not yes:
                return {"operation": "git", "status": "unchanged", "message": "현재 파일과 중단 기록을 유지했습니다."}, 0
    if terminal is None and approval is None:
        changes = [] if plan.completed else [c["details"]["path"] for c in plan.scope()["changes"]]
        return {"operation": "git", "status": "needs_input", "plan": reference, "changes": changes,
                "message": message + " 변경 범위를 확인한 뒤 git on --apply에 계획 식별값을 전달하세요."}, 3
    if terminal is None and approval != reference:
        raise Problem("harness_plan_changed", "기존 계획과 다릅니다. oneploom git on --json으로 다시 확인하세요.", 3)
    if not plan.completed:
        evidence = ({"channel": "terminal", "response": terminal} if terminal is not None else
                    {"channel": "agent", "response": "Git 자동화 추가 요청과 표시한 변경 범위를 확인함"})
        installation.apply(root, plan.reference(), git=True, evidence=evidence, recovery=recovery)
    if not installation.available_git_skills(root, installation.read_installation(root, git=True)):
        raise Problem("git_skills_unavailable", "사용 가능한 기본 Git 스킬이 없습니다. 팀의 기존 절차를 사용하세요.", 3)
    _choose(root, base, "on")
    return _status(root, base, True)


def offer(root, stream, output):
    show(output, "\n[선택 기능  Git 자동화]\n",
         "  Codex에서 이슈, 기존 Project 등록, 브랜치 준비, 선택 커밋, push와 PR을 요청할 수 있습니다.",
         "  팀과 공유하는 .agents/skills 아래 Git 스킬을 추가합니다. 기존 스킬은 유지합니다.",
         f"  새 스킬을 설치할 때 {bundle.NOTICE}가 없으면 OnepLoom 고지도 추가합니다.",
         "  이 작업 사본에서만 켜집니다. 커밋이나 원격 변경을 실행하지 않습니다.",
         "  건너뛰어도 대화를 시작할 수 있습니다. 나중에 oneploom git on으로 추가할 수 있습니다.")
    try:
        response, yes = confirm(stream, output, "이 작업 사본에서 Git 자동화를 사용할까요?", default=False)
        if yes:
            return _activate(root, _base(root), terminal=response, stream=stream, output=output)
    except Problem as error:
        if error.reason != "input_ended":
            raise
    return {"operation": "git", "status": "unchanged", "message": "Git 자동화는 그대로 두었습니다."}, 0


def _status(root, base, enabled, *, include_recent=False):
    plan = installation.read_installation(root, git=True)
    ready = bool(plan and plan.completed)
    recent = []
    roles = []
    message = "Git 자동화 꺼짐. oneploom git on으로 추가하거나 다시 켤 수 있습니다."
    if enabled and ready:
        roles = installation.available_git_skills(root, plan)
        if include_recent:
            recent = _github("records").recent(base)
        message = "Git 자동화 사용 중. 사용 가능한 작업  " + (", ".join(roles) or "없음")
        if len(roles) != len(bundle.GIT_SKILLS):
            message += "\n기존 팀 스킬과 겹치거나 달라진 작업은 팀 절차를 따르세요."
        message += "\n스킬이 보이지 않으면 Codex를 다시 열어 주세요. 끄려면 oneploom git off를 사용하세요."
        for item in recent:
            message += f"\n작업 {item['work']}  " + ", ".join(item["heads"].values())
            if item["issue"]:
                message += "  " + item["issue"]
        if recent:
            if any(item.get("reason") == "pr_history_unavailable" for item in recent):
                message += "\n이 사본에는 PR 전송 기록이 없습니다. 번호가 없어도 이미 제출됐을 수 있습니다."
            message += "\noneploom git pr --check 번호로 실제 상태를 확인하세요."
        elif not include_recent:
            message += "\n이전 PR 작업 번호가 필요하면 oneploom git status --recent로 확인하세요."
    with inspect_database(base.state_path) as db:
        limited = sharing.local_only(db)
    if limited is None:
        message += "\n이 사본의 게시 설정을 확인할 수 없어 새 게시를 보류합니다. 기존 작업 번호로 결과를 확인하세요."
    elif limited:
        message += "\n로컬 전용  " + ", ".join("코드" if role == "code" else "WIKI" for role in limited)
    return {"operation": "git", "status": "ready", "installed": ready, "enabled": enabled and ready,
            "available": roles, "local_only": limited, "recent": recent, "message": message}, 0


def _sharing(root, base, role, choice):
    label = "코드" if role == "code" else "WIKI"
    if choice:
        # 원격이나 WIKI에 지금 접근할 수 없어도 이 사본의 게시를 제한할 수 있다.
        _choose(root, base, role, choice)
        local = choice == "local"
        message = (f"{label}는 로컬에서만 사용합니다." if local else f"{label} 게시 제한을 해제했습니다.")
        return {"operation": "git", "status": "ready", "role": role, "restricted": local,
                "message": message + " 원격과 기존 기록은 그대로이며 새로 게시한 내용은 없습니다."}, 0
    with inspect_database(base.state_path) as db:
        limited = sharing.local_only(db)
    local = None if limited is None else role in limited
    state = _github("branches").location(root, role)
    policy = {True: "로컬 전용", False: "요청할 때만 공유", None: "설정 미확인으로 게시 보류"}[local]
    return {"operation": "git", "status": "ready", "role": role, "restricted": local,
            **state, "message": f"{label}  {state['message']}\n게시 설정  {policy}"}, 0


def run(root, args, stream, output):
    base = _base(root)
    if args.action in ("code", "wiki"):
        return _sharing(root, base, args.action, args.sharing)
    enabled = _enabled(base)
    if args.action == "off":
        if enabled:
            _choose(root, base, "off")
        else:
            plan = installation.read_installation(root, git=True)
            if plan and not plan.completed:
                installation.cancel(root, plan.reference(), git=True,
                                    evidence={"channel": "terminal", "response": "oneploom git off"})
        return {"operation": "git", "status": "ready", "enabled": False,
                "message": "이 작업 사본의 Git 자동화가 꺼져 있습니다. 팀 파일과 기존 작업은 보존합니다."}, 0
    if args.action == "status" or (args.action == "on" and enabled):
        return _status(root, base, enabled, include_recent=args.recent)
    if args.action == "on":
        if args.apply is None and not args.json and stream.isatty() and output.isatty():
            return offer(root, stream, output)
        return _activate(root, base, approval=args.apply)
    if not enabled:
        raise Problem("git_disabled", "이 작업 사본의 Git 자동화가 꺼져 있습니다. 원하면 oneploom git on으로 켜세요.", 3)
    plan = installation.read_installation(root, git=True)
    if not installation.available_git_skills(root, plan, requested=args.action):
        raise Problem("git_skill_unavailable", "선택한 Git 스킬이 없거나 팀에서 수정했습니다. 기존 절차를 확인하세요.", 3)
    if args.action == "issue":
        return _github("issues").run(root, base, args, stream)
    if args.action == "commit":
        from ..projects import commits

        with directory_ownership(root), protected_state_exclusion(root):
            return commits.commit(root, base.state_path.parent, args, stream)
    return _github("sync").synchronize(root, base, args, stream)
