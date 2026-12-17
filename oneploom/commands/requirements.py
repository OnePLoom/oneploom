"""현재 자료를 대조하고 요구사항 단독 또는 선택 범위의 연속 분석을 조정한다."""

from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import sys
from tempfile import TemporaryDirectory

from ..codex import analysis
from ..codex.discovery import CodexInstallation, discover_codex
from ..codex.model_context import ModelContext
from ..codex.models import read_model_catalog, select_model
from ..codex.options import RuntimeOptions
from ..errors import Problem
from ..installation.wiki_edits import document_history
from ..platforms.windows.files import protected_root
from ..platforms.windows.ownership import analysis_ownership
from ..projects.loading import load_connection
from ..wiki import batches, commit_notes, details
from ..wiki.analysis_store import AnalysisRecord, AnalysisStore, Chat, ChatSettings, DocumentAnalysis, document_revision
from ..wiki.changes import Changes
from ..wiki.feedback import Decision, review_changed
from ..wiki.history import MAX_HISTORY_LIMIT
from ..wiki.inspection import Inspection, recheck_inputs
from ..wiki.requirements import Materials, SourceRole, record, review
from ..wiki.resumption import ReviewScope, check_answers, open_items
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceInventory
from . import document_analysis, feedback, part_analysis
from .prompts import confirm
from .reconstruction_plan import print_model, print_plan


@dataclass(frozen=True)
class AnalysisSession:
    installation: CodexInstallation
    options: RuntimeOptions
    context: ModelContext | None
    store: AnalysisStore
    chat: Chat | None


@dataclass(frozen=True)
class Inputs:
    inventory: SourceInventory
    checks: Inspection
    choices: Choices | None
    materials: Materials
    applied_documents: int = 0
    changes: Changes | None = None

    @property
    def detail_sources(self):
        return self.changes.sources(self.materials.sources) if self.changes else self.materials.sources

    def source_reference(self, store, plan):
        # 로컬 열람은 현재 모델 목록과 무관하다. 원문과 제외, 문서별 선택은 그대로 대조한다.
        inventory = self.inventory
        selected = [store.db_id, store.project_id, store.revision, inventory.project_identity,
                    inventory.wiki_identity, inventory.includes, inventory.excludes, inventory.wiki_excludes,
                    plan["targets"]["features"], plan["targets"]["documents"], self.materials.sources]
        if self.changes:
            selected.extend((self.changes.summary(), self.changes.parts))
        return sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def check_current(self, root, connection, features):
        if load_connection(root) != connection:
            raise _changed()
        wiki = connection.wiki_root
        with protected_root(root), protected_root(wiki):
            recheck_inputs(root, wiki, self.inventory, self.checks.files)
            if self.choices and document_choices(wiki, self.inventory, features or ()) != self.choices:
                raise _changed()


def _changed():
    return Problem("analysis_changed", "확인한 분석 조건이 변경됐습니다. 현재 범위와 Codex 선택을 다시 확인하세요. "
                   "다른 조건에 이전 동의나 결과를 적용하지 않습니다.", 3)


_SECURITY_REVIEW = ("공유 전 인증·권한·개인정보 관련 요구와 민감 정보 포함 여부를 반드시 검토하세요. "
                    "자동 검사로 모든 민감 정보를 찾을 수는 없습니다.")

_HOOK_REVIEW = ("아래 시작 훅은 일반 대화에서 그대로 실행되며 별도 분석에서는 실행되지 않습니다. "
                "모두 일반 대화용 알림인지 /hooks에서 확인하세요. 보안 검사나 필수 지침이 있거나 "
                "역할을 모르면 취소하고 담당자에게 확인하세요.")


def confirm_transfer(policy, question):
    if policy.chat_hooks:
        print(_HOOK_REVIEW)
        for label in policy.chat_hooks:
            print(f"  {label}")
        question = "모두 일반 대화용 알림임을 확인하고 표시한 자료를 전송할까요?"
    _, approved = confirm(sys.stdin, sys.stdout, question, default=False)
    return approved


def _consent(plan, policy, materials, ref):
    return {**plan, "stage": "analysis_consent", "status": "needs_input", "required": "analysis_consent",
            "message": "요구사항 후보를 위한 별도 Codex 분석 1회입니다. 전송 전 범위와 공통 지침을 확인하세요.",
            "analysis_ref": ref, "common_instructions": policy.instructions,
            "sources": list(materials.source_ranges()),
            "source_bytes": materials.size, "omitted_guidance": len(materials.omitted),
            "conditions": "표시한 원문을 현재 공급자에 보내며 Codex 공통 지침은 작성 방식에만 사용합니다. "
                          "별도 읽기 전용 위치에서 추가 파일 조회와 위임을 제한합니다. "
                          "후보와 사용량은 로컬 상태 DB에 남깁니다. WIKI는 수정하지 않습니다. "
                          "설정은 지정된 배포 대상 또는 운영 후보를 우선 대조합니다. 실제 적용이 불명확하면 미확인으로 남깁니다. "
                          "외부 AI에 제공할 수 있는 자료인지 확인하고, 민감한 파일은 --exclude로 제외하세요. "
                          + _SECURITY_REVIEW}


