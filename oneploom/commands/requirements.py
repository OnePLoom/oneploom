"""현재 자료를 대조하고 요구사항 단독 또는 선택 범위의 연속 분석을 조정한다."""

from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from functools import cached_property
from hashlib import sha256
import json
from pathlib import Path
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
from ..wiki import batches, commit_notes, completion, manuscript
from ..wiki.part_store import Part
from ..wiki.screening import suspect_text
from ..wiki.analysis_store import (AnalysisRecord, AnalysisStore, Chat, ChatSettings, DocumentAnalysis,
                                   PendingReview, document_revision)
from ..wiki.changes import Changes
from ..wiki.history import MAX_HISTORY_LIMIT
from ..wiki.inspection import Inspection, recheck_inputs
from ..wiki.requirements import Materials
from ..wiki.resumption import ReviewScope, review_changed
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceInventory
from . import document_drafts, publication
from .prompts import confirm
from .reconstruction_plan import print_plan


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
    changes: Changes | None = None
    published: tuple[dict, ...] = field(default=(), repr=False)

    @property
    def detail_sources(self):
        return self.changes.sources(self.materials.sources) if self.changes else self.materials.sources

    @cached_property
    def review_sources(self):
        """인용은 원문 번호로 대조하고 변경안과 링크에는 실제로 남는 구간을 사용한다."""
        if not self.published:
            return self.materials.sources
        sections = defaultdict(deque)
        for part in self.published:
            sections[part["path"]].append(part)
        current = []
        for source in self.materials.sources:
            path = source["path"]
            if source["root"] == "wiki" and path in sections:
                if not sections[path] or sections[path][0]["references"] != source["references"]:
                    raise _changed()
                source = {**sections[path].popleft(), "source": source["source"]}
            current.append(source)
        # 첫 승인 때 생긴 파일은 원래 분석 자료가 아니므로 인용 번호가 없다.
        for parts in sections.values():
            current.extend({**part, "source": 0} for part in parts)
        return current

    def decision_targets(self, scope):
        return commit_notes.targets(self.materials.sources, scope,
                                    allow_new=not self.choices or not self.choices.unavailable)

    def coverage(self, data, scope, full):
        facts = completion.coverage(data, self.materials.sources, self.review_sources, scope, full, self.changes)
        facts.update(publication.link_checks(data["pages"], self, scope, full))
        if withheld := self.checks.withheld:
            facts["withheld"] = withheld
        return facts

    def source_reference(self, store, plan):
        # 로컬 열람은 현재 모델 목록과 무관하다. 원문과 제외, 문서별 선택은 그대로 대조한다.
        inventory = self.inventory
        selected = [store.db_id, store.project_id, store.revision, inventory.project_identity,
                    inventory.wiki_identity, inventory.includes, inventory.excludes, inventory.wiki_excludes, inventory.head,
                    plan["targets"]["features"], plan["targets"]["documents"], self.materials.sources]
        if withheld := self.checks.withheld:
            selected.append(withheld)
        if self.changes:
            selected.extend((self.changes.summary(), self.changes.parts))
        return sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def before_publication(self, store, plan, entry, wiki):
        """승인한 저장만 달라졌는지 확인한다. 이전 원문은 대조와 로컬 조회에만 쓴다."""
        histories, _ = document_history(store, entry)
        if not histories:
            return None
        sources = self.checks.publication_sources(wiki, self.materials, self.choices, histories)
        if sources is None:
            return None
        materials, published = sources
        original = replace(self, materials=materials, published=published)
        if original.source_reference(store, plan) == entry.source_ref:
            return original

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
            "message": "Codex가 분석과 작성, 최종 대조를 순서대로 진행합니다. 전송 전 범위와 공통 지침을 확인하세요.",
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
        suffix = " · 미커밋" if source.get("uncommitted") else ""
        print(f"  {source['root']}/{source['path']} · {source['first']}~{source['last']}줄{suffix}")
    print(result["notice"])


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


