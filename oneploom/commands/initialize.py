"""최초 연결과 프로젝트 하네스 준비를 같은 명령에서 안내한다."""

from argparse import Namespace
from functools import partial
import json

from ..errors import Problem
from ..harness import analysis, bundle, host, installation, integration
from ..installation.editing import retry_copies
from ..projects.connect import cleanup_request, resume_connection
from ..projects.loading import load_connection
from .arguments import parse_args
from .connect import run as connect_run
from .prompts import cleanup_notice, confirm, show
from .inputs import read_json
from .reconnect import confirm_move
from .progress import Progress


CATALOG_NOTICE = ("현재 Windows 계정의 목록에 프로젝트 경로를 등록합니다.\n"
                  "다른 폴더에서도 선택할 수 있습니다. WIKI 경로와 Codex 설정은 목록에 넣지 않습니다.")
SHARED_NOTICE = ("팀의 지침과 기본 스킬, 훅을 그대로 사용합니다. 설치 분석을 다시 실행하지 않습니다.\n"
                 "이 PC에 등록해도 Codex가 프로젝트나 훅을 자동으로 신뢰하지는 않습니다.")


def read_request(args, stream):
    if args.input is None:
        return {}
    try:
        value = read_json(args.input, stream)
        if not isinstance(value, dict) or (set(value) - {"plan_ref", "evidence", "recovery_ref", "decision"} or not {"plan_ref", "evidence"} <= set(value)):
            raise ValueError("input fields")
        if value.get("decision", "approved") not in ("approved", "cancelled") or (value.get("decision") == "cancelled" and "recovery_ref" in value):
            raise ValueError("decision")
        return value
    except (ValueError, OSError, UnicodeError, RecursionError) as error:
        raise Problem("invalid_install_input", "init --apply 입력에는 준비한 plan_ref와 실제 확인의 evidence를 전달해 주세요.", 2) from error


def ensure_connection(root, stream, output):
    try:
        connected = resume_connection(root)
    except Problem as error:
        if error.reason == "project_moved" and stream.isatty() and output.isatty():
            return confirm_move(root, stream, output)
        if (error.reason not in ("connection_setup_required", "wiki_not_connected", "connection_not_approved")
                or not stream.isatty() or not output.isatty()):
            raise
    else:
        cleanup = cleanup_request(root)
        notice = cleanup_notice(cleanup)
        if notice:
            show(output, "", notice)
        return connected
    show(output, "\n[첫 연결]\n", "  WIKI를 연결한 뒤 기존 팀 구성을 사용할 수 있는지 확인합니다.",
         "  새 구성이 필요하면 Codex가 지침과 설정을 읽기 전용으로 분석합니다.",
         "  AI 사용량이 발생하며 한도에 도달하면 중단될 수 있습니다.",
         "  파일을 바꾸기 전에 변경 내용을 보여 드립니다.")
    result, code = connect_run(root, parse_args(["connect"]), {}, stream, output)
    if code:
        # init과 start 모두 바깥 명령이 원래 중단 이유를 한 번만 안내한다.
        raise Problem(result.get("reason", "user_cancelled"), result["message"], code)
    if result.get("cleanup", {}).get("status") == "pending":
        show(output, result["message"])
    else:
        show(output, f"WIKI 연결 확인: {result['wiki_root']}")
    return resume_connection(root)


def _installation_result(result, message, retained, *, host_error=None):
    """파일과 목록의 처리 결과를 먼저 설명하고, 확인할 일과 다음 행동을 붙인다."""
    lines = [message.strip()]
    catalog = result.get("catalog", {})
    if catalog.get("status") == "ready":
        lines.append("사용자 프로젝트 목록에 등록했습니다.")
    elif catalog.get("status") == "incomplete":
        lines.extend(("목록 등록은 확인하지 못했습니다. " + catalog["message"],
                      "목록이 없어도 이 폴더에서 시작할 수 있습니다. 다시 등록하려면 oneploom projects add --project . 을 실행하세요."))
    if retained:
        result.update(cleanup="pending", cleanup_reasons=retained)
        lines.append("작업용 사본은 보존했습니다. 다음 하네스 준비 때 정리만 다시 확인합니다.")
    if host_error is not None:
        lines.extend(("\n[Codex 등록 확인 필요]\n", str(host_error),
                      "\n아직 대화를 열지 않았습니다. 등록 상태를 확인한 뒤 이 폴더에서 같은 옵션으로 oneploom을 다시 실행하세요.",
                      "이미 저장한 파일은 다시 설치하지 않습니다."))
        return result | {"stage": "host", "status": "needs_input", "reason": host_error.reason,
                         "message": "\n".join(lines).strip()}, 3
    if catalog.get("status") == "incomplete":
        return result | {"status": "error", "stage": "catalog", "reason": catalog["reason"],
                         "message": "\n".join(lines).strip()}, 1
    return result | {"status": "ready", "message": "\n".join(lines).strip()}, 0