def display_consent(result):
    print_plan(result)
    if result.get("mode") == "documents":
        limit = result["targets"]["max_documents"]
        print("이번 상세 문서 착수: " + (f"최대 {limit}개" if limit else "필요한 문서 전체"))
        for doc in result["targets"]["documents"]:
            print(f"  {doc['path']}")
    print("함께 적용할 공통 지침: " + (", ".join(result["common_instructions"]) or "별도 사용자 지침 없음"))
    print(f"현재 본문: {result['source_bytes']:,} bytes · 제외한 지침/서식 등 {result['omitted_guidance']}개")
    for source in result["sources"]:
        print(f"  {source['root']}/{source['path']} · {source['first']}~{source['last']}줄")
    print(result["notice"])


# 터미널 요약에서 보여 주는 보조 항목 수다. 전체 기록은 --review에서 유지한다.
PREVIEW_LIMIT = 3

_SOURCE_LABELS = {SourceRole.VERIFICATION: "검사 근거", SourceRole.CONTEXT: "참고 자료",
                  SourceRole.VERIFICATION_GAP: "검증 미확인",
                  SourceRole.UNRESOLVED: "미해결 조건", SourceRole.OUTSIDE_SCOPE: "범위 밖"}


def print_source_checks(checks):
    for check in checks:
        source = check["evidence"]
        related = ", ".join(str(number) for number in check["related"])
        print(f"  [{_SOURCE_LABELS[check['role']]} · 항목 {related}] {check['reason']} "
              f"({source['root']}/{source['path']}:{source['line']})")


def print_uncited(sources):
    print("빠진 조건이 있는지 대조할 구간입니다. 인용 여부만으로 요구의 누락을 판정할 수 없습니다.")
    for source in sources:
        print(f"  {source['root']}/{source['path']}:{source['first']}~{source['last']}")


def print_review(result):
    print_model(result["analysis"])
    print(result["security_review"])
    entry = result["record"]
    label = f" · 기록 {entry['recheck_of']}의 추가 검토" if entry["recheck_of"] else ""
    print(f"요구사항 기록 {entry['id']}{label}")
    if result.get("applied_documents"):
        print(f"저장한 문서 {result['applied_documents']}개를 대조했습니다. 인용은 저장 전 원문 기준입니다.")
    summary = result["review"]
    uncited = summary["uncited_sources"]
    print(f"원래 분석 · 충돌 {summary['conflicts']}건 · 미확인 {summary['unknowns']}건 · "
          f"인용되지 않은 구간 {len(uncited)}/{summary['source_count']}개")
    feedback.print_draft(result["items"], result["feedback"])
    print_source_checks(check for check in summary["source_checks"]
                        if check["role"] not in (SourceRole.UNRESOLVED, SourceRole.OUTSIDE_SCOPE))
    feedback.print_questions(summary.get("questions", ()), summary["source_checks"])
    draft = result["feedback"]["draft"]
    waiting = set(draft["pending"] + draft["deferred"])
    answered = {q["item"] for q in summary.get("questions", ()) if q["answer"] is not None}
    if needs_decision := waiting.intersection(answered):
        number = min(needs_decision)
        print(f"세부 답변과 기본 요구는 별도입니다. {number}번은 기본 요구를 확인하거나 "
              f"정정 {number} <현재 기준>으로 입력하세요.")
    if uncited:
        if not (draft["pending"] or draft["deferred"] or summary["unresolved_items"]):
            print("미답변은 없지만 원래 분석에서 아래 구간을 인용하지 않았습니다.")
        print_uncited(uncited)
    usage = result["usage"] or {}
    print(f"후보 생성 시 입력 {usage.get('input_tokens', '미확인')} · 출력 {usage.get('output_tokens', '미확인')} 토큰")
    if result["saved_scope"]:
        print(f"기존 답 수정과 빠진 요구 추가  oneploom reconstruct --review {entry['id']} --edit")
    else:
        print(f"저장한 범위가 없습니다. 처음 지정한 --scope와 제외·기능·문서 조건으로 --review {entry['id']} --edit를 사용하세요.")
    if result["saved_scope"] and set(draft["from_candidate"] + draft["from_user"]).difference(summary["unresolved_items"]):
        print(f"요구사항 생성·보강안 확인  oneploom reconstruct --draft {entry['id']}")
    if result["can_resume"]:
        print(f"터미널에서 남은 질문에 답하는 명령  oneploom reconstruct --resume {entry['id']}")
        print("Codex에서는 $oneploom-reconstruct --resume 뒤에 질문 주제와 답을 적으세요. "
              f"이 기록만 지정하려면 --resume {entry['id']} 뒤에 적으세요.")
    if uncited:
        print(f"누락이나 오판을 다시 분석하려면 같은 범위에 --requirements --recheck {entry['id']} 옵션을 쓰세요. "
              "새 후보 분석에는 토큰이 듭니다.")
    if "details" in result:
        document_analysis.display(result)
        changes = result.get("changes")
        if changes:
            print(changes["scope"])
            print(f"상세 자료에 포함한 코드 변경분 · 커밋 {len(changes['commits'])}개 · 설명 원문 제외")
            if changes.get("action"):
                print(changes["action"])
            for extra in result["details"].get("note_results", ()):
                print(f"선택한 설명에서 확인한 변경 이유 후보 {extra['count']}건")
            if result["details"].get("note_pending"):
                print("설명 보강의 응답이 미확인입니다. 사용량 확인 후 같은 선택을 다시 보내려면 --retry를 추가하세요.")
            if changes["commits"] and commit_notes.target_rows(result["details"]["coverage"]) and not result["details"]["remaining"]:
                print(f"변경 이유 보강은 선택 사항입니다. 로컬 터미널에서 oneploom reconstruct --resume {entry['id']} --commit-notes")
    else:
        print("상세 복원과 WIKI 저장은 진행하지 않았습니다.")

    outside = [check for check in summary["source_checks"] if check["role"] == SourceRole.OUTSIDE_SCOPE]
    if outside:
        print(f"\n관련 기능 중 이번에 복원하지 않은 부분 {len(outside)}건 · 답변은 필요하지 않습니다.")
        shown = outside if result["reused"] or not result["saved_scope"] else outside[:PREVIEW_LIMIT]
        print_source_checks(shown)
        if len(shown) < len(outside):
            print(f"전체 연결 확인 · oneploom reconstruct --review {entry['id']}")
        print("해당 기능까지 복원하려면 필요한 경로를 --scope로 직접 지정하세요.")