def reopen(connection, args, plan, inputs, store, *, pending=None):
    """현재 연결과 원문에 일치하는 기록만 로컬에서 검토한다. 실행기나 계정 조회는 하지 않는다."""
    source_ref = inputs.source_reference(store, plan)
    if pending and pending.record.source_ref != source_ref:
        raise Problem("resume_source_changed", "원문이나 선택한 범위가 바뀌어 이전 승인을 적용하지 않았습니다. "
                      "기존 문서와 의견을 보존했습니다. 원래 범위로 새 복원을 요청하고 현재 원문과 "
                      "이전에 정한 조건을 대조한 뒤 변경안을 확인하세요.", 3)
    records = store.records(source_ref)
    if not pending and args.review_id is None:
        scope = ReviewScope.capture(store, inputs.inventory, args)
        match = store.latest_publication(ReviewScope(**scope), None) if scope else None
        if match and match[0] not in records:
            original = inputs.before_publication(store, plan, match[0], connection.wiki_root)
            if original:
                records.append(match[0])
                inputs = original
    matches = _select_records(records, args.review_id)
    if len(matches) > 1 or not matches[0].received:
        inputs.check_current(store.root, connection, args.feature)
        multiple = len(matches) > 1
        message = ("같은 범위의 기록이 여러 개입니다. --review 뒤에 원하는 기록 번호를 붙이세요." if multiple else
                   "응답을 확인하지 못했습니다. 이전 작업이 끝났는지, 사용량이 발생했는지 확인하세요. "
                   "재전송하려면 원래 복원 명령에 --retry를 추가하세요.")
        progress = store.progress(matches[0].id) if not multiple else None
        required = "review_id" if multiple else "check_previous_attempt"
        if progress and progress.blocked:
            required, message = "split_required", str(manuscript.split_required())
        elif progress and not progress.pending:
            required = "continue_analysis"
            message = (f"{progress.received}/{progress.total}단계를 확인했습니다. "
                       "원래 명령으로 다음 단계부터 이어가세요. --retry는 빼세요.")
        if pending and not multiple:
            if pending.record != matches[0]:
                raise review_changed()
            mode = "상세 복원" if pending.full else "요구사항 분석"
            return {"operation": "wiki.reconstruct", "stage": "reviews", "status": "needs_input",
                    "required": required,
                    "progress": progress.summary() if progress else None, "message": f"{mode} · {message}",
                    "records": [pending.record.summary()], "scope": list(pending.scope.includes),
                    "features": list(pending.scope.features), "documents": list(pending.scope.documents),
                    "excludes": list(pending.scope.excludes), "wiki_excludes": list(pending.scope.wiki_excludes),
                    "max_documents": pending.scope.max_documents, "history": pending.scope.change_limit}, 3
        return {"operation": "wiki.reconstruct", "stage": "reviews", "status": "needs_input",
                "required": required,
                "records": [entry.summary() for entry in matches], "message": message}, 3

    entry = matches[0]
    saved = store.load(entry)
    if pending and (pending.record != entry or pending.scope != saved["scope"]
                    or pending.reference != saved["feedback"].reference):
        raise review_changed()
    inputs.check_current(store.root, connection, args.feature)
    choice = {"model_id": entry.model_id, "name": entry.name, "effort": entry.effort,
              "source": "분석 당시 기록", "quality": "not_verified"}
    return read_edition(saved, entry, inputs, store, args, choice, connection)


def _input_reference(source_ref, choice, policy, schema, prompt, context, parent):
    # 표시명은 제외한다. 대상 문서 수와 역할별 지침은 요청 본문에 포함된다.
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
    environment = sha256(f"bounded-review/{policy.environment or policy.fingerprint}".encode()).hexdigest()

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
                                   "현재 코드와 WIKI를 다시 검토합니다. "
                                   "기존 후보와 별도로 저장하고 자동 채택하지 않습니다.")
            request["conditions"] += (" 승인해 WIKI에 저장한 문구는 현재 원문에 포함됩니다. "
                                      "저장 전 사본과 비공개 검토 의견은 보내지 않습니다.")
        if args.full:
            request.update(mode="documents",
                           message="요구사항을 먼저 대조하고, 선택 범위에서 필요한 상세 문서 후보까지 분석합니다.")
            if args.change_limit:
                request["conditions"] += (" 상세 분석에는 선택한 추적 코드의 Git 변경 전후와 인접 문맥이 포함될 수 있습니다. "
                                          "커밋 제목·본문은 보내지 않습니다. 현재 자료만 쓰려면 --no-history를 사용하세요.")
            request["conditions"] += (" 이 범위 안에서 원문 일부가 여러 번 전송될 수 있습니다. "
                                      "추가 전송마다 토큰이 들며 문서 수는 호출 수나 토큰 한도가 아닙니다. "
                                      "요구사항만 분석하려면 --requirements를 사용하세요.")
        if groups:
            request["parts"] = len(groups)
            request["message"] = f"요구사항을 {len(groups)}개 묶음으로 나눠 검토합니다." + (
                " 이어서 필요한 상세 문서를 분석합니다." if args.full else "")
            request["conditions"] += (" 같은 범위에서 순서대로 여러 번 전송하며 각 요청에 토큰이 듭니다. "
                                      "한도에 걸릴 수 있습니다. 도중에 멈추려면 --resume 기록번호 --pause를 사용하세요.")
        request["conditions"] += (" 이번에 만든 분석과 초안, 필요한 원문을 같은 모델에 보내 작성하고 검토합니다. "
                                  "각 단계에서 토큰이 들며 이전 사용자 답변과 대화는 보내지 않습니다.")
        request["requests"] = (len(groups) if groups else 1) + 2
        request["max_requests"] = (len(groups) if groups else 1) * 3
        request["conditions"] += f" 전체 분석부터 최종 대조까지 기본 {request['requests']}회입니다."
        if groups:
            request["conditions"] += (f" 원고가 크면 작성과 검토를 나눠 최대 {request['max_requests']}회까지 "
                                      "자동으로 진행합니다. 재전송은 별도로 확인합니다.")
        if progress:
            request["progress"] = progress.summary()
            request["message"] += f" 이전에 확인한 {progress.received}/{progress.total}개 묶음을 재사용합니다."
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