def _show_files(output, changes, *, group_skills=False):
    skills = 0
    for change in changes:
        new = change["action"] == "create"
        if group_skills and new and change["path"] in bundle.BASE_SKILLS.values():
            skills += 1
            continue
        show(output, f"  {'추가' if new else '수정'}: {change['path']}")
    if skills:
        show(output, f"  추가: 기본 스킬 {skills}개 (.agents/skills)")


def _show_details(output, result, defaults):
    show(output, "[전체 파일 목록과 검토 근거]\n")
    _show_files(output, result["changes"])
    for path in result["reused"]:
        show(output, f"  유지: {path}")
    if result["review"]:
        for finding in result["review"]["findings"]:
            show(output, f"  {integration.REQUIREMENTS[finding['requirement']]}: {finding['reason']}")
    for edit in defaults:
        show(output, f"\n{edit['path']}에 추가할 기본 지침", edit["after"])


def _show_plan(output, root, result, context):
    """기존 원문을 바꾸는 제안은 접지 않는다."""
    changes, review = result["changes"], result["review"]
    defaults = []
    created = {c["path"] for c in changes if c["action"] == "create"}
    title = "팀 구성 확인" if result.get("shared") else "설치 내용 확인"
    show(output, f"\n[{title}]\n", f"  프로젝트: {root}")
    if changes:
        show(output, f"  새 파일 {len(created)}개, 수정 {len(changes) - len(created)}개")
        _show_files(output, changes, group_skills=True)
    else:
        show(output, "  프로젝트 파일은 바꾸지 않습니다.")
    if result.get("shared"):
        show(output, "", SHARED_NOTICE, f"팀 지침: {context['instructions_path']}")
    if review:
        show(output, "", f"검토한 프로젝트 지침: {review['instructions_path']}")
        descriptions = {"reuse": "기존 규칙 사용", "add": "연결 추가", "conflict": "충돌"}
        for key, label in descriptions.items():
            group = [f for f in review["findings"] if f["disposition"] == key]
            if group:
                show(output, f"  {label}: " + ", ".join(integration.REQUIREMENTS[f["requirement"]] for f in group))
                if key == "conflict":
                    for finding in group:
                        show(output, f"  {finding['reason']}")
        for edit in review["edits"]:
            show(output, f"\n파일: {edit['path']}", f"  이유: {edit['reason']}", f"  영향: {edit['impact']}")
            if not edit["before"] and edit["path"] in created:
                # 새 파일에 배포 원문 그대로 들어갈 때만 접는다. 사용자 편집과 맞춤 제안은 항상 펼친다.
                template = bundle.instructions()
                _, required = bundle.split_writing(template)
                if edit["after"].encode() in (template, required):
                    defaults.append(edit)
                    show(output, "  변경: 새 파일에 OnepLoom 기본 지침을 추가합니다. 적용 전에 전문을 볼 수 있습니다.")
                    continue
            show(output, "변경 전:", edit["before"] or "(원문 교체 없이 추가)", "변경 후:", edit["after"])
    for event, group in context["distribution"].get("hooks", {}).items():
        show(output, f"  {event} 복구 추가 조건: {group['matcher']} (기존 항목 유지)")
    if result.get("register_project"):
        show(output, "", CATALOG_NOTICE)
    show(output, "개인 설정은 유지합니다. 기기별 경로와 설치 기록은 Git에서 제외한 로컬 DB에 저장합니다.")
    return partial(_show_details, output, result, defaults)