def _review_status(summary, opinions):
    unresolved = set(summary["unresolved_items"]).difference(opinions["draft"]["deferred"])
    if unresolved or summary["uncited_sources"] or opinions["counts"][Decision.PENDING]:
        return "needs_review"
    return "deferred" if opinions["counts"][Decision.DEFERRED] else "reviewed"


def _review_progress(summary, feedback, opinions, scope):
    questions = feedback.questions(summary["source_checks"])
    if questions:
        remaining = {q["item"] for q in questions if q["answer"] is None}
        summary = {**summary, "questions": questions, "unresolved_items": sorted(remaining)}
    return {"review": summary, "feedback": opinions, "review_ref": feedback.reference,
            "status": _review_status(summary, opinions),
            "saved_scope": scope is not None, "can_resume": scope is not None and bool(open_items(feedback))}


def _rejected_candidate(error, usage, *, progress=None):
    counts = usage or {}
    tokens = [counts.get(key) for key in ("input_tokens", "output_tokens")]
    inputs, outputs = [value if value is not None else "미확인" for value in tokens]
    result = {"operation": "wiki.reconstruct", "stage": "analysis_rejected", "status": "needs_input",
              "reason": error.reason, "usage": usage}
    if progress:
        result["progress"] = progress.summary()
        action = (f"검사를 통과한 {progress.received}/{progress.total}개 묶음은 보관했습니다. "
                  "실패한 묶음만 다시 보내려면")
    else:
        action = "후보를 저장하지 않았습니다. 다시 분석하려면"
    result["message"] = (f"{error} 이번 실행은 입력 {inputs} · 출력 {outputs} 토큰입니다. "
                         f"자동 재전송하지 않았습니다. 같은 범위로 --review에서 기록을 확인하세요. {action} "
                         "원래 복원 명령에 --retry를 붙이세요. 추가 비용이 듭니다.")
    return result, error.code


def _result(saved, materials, choice, entry, *, reused, groups):
    candidate = {"items": saved["items"], "source_checks": saved["source_checks"]}
    items, checks = review(candidate, materials.sources, stored=True)
    summary = materials.review_summary(candidate, checks, groups=groups)
    opinions = saved["feedback"].summary(items)
    return {"operation": "wiki.reconstruct", "stage": "requirements", "security_review": _SECURITY_REVIEW,
            "analysis": choice, **_review_progress(summary, saved["feedback"], opinions, saved["scope"]),
            "analysis_ref": entry.input_ref, "record": entry.summary(), "items": items, "usage": saved["usage"],
            "reused": reused,
            "message": ("동일 입력의 후보를 다시 열었습니다. 추가 분석은 없었습니다." if reused
                        else "요구사항 후보의 인용 위치를 확인했습니다. 내용은 검토가 필요합니다.")}, 0