def _sender(args, session, connection, inputs, policy, choice):
    def send(schema, body):
        with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
            directory = Path(folder).resolve(strict=True)
            check_environment(args, session, connection, directory, policy, choice)
            inputs.check_current(session.store.root, connection, args.feature)
            return analysis.analyze(session.installation, session.options, directory, choice, schema, body)
    return send


def read_edition(saved, entry, inputs, store, args, choice, connection, *, initial_checks=None):
    edition = saved["feedback"]
    steps = store.documents(entry)
    version = document_revision((s.unit, s.input_ref, s.attempts, s.result_digest) for s in steps.values())

    def review_ref(value):
        reference = manuscript.fingerprint([value.reference, version]) if steps else value.reference
        return publication.REVIEW_MARK + reference

    editing = args.input and not args.draft
    visible = inputs.detail_sources if entry.documents_requested else inputs.materials.sources
    if editing:
        edition = publication.revise(edition, entry, saved["scope"], inputs, review_ref(edition))
    else:
        manuscript.validate(edition.manuscript, manuscript.MANUSCRIPT, visible)
    data = edition.manuscript
    result = {"operation": "wiki.reconstruct", "stage": "manuscript", "status": "review",
              "analysis": choice, "record": entry.summary(), "analysis_ref": entry.input_ref,
              "review_ref": review_ref(edition), "revision": edition.revision, "manuscript": data,
              "document_batch": version,
              "usage": saved["usage"], "reused": initial_checks is None, "security_review": _SECURITY_REVIEW,
              "message": "Codex가 검토한 문서를 확인하세요. 이 조회로 WIKI를 변경하지 않았습니다.",
              "action": f"oneploom reconstruct --draft {entry.id}"}
    if args.review or args.resume:
        if saved["scope"].max_documents:
            result["max_documents"] = saved["scope"].max_documents
        fields = {"source", "root", "path", "first", "references", "uncommitted", "order", "changed", "head_version"}
        result["sources"] = [{k: v for k, v in s.items() if k in fields} for s in visible]
        if args.json and not editing:
            result = publication.review_context(result, inputs.review_sources, saved["scope"],
                                                entry.documents_requested, "--resume" if args.resume else "--review")
    if steps:
        allowed = inputs.decision_targets(saved["scope"])
        result["decision_evidence"] = [s.result["candidate"] for s in steps.values() if s.result]
        for candidate in result["decision_evidence"]:
            if not isinstance(candidate, dict) or not any(row.items() <= candidate.items() for row in allowed):
                raise _changed()
        result["decision_review"] = any(commit_notes.pending(c, edition, visible) for c in result["decision_evidence"])
        result["excluded_notes"] = [item for c in result["decision_evidence"] for item in c["excluded"]]
        result["note_pending"] = any(not s.result for s in steps.values())
    facts = initial_checks or inputs.coverage(data, saved["scope"], entry.documents_requested)
    result["completion"] = completion.outcome(result, facts)
    if editing:
        if edition.revision == saved["feedback"].revision:
            result.update(review_saved=False, message="전달한 원고가 기존 원고와 같아 판본을 유지했습니다. "
                          "같은 입력을 반복하지 마세요. 빠진 답변이 있다면 해당 문서와 질문을 대조하세요.")
            return result, 0
        task = PendingReview(entry, saved["scope"], edition.remaining, edition.reference, False, False)
        documents = document_drafts.validate_revision(connection, store, inputs, task, result)
        result["removed_lines"] = publication.removed_lines(documents)
        result["previous_removed_lines"] = publication.previous_removed_lines(
            saved["feedback"].manuscript["pages"], data["pages"])
        store.save_feedback(entry, saved["feedback"], edition, version, result["completion"])
        result.update(review_saved=True, message="검토 원고를 갱신했습니다. WIKI에는 아직 쓰지 않았습니다. "
                      "빠지는 각 조건과 예외가 어디 남는지 확인하세요. 변경하지 않은 주석과 표까지 포함해 "
                      "최종 원고에서 답과 반대로 읽히는 곳을 찾아 바로잡으세요.")
        return result, 0
    if args.edit:
        return publication.terminal(result, entry, store.root, connection, args)
    return result, 0