def _planned_instructions(scope):
    """Codex가 읽어야 하는 지침은 이번 계획을 모두 적용했을 때의 파일이다."""
    context = scope["change"]["context"]
    name = context["instructions_path"]
    preserved = context["preserved"]
    absent = {path for path, observed in preserved.items() if observed is None}
    size = next((c["details"]["after_size"] for c in scope["changes"] if c["details"]["path"] == name),
                (preserved.get(name) or {}).get("size"))
    if not size:
        raise Problem("harness_plan_mismatch", "현재 계획에서 프로젝트 지침을 확인하지 못했습니다. "
                      "파일 적용 전이면 init --cancel로 계획을 취소하고 다시 준비하세요.", 3)
    return name, size, absent


def run(root, args, stream, output, *, connected=False):
    interactive = not args.json and stream.isatty() and output.isatty()
    explainers = getattr(args, "explainers", False)
    codex_path = getattr(args, "codex", None)
    arguments = getattr(args, "forwarded", ())

    def fallback_files():
        command, settings = analysis.environment(load_connection(root), codex_path, arguments)
        return host.fallback_files(command, root, settings)

    if args.preview:
        result = installation.preview(root, explainers=explainers, fallback_files=fallback_files)
        message = result.get("message", "하네스 자산의 준비 범위를 조회했습니다. 파일과 설정은 수정하지 않았습니다.")
        if result.get("register_project"):
            message += " 적용 시 " + CATALOG_NOTICE
        return {"operation": "init", "stage": "plan", **result, "message": message}, 0
    data = read_request(args, stream)
    if getattr(args, "cancel", False) or data.get("decision") == "cancelled":
        current = installation.read_installation(root, explainers=explainers)
        if current is None:
            if args.apply:
                raise Problem("harness_plan_changed", "취소 입력에 해당하는 미완료 계획이 없습니다. init --preview로 확인해 주세요.", 3)
            return {"operation": "init", "status": "unchanged", "message": "취소할 미적용 계획이 없습니다."}, 0
        reference = current.reference()
        if args.apply:
            installation.cancel(root, data["plan_ref"], evidence=data["evidence"], explainers=explainers)
        elif not interactive:
            return {"operation": "init", "stage": "cancel", "status": "needs_input", "plan_ref": reference,
                    "message": "파일 적용 전 계획만 취소할 수 있습니다. plan_ref, decision=cancelled와 실제 확인 evidence를 init --apply --input으로 전달해 주세요."}, 0
        else:
            show(output, "\n[하네스 계획 취소]\n", "준비한 하네스 계획만 취소합니다. 프로젝트 파일과 연결 기록은 삭제하지 않습니다.")
            response, agreed = confirm(stream, output, "미적용 계획을 취소할까요?", default=False)
            if not agreed:
                return {"operation": "init", "status": "unchanged", "message": "현재 계획을 유지했습니다."}, 4
            installation.cancel(root, reference, evidence={"channel": "terminal", "response": response},
                            explainers=explainers)
        return {"operation": "init", "status": "cancelled", "message": "미적용 계획을 취소했습니다. init으로 현재 파일을 반영한 새 계획을 준비할 수 있습니다."}, 0
    if not connected and not args.apply and not args.prepare and not args.json:
        ensure_connection(root, stream, output)
    plan = installation.read_installation(root, explainers=explainers, starting=connected)
    if plan is None and explainers and not args.apply and installation.read_installation(root):
        if not interactive and not args.prepare:
            raise Problem("extension_plan_required", "init --explainers --preview로 범위를 확인하고 "
                          "init --explainers --prepare로 설명 스킬 추가 계획을 준비하세요.", 3)
        plan = installation.prepare(root, explainers=True)
    if plan is None:
        if args.apply:
            raise Problem("harness_plan_changed", "적용할 기존 계획이 없습니다. init --prepare로 먼저 후보를 확인해 주세요.", 3)
        reviewed = installation.shared_configuration(root, fallback_files=fallback_files)
        if not interactive and not args.prepare:
            if reviewed:
                raise Problem("harness_plan_required", "기존 팀 구성이 있습니다. init --prepare로 이 사본의 등록 범위를 확인하세요.", 3)
            raise Problem("harness_analysis_required", "최초 통합에는 Codex 분석이 필요합니다. AI 사용을 허용할 때 init --prepare로 후보를 준비해 주세요.", 3)
        if reviewed is None:
            if not args.json:
                show(output, "\n[기존 규칙 분석]\n", f"  프로젝트: {root}",
                     "  현재 Codex가 지침과 설정을 읽기 전용으로 분석합니다. Ctrl+C로 중단할 수 있습니다.",
                     "  AI 사용량이 발생하며 한도에 도달하면 중단될 수 있습니다. 적용 전 변경 내용을 보여 드립니다.")
                output.flush()
            reviewed = analysis.analyze(root, codex_path=codex_path, arguments=arguments)
        plan = installation.prepare(root, reviewed=reviewed, explainers=explainers, register_project=True)
    scope = plan.scope()
    shared = scope["request"].get("shared", False)
    expected_settings = scope["change"]["context"].get("analysis_settings_key")
    if not plan.completed and expected_settings is not None and expected_settings != analysis.settings_key(arguments):
        raise Problem("harness_analysis_settings_changed", "후보를 분석할 때와 Codex 설정 옵션이 다릅니다. 같은 옵션으로 다시 실행하거나, "
                      "파일 적용 전이면 init --cancel 후 새 옵션으로 후보를 준비해 주세요.", 3)
    result = {"operation": "init", "stage": "assets", "plan_ref": plan.reference(),
              "changes": [{"path": c["details"]["path"], "action": c["action"]} for c in scope["changes"]],
              "reused": installation.reused_files(scope["change"]["context"]["preserved"]), "status": "prepared",
              "review": scope["change"]["context"].get("analysis")}
    if args.apply and data["plan_ref"] != plan.reference():
        raise Problem("harness_plan_changed", "현재 프로젝트의 준비한 plan_ref와 입력이 다릅니다. init --preview로 확인해 주세요.", 3)
    if plan.completed:
        retained = () if args.prepare else retry_copies(root, plan.review.db_id, plan.pending)
        return _installation_result(result, "기존 하네스 적용본을 재사용합니다. 사용자 편집은 그대로 유지합니다.", retained)
    if scope["request"].get("register_project"):
        result["register_project"] = True
    if shared:
        result["shared"] = True
    if args.prepare:
        result["message"] = SHARED_NOTICE if shared else "하네스 준비 범위를 저장했습니다. 사용자 확인 전에는 프로젝트 자산을 쓰지 않습니다."
        if result.get("register_project"):
            result["message"] += " 적용 시 " + CATALOG_NOTICE
        if not args.json:
            if output.isatty():
                _show_plan(output, root, result, scope["change"]["context"])
                show(output, "적용하려면 같은 옵션으로 oneploom init을 실행하세요. 자동화에는 --prepare --json을 사용하세요.")
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2), file=output)
        return result, 0
    verify_host = shared or expected_settings is not None
    if verify_host:
        executable, settings = analysis.environment(load_connection(root), codex_path, arguments)
        instructions = _planned_instructions(scope)
    evidence = data.get("evidence")
    recovery = data.get("recovery_ref")

    while True:
        try:
            # 승인 기록만 남기고 중단된 경우에도 첫 쓰기 전의 확인은 생략하지 않는다.
            if verify_host and not plan.started and (evidence or plan.review.plans[0].decision_id):
                try:
                    host.check_installation(executable, root, settings, scope["change"]["context"]["distribution"]["hooks"],
                                            instructions=instructions)
                except Problem as error:
                    if not shared:
                        raise
                    raise Problem(error.reason,
                                  "[팀 구성 확인 필요]\n\n  WIKI 연결은 유지했습니다.\n  팀 파일은 변경하지 않았습니다.\n"
                                  "  이 PC에서 이 사본의 등록을 보류했습니다. 아직 대화를 열지 않았습니다.\n\n"
                                  f"{error}\n\n확인을 마치면 같은 폴더에서 같은 옵션으로 이전 명령을 다시 실행하세요. "
                                  "팀 파일이 그대로라면 준비한 등록안에서 이어갑니다.", error.code) from error
            with Progress(output, enabled=not args.json) as progress:
                applied = installation.apply(root, plan.reference(), evidence=evidence, recovery=recovery, explainers=explainers,
                                             progress=None if args.json else progress.update)
            break
        except Problem as error:
            if error.reason == "file_edit_restored":
                raise Problem(error.reason, "저장에 실패해 수정 전 내용으로 되돌렸습니다. 쓰기 조건을 해결하고 같은 init을 다시 실행해 주세요.", 3) from error
            if error.reason not in ("harness_confirmation_required", "edit_recovery_required", "edit_recovery_pending"):
                raise
            needs_recovery = error.reason != "harness_confirmation_required"
            if needs_recovery:
                recovery = installation.recovery_reference(root, explainers=explainers)
                result["recovery_ref"] = recovery
            if not interactive:
                return result | {"status": "needs_input", "reason": error.reason,
                                 "message": "init으로 현재 범위를 확인해 주세요. 자동화에서는 plan_ref와 실제 확인 evidence, "
                                            "중단 파일이 있으면 recovery_ref도 init --apply --input으로 전달합니다."}, 3
            details = None
            if needs_recovery:
                show(output, "\n[중단 작업 확인]\n", f"프로젝트: {root}", f"중단된 파일: {recovery['path']}")
                if result.get("register_project"):
                    show(output, CATALOG_NOTICE)
                show(output, "중단 뒤 직접 편집한 부분이 있는지 현재 파일을 확인하세요.",
                     "진행하면 현재 본문을 로컬 DB에 보존한 뒤 처음 확인한 설치 내용으로 다시 저장합니다.")
                question = "이 파일을 보존하고 준비한 내용으로 다시 저장할까요?"
            else:
                details = _show_plan(output, root, result, scope["change"]["context"])
                question = ("팀이 검토한 구성을 그대로 쓰도록 이 사본을 등록할까요?"
                            if shared and not result["changes"] else "이 하네스 준비를 적용할까요?")
            response, agreed = confirm(stream, output, question, default=False, details=details)
            if not agreed:
                return result | {"status": "cancelled", "message": "하네스 적용을 취소했습니다. 기록과 현재 파일을 보존했습니다."}, 4
            evidence = {"channel": "terminal", "response": response}
    if "catalog" in applied:
        result["catalog"] = applied["catalog"]
    message = ""
    if not scope["request"].get("extension"):
        message = ("하네스 파일을 준비하고 다시 읽어 확인했습니다. Codex에서 프로젝트 신뢰와 /hooks의 "
                   "OnepLoom 항목을 확인해 주세요. 호스트 승인과 실제 AI 사용은 아직 확인하지 않았습니다.")
    if verify_host:
        completed = "기존 하네스 파일을 확인했습니다."
        if result["changes"]:
            completed = f"하네스 파일 {len(result['changes'])}개를 저장하고 확인했습니다."
        elif shared:
            completed = "팀 파일은 그대로 두고 이 사본을 준비했습니다."
        try:
            pending = host.check_installation(executable, root, settings, None, instructions=instructions)
            message = completed + "\nCodex에서 훅과 스킬을 찾았습니다."
            if pending:
                result["hook_review"] = pending
                message += f"\n대화에서 /hooks로 {', '.join(pending)}의 출처와 명령을 보고 신뢰 여부를 결정하세요."
            message += " 실제 이벤트 실행은 아직 확인하지 않았습니다."
        except Problem as error:
            return _installation_result(result, completed, applied.get("retained"), host_error=error)
    if scope["request"].get("explainers"):
        message += (" 설명 스킬을 준비했습니다. Codex에서 $oneploom-explain 뒤에 주제와 독자를 알려 주세요. "
                    "WIKI 문서는 요청할 때만 작성합니다.")
    if not scope["request"].get("extension") and interactive and not args.apply:
        from .git import offer
        try:
            selection, _ = offer(root, stream, output)
            message += "\n" + selection["message"]
        except Problem as error:
            # 선택 기능 하나가 기본 하네스의 적용과 대화 시작을 무효화하지 않는다.
            result["git"] = {"status": "incomplete", "reason": error.reason}
            message += f" Git 자동화는 미완료입니다. {error} oneploom git on으로 다시 확인하세요."
    return _installation_result(result, message, applied.get("retained"))


def ensure_harness(root, stream, output, *, codex_path=None, arguments=()):
    options = Namespace(input=None, json=False, preview=False, prepare=False, apply=False, codex=codex_path, forwarded=arguments)
    result, code = run(root, options, stream, output, connected=True)
    if result.get("stage") == "catalog":
        code = 0
    show(output, "", result["message"])
    if code:
        print(file=output)
    return code