def _chat_notice(request, chat, *, continuing, temporary):
    if not chat:
        return request
    if "previous_attempts" in request:
        request["chat_consent"] = "이번 재전송 한 번에만 동의합니다. 대화의 복원 설정과 기존 동의 범위는 바뀌지 않습니다."
        request["model_scope"] = "once"
        return request
    if continuing:
        request.update(stage="analysis_ready", status="ready", required="continue_analysis",
                       message=request["message"] + " 같은 대화에서 직접 요청한 범위와 모델을 알리고 이번 분석 번호로 진행하세요.")
    else:
        request["chat_consent"] = (
            ("동의하면 같은 대화에서 직접 요청한 다음 범위도 필요한 문서까지 여러 번 분석할 수 있습니다. "
             if request.get("mode") == "documents" else
             "동의하면 같은 대화에서 다음에 직접 요청한 요구사항 분석도 해당 원문을 보내 토큰을 사용합니다. ")
            + "모델과 강도에 따라 품질과 사용량이 달라집니다. WIKI 저장은 따로 검토합니다.")
        request["model_help"] = (
            "이 채팅에 ‘복원 모델 목록 보여줘’라고 입력하세요. 예를 들어 목록에서 2번을 골랐다면 "
            "‘이번 복원만 2번으로 해줘’ 또는 ‘앞으로 이 대화에서는 2번으로 복원해줘’처럼 요청하세요. "
            "원래 설정으로 돌아가려면 ‘복원 모델을 Codex 설정에 다시 맞춰줘’라고 입력하세요.")
    request["model_scope"] = "once" if temporary else "thread"
    return request


def _confirmed_at_terminal(request, args, session, connection, directory, policy):
    print(request["message"])
    display_consent(request)
    if not confirm_transfer(policy, "이 범위로 원문을 보내 분석할까요?"):
        raise Problem("user_cancelled", "분석을 취소했습니다. 원문 전송과 WIKI 변경은 없었습니다.", 4)
    check_environment(args, session, connection, directory, policy, request["analysis"])


def check_environment(args, session, connection, directory, policy, choice):
    current = discover_codex(explicit_path=args.codex, saved_path=connection.codex_path)
    if current != session.installation:
        raise _changed()
    root, options = session.store.root, session.options
    catalog = read_model_catalog(current, root, options, defaults=True, chat=args.chat)
    model = select_model(catalog, choice["model_id"], choice["effort"])
    if (model.model != choice["model"] or catalog.authentication != choice["authentication"]
            or catalog.context != session.context
            or analysis.inspect_policy(current, options, root, connection.wiki_root, directory, choice["model"]) != policy):
        raise _changed()


def _select_records(records, number):
    matches = records if number is None else [entry for entry in records if entry.id == number]
    if not matches:
        raise Problem("review_not_found", "현재 연결과 원문에 일치하는 기록이 없습니다. 처음 사용한 --scope, "
                      "--exclude, 기능과 문서 선택을 확인하세요. 새 분석은 시작하지 않았습니다.", 3)
    return matches


def _review_documents(result, inputs, goals, saved, entry, steps):
    if steps or entry.documents_requested:
        work = document_analysis.Work(goals, inputs.detail_sources, saved, entry, steps)
        result["details"] = work.summary(result)