def _batch_plan(inputs, scope, full, prior=None):
    existing_only = bool(scope["documents"] or inputs.choices and inputs.choices.unavailable)
    locations = {} if existing_only else manuscript.destinations(inputs.materials.sources, scope, full)
    roles = {r["role"] for source in inputs.materials.sources for r in source["references"]}
    limits = {"requirements_only": not full, "max_documents": scope["max_documents"],
              "head": inputs.inventory.head,
              "features": list(scope["features"]), "existing_only": existing_only,
              "common_files": locations.pop("common", {}), "feature_files": locations,
              "allow_features": full and not existing_only and not scope["features"] and "requirements" not in roles}
    groups = batches.partition(inputs.detail_sources if full else inputs.materials.sources)
    if withheld := inputs.checks.withheld:
        limits["withheld"] = withheld
        limits["input_notice"] = ("현재 코드에서 보류한 파일과 그 이력은 제공하지 않습니다. "
                                  "제공한 자료로 확인할 수 없는 동작은 추정하지 말고 영향과 한계를 밝히세요.")
    if prior:
        limits["recheck"] = [row["source"] for row in manuscript.uncited(inputs.materials.sources, prior.manuscript)]
    if full and inputs.changes:
        history = inputs.changes.summary()
        limits["history"] = {key: history[key] for key in ("limit", "skipped", "more", "shallow", "findings")}
    return groups, limits


def _published_review(connection, args, plan, inputs, session, policy, scope):
    """같은 분석을 다시 요청했을 때 모델과 실행 조건까지 일치하는 발행 원고를 연다."""
    store = session.store
    match = store.latest_publication(ReviewScope(**scope), args.full)
    if not match:
        return None
    entry, saved_scope = match
    original = inputs.before_publication(store, plan, entry, connection.wiki_root)
    if original is None:
        return None
    groups, limits = _batch_plan(original, {**scope, "max_documents": saved_scope.max_documents}, args.full)
    choice = plan["analysis"]
    ref = _input_reference(entry.source_ref, choice, policy, manuscript.MANUSCRIPT,
                           manuscript.signature(groups, limits), session.context, None)
    if ref != entry.input_ref:
        return None
    saved = store.load(entry)
    inputs.check_current(store.root, connection, args.feature)
    result, code = read_edition(saved, entry, original, store, args, choice, connection)
    result["message"] = (f"기록 {entry.id}의 저장 결과와 원문을 확인했습니다. 새 분석 없이 이전 원고를 열었습니다. "
                         "남은 작업과 저장할 변경을 확인하세요.")
    return result, code