def reopen(connection, args, plan, inputs, store, *, pending=None):
    """현재 연결과 원문에 일치하는 기록만 로컬에서 검토한다. 실행기나 계정 조회는 하지 않는다."""
    source_ref = inputs.source_reference(store, plan)
    if pending and pending.record.source_ref != source_ref:
        raise Problem("resume_source_changed", "원문 또는 문서 선택이 달라졌습니다. 이전 의견은 유지했습니다. "
                      "변경한 범위를 확인한 뒤 현재 자료의 요구사항을 검토하세요.", 3)
    matches = _select_records(store.records(source_ref), args.review_id)
    if len(matches) > 1 or not matches[0].received:
        inputs.check_current(store.root, connection, args.feature)
        multiple = len(matches) > 1
        message = ("같은 범위의 기록이 여러 개입니다. --review 뒤에 원하는 기록 번호를 붙이세요." if multiple else
                   "응답을 확인하지 못했습니다. 이전 작업이 끝났는지, 사용량이 발생했는지 확인하세요. "
                   "재전송하려면 원래 복원 명령에 --retry를 추가하세요.")
        if pending and not multiple:
            if pending.record != matches[0]:
                raise review_changed()
            mode = "상세 복원" if pending.full else "요구사항 분석"
            progress = store.progress(pending.record.id)
            if progress and not progress.pending:
                message = (f"{progress.received}/{progress.total}개 묶음을 확인했습니다. "
                           "원래 명령으로 다음 묶음부터 이어가세요. --retry는 빼세요.")
            return {"operation": "wiki.reconstruct", "stage": "reviews", "status": "needs_input",
                    "required": "check_previous_attempt" if not progress or progress.pending else "continue_analysis",
                    "progress": progress.summary() if progress else None, "message": f"{mode} · {message}",
                    "records": [pending.record.summary()], "scope": list(pending.scope.includes),
                    "features": list(pending.scope.features), "documents": list(pending.scope.documents),
                    "excludes": list(pending.scope.excludes), "wiki_excludes": list(pending.scope.wiki_excludes),
                    "max_documents": pending.scope.max_documents, "history": pending.scope.change_limit}, 3
        return {"operation": "wiki.reconstruct", "stage": "reviews", "status": "needs_input",
                "required": "review_id" if multiple else "check_previous_attempt",
                "records": [entry.summary() for entry in matches], "message": message}, 3

    entry = matches[0]
    saved = store.load(entry)
    if pending and (pending.record != entry or pending.scope != saved["scope"]
                    or pending.reference != saved["feedback"].reference):
        raise review_changed()
    inputs.check_current(store.root, connection, args.feature)
    choice = {"model_id": entry.model_id, "name": entry.name, "effort": entry.effort,
              "source": "분석 당시 기록", "quality": "not_verified"}
    result, code = _result(saved, inputs.materials, choice, entry, reused=True,
                           groups=batches.partition(inputs.materials.sources))
    if inputs.applied_documents:
        result["applied_documents"] = inputs.applied_documents
        result["citation_basis"] = "before_application"
    result["message"] = ("같은 원문의 기존 후보입니다. 모델은 분석 당시 기록입니다. "
                         "현재 모델 목록을 조회하거나 원문을 다시 보내지 않았습니다.")
    goals = details.targets(inputs.materials.sources, plan["targets"]["features"], bool(args.document))
    if not args.draft and (args.edit or args.input):
        before = saved["feedback"]
        if args.edit:
            if args.resume:
                print(f"요구사항 기록 {entry.id} · 전체 검토는 oneploom reconstruct --review {entry.id}")
                if inputs.applied_documents:
                    print("인용은 첫 저장 전 원문 기준입니다.")
            else:
                # 입력 전에 상세 문서에서 드러난 모순도 보인다. 저장 뒤에는 새 의견으로 다시 대조한다.
                _review_documents(result, inputs, goals, saved, entry, store.documents(entry))
                print_review(result)
            after = feedback.edit(sys.stdin, before, result["items"], checks=result["review"]["source_checks"],
                                  resuming=bool(args.resume))
        else:
            after = feedback.read_response(sys.stdin, before, result["items"], resuming=bool(args.resume))
        if args.resume:
            check_answers(before, after)
        inputs.check_current(store.root, connection, args.feature)
        if after != before:
            store.save_feedback(entry, before, after)
        current = store.load(entry)["feedback"]
        inputs.check_current(store.root, connection, args.feature)
        if current != after:
            raise review_changed()
        opinions = current.summary(result["items"])
        result.update(_review_progress(result["review"], current, opinions, saved["scope"]),
                      message=("검토 의견을 로컬에 저장했습니다. 원래 후보와 WIKI는 그대로입니다."
                               if after != before else "검토 의견에 변경이 없습니다."))
    steps = store.documents(entry)
    _review_documents(result, inputs, goals, saved, entry, steps)
    if "details" in result and result["details"]["unconfirmed"]:
        _part_status(result, store.progress(entry.id))
    if "details" in result and args.draft:
        result["document_batch"] = document_revision(
            (step.unit, step.input_ref, step.attempts, step.result_digest) for step in steps.values())
    return result, code


def _input_reference(source_ref, choice, policy, schema, prompt, context, parent):
    # 표시명과 후속 문서 착수량이 달라져도 같은 분석이다.
    values = [source_ref, [choice[key] for key in ("model_id", "model", "effort", "authentication")],
              context.account_key if context else None, policy.fingerprint, schema, sha256(prompt).hexdigest()]
    if parent:
        values.append([parent.id, parent.input_ref])
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class _Consent:
    ref: str
    continuing: bool
    settings: ChatSettings | None
    retry: AnalysisRecord | DocumentAnalysis | None


def _authorization(ref, chat, args, policy, records, retry, *, split=False):
    if args.full:
        # 현재 추적 파일이 없어도 다음 요청까지 적용할 수 있는 동의의 범위가 다르다.
        ref = sha256(f"changes/{args.change_limit}/{ref}".encode()).hexdigest()
    if args.retry:
        if retry is None:
            raise Problem("retry_unavailable", "현재 조건에 맞는 응답 미확인 기록이 없습니다. "
                          "같은 범위에 --review를 사용하세요. 재전송하지 않았습니다.", 3)
        # 직전 시도에 대한 동의는 재전송에 사용할 수 없다.
        ref = sha256(f"retry/{retry.input_ref}/{retry.attempts}/{ref}".encode()).hexdigest()
    if chat:
        ref = sha256(f"{chat.key}/{bool(args.model_id)}/{ref}".encode()).hexdigest()
    environment = policy.environment or policy.fingerprint

    def with_history(limit):
        return sha256(f"documents-with-changes/{limit}/{environment}".encode()).hexdigest()

    # 현재 자료만 허용한 대화에서 이력까지 전송하려면 범위를 다시 확인한다.
    current_only = sha256(f"documents/{environment}".encode()).hexdigest()
    split_policy = sha256(f"split/{environment}".encode()).hexdigest()
    approved = split_policy if split else environment
    if args.full:
        approved = with_history(args.change_limit) if args.change_limit else current_only
    if chat and (chat.settings.approved_policy == with_history(MAX_HISTORY_LIMIT)
                 or not args.full and chat.settings.approved_policy in (current_only, split_policy)):
        approved = chat.settings.approved_policy
    continuing = bool(chat and chat.settings.approved_policy == approved
                      and not args.retry and all(entry.received for entry in records))
    supplied = args.approve_analysis or args.continue_analysis
    if supplied and (supplied != ref or (args.continue_analysis and not continuing)):
        raise _changed()
    if args.approve_analysis and bool(policy.chat_hooks) != args.confirm_chat_hooks:
        if not policy.chat_hooks:
            raise _changed()
        raise Problem("chat_hooks_unconfirmed", "표시한 시작 훅이 일반 대화용 알림인지 확인되지 않아 전송하지 않았습니다. "
                      "승인 옵션을 빼고 같은 요청에서 훅과 전송 범위를 함께 확인하세요.", 3)
    settings = replace(chat.settings, approved_policy=approved) if chat and not args.retry else None
    return _Consent(ref, continuing, settings, retry)


def _permission(consent, args, plan, inputs, session, connection, directory, policy, *, previous, groups=None, progress=None):
    chat = session.chat
    if not (args.approve_analysis or args.continue_analysis):
        request = _consent(plan, policy, inputs.materials, consent.ref)
        if args.recheck:
            request.update(recheck_of=args.recheck,
                           message=f"기록 {args.recheck}의 누락과 오판을 살피는 추가 검토입니다. "
                                   "같은 범위의 원문을 한 번 분석합니다. 이전 답변과 검토 의견은 전송하지 않습니다. "
                                   "기존 후보와 별도로 저장하고 자동 채택하지 않습니다.")
        if args.full:
            request.update(mode="documents",
                           message="요구사항을 먼저 대조하고, 선택 범위에서 필요한 상세 문서 후보까지 분석합니다.")
            if args.change_limit:
                request["conditions"] += (" 상세 분석에는 선택한 추적 코드의 Git 변경 전후 줄이 포함될 수 있습니다. "
                                          "커밋 제목·본문은 보내지 않습니다. 현재 자료만 쓰려면 --no-history를 사용하세요.")
            request["conditions"] += (" 이 범위 안에서 문서 선별과 문서별 분석으로 원문 일부가 여러 번 전송될 수 있습니다. "
                                      "추가 전송마다 토큰이 들며 문서 수는 호출 수나 토큰 한도가 아닙니다. "
                                      "요구사항만 분석하려면 --requirements를 사용하세요.")
        if groups:
            request["parts"] = len(groups)
            request["message"] = f"요구사항을 {len(groups)}개 묶음으로 나눠 검토합니다." + (
                " 이어서 필요한 상세 문서를 분석합니다." if args.full else "")
            request["conditions"] += (" 같은 범위에서 순서대로 여러 번 전송하며 각 요청에 토큰이 듭니다. "
                                      "한도에 걸릴 수 있습니다. 도중에 멈추려면 --resume 기록번호 --pause를 사용하세요.")
        if progress:
            request["progress"] = progress.summary()
            request["message"] += f" 이전에 확인한 {progress.received}/{progress.total}개 묶음을 재사용합니다."
        if inputs.applied_documents:
            request["continuation"] = {"record": previous.id, "applied_documents": inputs.applied_documents}
            request["message"] = (f"기록 {previous.id}에서 저장한 문서 {inputs.applied_documents}개를 확인했습니다. "
                                  "이전 결과를 재사용하고 남은 문서만 분석합니다.")
        if args.retry:
            request.update(previous_attempts=consent.retry.attempts,
                           message="이전 응답이 확인되지 않았습니다. 기존 요청으로 토큰이 사용됐을 수 있습니다. "
                                   "이전 작업 종료와 사용량을 확인한 뒤 추가 비용이 드는 재전송 1회를 선택하세요.")
        if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
            notice = _chat_notice(request, chat, continuing=consent.continuing, temporary=bool(args.model_id))
            if policy.chat_hooks and not consent.continuing:
                notice.update(chat_hooks=policy.chat_hooks, hook_review=_HOOK_REVIEW,
                              message=notice["message"] + " 전송 동의와 함께 시작 훅의 역할을 확인하세요.",
                              hook_confirmation="일반 대화용 알림임을 확인하고 전송에 동의한 경우에만 "
                                                "--approve-analysis REF에 --confirm-chat-hooks를 함께 지정하세요.")
            return (notice, 0 if consent.continuing else 3), None
        _confirmed_at_terminal(request, args, session, connection, directory, policy)

    if not chat or args.retry:
        return None, chat.settings if chat else None
    choice = plan["analysis"]
    settings = consent.settings if args.model_id else ChatSettings(
        choice["model_id"], choice["model"], choice["effort"], consent.settings.approved_policy)
    return None, settings