def run(connection, args, plan, inputs, session, *, recheck=None):
    store = session.store
    inputs.materials.require_code()
    scope = ReviewScope.capture(store, inputs.inventory, args)
    if scope is None or any(suspect_text(ref["scope"]) or suspect_text(ref["section"])
                            for source in inputs.materials.sources for ref in source["references"]):
        raise Problem("sensitive_reference", "경로와 문서 연결의 민감한 정보를 확인한 뒤 다시 선택하세요.", 3)
    source_ref = inputs.source_reference(store, plan)
    records = store.records(source_ref)
    parent = prior = None
    if args.recheck:
        if (recheck and recheck.record.received and recheck.record not in records
                and replace(recheck.scope, max_documents=args.max_documents) == ReviewScope(**scope)
                and inputs.before_publication(store, plan, recheck.record, connection.wiki_root)):
            # 저장으로 자료 번호가 바뀔 수 있다. 이전 원고의 미인용 번호는 재사용하지 않는다.
            parent = recheck.record
        else:
            parent = _select_records(records, args.recheck)[0]
            prior = store.load(parent)["feedback"]
    choice = plan["analysis"]
    with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
        directory = Path(folder).resolve(strict=True)
        policy = analysis.inspect_policy(session.installation, session.options, store.root,
                                         connection.wiki_root, directory, choice["model"])
        groups, limits = _batch_plan(inputs, scope, args.full, prior)
        signature = manuscript.signature(groups, limits)
        ref = _input_reference(source_ref, choice, policy, manuscript.MANUSCRIPT, signature, session.context, parent)
        previous = next((r for r in records if r.input_ref == ref), None)
        if not (previous or parent or args.retry or args.approve_analysis or args.continue_analysis):
            published = _published_review(connection, args, plan, inputs, session, policy, scope)
            if published:
                return published
        progress = store.progress(previous.id) if previous else None
        if progress and progress.blocked:
            raise manuscript.split_required()
        continuing = progress and not progress.pending
        consent = _authorization(ref, session.chat, args, policy, records,
                                 previous if previous and not previous.received and not continuing else None,
                                 split=len(groups) > 1)
        if previous and (previous.received or not args.retry and not continuing):
            saved = store.load(previous)
            inputs.check_current(store.root, connection, args.feature)
            return read_edition(saved, previous, inputs, store, args, choice, connection)
        pipeline = manuscript.requests(groups, limits)
        request = next(pipeline)
        request.prompt()
        notice, settings = _permission(consent, args, plan, inputs, session, connection, directory, policy,
                                       previous=previous, groups=groups if len(groups) > 1 else None, progress=progress)
        if notice:
            return notice

    with analysis_ownership(source_ref):
        inputs.check_current(store.root, connection, args.feature)
        entry = previous if continuing else store.reserve(
            ref, source_ref, choice, previous, scope=scope, full=args.full,
            parent=parent, chat=session.chat, settings=settings)
        calls = []
        send = _sender(args, session, connection, inputs, policy, choice)
        for number in range(1, 3 * len(groups) + 1):
            total = number + request.remaining
            prompt = request.prompt()
            part = Part(entry.id, -1, number, total, manuscript.request_ref(ref, request.schema, prompt))
            cached = store.reserve_part(part, retry=bool(args.retry and progress and progress.pending
                                                       and number == progress.started))
            if cached is None:
                if sys.stderr.isatty():
                    print(f"기록 {entry.id} · {request.phase} {number}/{total} · 일시 정지 --resume {entry.id} --pause",
                          file=sys.stderr, flush=True)
                answer, cost = send(request.schema, prompt)
                try:
                    manuscript.validate(answer, request.schema, request.sources)
                except Problem as error:
                    reason = ("민감 정보로 의심되는 응답을 저장하거나 다음 단계로 보내지 않았습니다."
                              if error.reason == "sensitive_manuscript" else "응답 형식이나 인용을 확인하지 못했습니다.")
                    raise Problem("invalid_manuscript", f"기록 {entry.id}의 {number}/{total}단계에서 "
                                  f"{reason} 입력 {(cost or {}).get('input_tokens', '미확인')} · "
                                  f"출력 {(cost or {}).get('output_tokens', '미확인')} 토큰입니다. "
                                  "원문과 이전 단계를 보존했습니다. 추가 비용을 확인한 후 이 단계만 다시 보내려면 "
                                  "원래 요청에 --retry를 추가하세요.", 3) from error
            else:
                answer, cost = cached["candidate"], cached["usage"]
                manuscript.validate(answer, request.schema, request.sources)
            calls.append(cost)
            result = {"candidate": answer, "usage": cost}
            try:
                request = pipeline.send(answer)
            except Problem as error:
                if error.reason != "split_required":
                    raise
                if cached is None:
                    store.finish_part(part, {**result, "blocked": True})
                raise Problem(error.reason, f"기록 {entry.id} · {number}단계까지 보존했습니다. {error}", 3) from error
            except StopIteration as finished:
                if cached is None:
                    store.finish_part(part, result)
                inputs.check_current(store.root, connection, args.feature)
                facts = inputs.coverage(finished.value, ReviewScope(**scope), args.full)
                entry = store.complete(entry, {"manuscript": finished.value, "usage": manuscript.usage(calls),
                                               "scope": scope}, facts)
                return read_edition(store.load(entry), entry, inputs, store, args, choice, connection, initial_checks=facts)
            if cached is None:
                pause = store.finish_part(part, result)
                if pause or args.retry:
                    raise Problem("analysis_paused", f"기록 {entry.id} · {number}/{total}단계를 보존했습니다. "
                                  "원래 명령을 --retry 없이 실행하면 다음 단계부터 이어갑니다.", 3)
        raise _changed()