def _part_status(result, progress):
    if progress is None:
        return
    summary = result["details"]
    summary["progress"] = progress.summary()
    if not progress.pending:
        summary["unconfirmed"] = []
        summary["action"] = (f"{progress.received}/{progress.total}개 묶음을 확인했습니다. "
                             "원래 명령으로 나머지를 이어가세요. --retry는 빼세요.")


def _sender(args, session, connection, inputs, policy, choice, calls):
    def send(schema, body):
        with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
            directory = Path(folder).resolve(strict=True)
            check_environment(args, session, connection, directory, policy, choice)
            inputs.check_current(session.store.root, connection, args.feature)
            # 실행 중 새로 보낸 요청만 센다. 응답이 없으면 사용량을 추정하지 않는다.
            calls.append(None)
            result, usage = analysis.analyze(session.installation, session.options, directory, choice, schema, body)
            calls[-1] = usage
            return result, usage
    return send


def _run_documents(work, connection, args, inputs, session, policy, settings, result):
    root = session.store.root
    choice = result["analysis"]

    def send(request, reserve):
        if request.groups:
            step = reserve()
            candidate, usage = part_analysis.run(
                session.store, work.entry, request.groups,
                _sender(args, session, connection, inputs, policy, choice, work.calls),
                retry=args.retry, work=work, job=request.job)
            return step, candidate, usage
        with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
            directory = Path(folder).resolve(strict=True)
            check_environment(args, session, connection, directory, policy, choice)
            inputs.check_current(root, connection, args.feature)
            step = reserve()
            work.calls.append(None)
            candidate, usage = analysis.analyze(session.installation, session.options, directory, choice,
                                                request.schema, request.prompt)
            work.calls[-1] = usage
            return step, candidate, usage

    code = 0
    try:
        work.run(session.store, session, settings, send, retry=args.retry, limit=args.max_documents)
    except Problem as error:
        # 이미 완료한 다른 후보는 지우지 않는다. 실제 전송 여부를 모르면 재사용도 재전송도 하지 않는다.
        work.steps = session.store.documents(work.entry, required=True)
        result.update(reason=error.reason, message=str(error), status="needs_input")
        code = error.code
    else:
        result["message"] = "요구사항과 상세 문서 후보를 확인했습니다. WIKI는 수정하지 않았습니다."
    inputs.check_current(root, connection, args.feature)
    result["details"] = work.summary(result)
    if result["details"]["unconfirmed"]:
        _part_status(result, session.store.progress(work.entry.id))
    if result["details"]["remaining"] and not code:
        result["message"] = "이번 분석 결과를 보관했습니다. 남은 문서가 있습니다. WIKI는 수정하지 않았습니다."
    return result, code


def _after_application(inputs, plan, session, args, policy, wiki):
    """자체 반영을 새 분석 입력으로 되먹이지 않는다. 새 정책과 원문·실행 조건이 바뀐 경우는 제외한다."""
    store, choice = session.store, plan["analysis"]
    entry = store.latest_batch(ReviewScope.capture(store, inputs.inventory, args), choice)
    if entry is None:
        return None
    saved = store.load(entry)
    history, _ = document_history(store, entry)
    if not history:
        return None
    if any(doc.registrations for doc in history.values()):
        with protected_root(wiki):
            choices = inputs.choices or document_choices(wiki, inputs.inventory, ())
        bindings = {PureWindowsPath(d.path): {(ref.scope, ref.role, ref.section, ref.context) for ref in d.references}
                    for d in choices.documents}
        if any(doc.registrations and doc.registrations != bindings.get(path) for path, doc in history.items()):
            return None
    for doc in history.values():
        for key, fingerprint in doc.answers.items():
            if not key.isdecimal() or not 1 <= int(key) <= len(saved["items"]):
                return None
            index = int(key) - 1
            answer = saved["feedback"].answers[index]
            if (answer.decision != Decision.CONFIRMED or answer.conditions or answer.scheduled
                    or fingerprint != sha256(saved["items"][index]["statement"].encode()).hexdigest()):
                return None
    materials = inputs.materials.before_additions(inputs.checks, inputs.choices, history)
    if materials is None:
        return None
    original = replace(inputs, materials=materials, applied_documents=len(history))
    if original.source_reference(store, plan) != entry.source_ref:
        return None
    schema, prompt, groups = part_analysis.prepare(materials.sources)
    if _input_reference(entry.source_ref, choice, policy, schema, prompt, session.context, None) != entry.input_ref:
        return None
    return original, entry, groups


def run(connection, args, plan, inputs, session):
    store, chat = session.store, session.chat
    root, installation, options = store.root, session.installation, session.options
    source_ref = inputs.source_reference(store, plan)
    records = store.records(source_ref)
    parent = prior = None
    materials = inputs.materials
    if args.recheck is not None:
        parent, = _select_records(records, args.recheck)
        prior = store.load(parent)
        review({key: prior[key] for key in ("items", "source_checks")}, materials.sources, stored=True)
    schema, prompt, groups = part_analysis.prepare(materials.sources, prior=prior)
    with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
        directory = Path(folder).resolve(strict=True)
        choice = plan["analysis"]
        policy = analysis.inspect_policy(installation, options, root, connection.wiki_root, directory, choice["model"])
        ref = _input_reference(source_ref, choice, policy, schema, prompt, session.context, parent)
        previous = next((row for row in records if row.input_ref == ref), None)
        if args.full and not previous:
            batch = _after_application(inputs, plan, session, args, policy, connection.wiki_root)
            if batch:
                inputs, previous, groups = batch
                materials, source_ref = inputs.materials, previous.source_ref
                # 저장 전에 받은 다음 묶음 동의는 변경된 현재 범위에 사용할 수 없다.
                ref = sha256(f"{previous.input_ref}/{ref}".encode()).hexdigest()
                records = store.records(source_ref)
        goals = details.targets(materials.sources, plan["targets"]["features"], bool(args.document)) if args.full else []
        steps = store.documents(previous, required=True) if args.full else {}
        pending = next((step for step in steps.values() if step.unit <= len(goals) and not step.result), None)
        reuse = previous is not None and previous.received
        approval_ref = document_analysis.authorization(ref, goals, steps, args.max_documents) if args.full else ref
        progress = store.progress(previous.id) if previous and (pending or not reuse) else None
        resume_parts = progress and not progress.pending
        if progress:
            approval_ref = sha256(f"{approval_ref}/{progress}".encode()).hexdigest()
        retry = None if resume_parts else pending if reuse else previous
        consent = _authorization(approval_ref, chat, args, policy, records, retry, split=bool(groups))
        if reuse:
            saved = store.load(previous)
            inputs.check_current(root, connection, args.feature)
            result, code = _result(saved, materials, choice, previous, reused=True, groups=groups)
            if inputs.applied_documents:
                result.update(applied_documents=inputs.applied_documents, citation_basis="before_application")
            if args.full:
                work = document_analysis.Work(goals, inputs.detail_sources, saved, previous, steps)
                result["details"] = work.summary(result)
                _part_status(result, progress)
            if not args.retry:
                if pending and not resume_parts:
                    result.update(required="check_previous_attempt", status="needs_input",
                                  message=result["details"]["action"])
                    return result, 3
                if not args.full or not work.remaining():
                    return result, code
        elif previous and not args.retry and not resume_parts:
            store.load(previous)

        notice, settings = _permission(consent, args, plan, inputs, session, connection, directory, policy,
                                       previous=previous, groups=groups, progress=progress)
        if notice:
            return notice
        with analysis_ownership(source_ref):
            inputs.check_current(root, connection, args.feature)
            if not reuse:
                scope = ReviewScope.capture(store, inputs.inventory, args)
                entry = store.reserve(ref, source_ref, choice, previous, scope=scope, full=bool(goals),
                                      parent=parent, chat=chat, settings=settings)
                calls = []
                if groups:
                    send = _sender(args, session, connection, inputs, policy, choice, calls)
                    try:
                        candidate, usage = part_analysis.run(
                            store, entry, groups, send, retry=args.retry, prior=prior)
                    except Problem as error:
                        if error.reason != "invalid_candidate":
                            raise
                        return _rejected_candidate(error, part_analysis.usage(calls), progress=store.progress(entry.id))
                else:
                    candidate, usage = analysis.analyze(installation, options, directory, choice, schema, prompt)
                    calls.append(usage)
                try:
                    review(candidate, materials.sources, stored=bool(groups))
                except Problem as error:
                    return _rejected_candidate(error, usage)
                saved = record(candidate, usage)
                if scope is not None:
                    saved["scope"] = scope
                entry = store.complete(entry, saved)
                inputs.check_current(root, connection, args.feature)
                saved = store.load(entry)
                result, code = _result(saved, materials, choice, entry, reused=False, groups=groups)
                if not args.full:
                    return result, code
                work = document_analysis.Work(goals, inputs.detail_sources, saved, entry, steps)
                work.calls.extend(calls)
                if args.retry:
                    result["details"] = work.summary(result)
                    return result, code
                if chat:
                    session = replace(session, chat=replace(chat, settings=settings))
            elif steps != store.documents(previous, required=True):
                raise _changed()
            return _run_documents(work, connection, args, inputs, session, policy, settings, result)
