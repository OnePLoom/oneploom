"""요구사항 후보 한 건의 입력 확인, 분석 동의, 중단과 재사용을 조정한다."""

from dataclasses import dataclass, replace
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
from ..platforms.windows.files import protected_root
from ..projects.loading import load_connection
from ..wiki.analysis_store import AnalysisStore, Chat, ChatSettings
from ..wiki.inspection import Inspection, recheck_inputs
from ..wiki.requirements import Basis, Materials, SCHEMA, record, review
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceInventory
from .prompts import confirm
from .reconstruction_plan import print_model, print_plan


_LABELS = {Basis.DOCUMENTED: "기존 문서", Basis.OBSERVED: "관찰", Basis.INFERRED: "추정",
           Basis.UNKNOWN: "미확인", Basis.CONFLICT: "충돌"}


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

    def reference(self, store, policy, plan, prompt, context):
        inventory = self.inventory
        choice = plan["analysis"]
        # 후속 문서 착수량은 이 요구사항 입력의 변경이 아니다.
        selection = [store.db_id, store.project_id, store.revision, inventory.project_identity,
                     inventory.wiki_identity, inventory.includes, inventory.excludes, inventory.wiki_excludes,
                     [choice[key] for key in ("model_id", "model", "effort", "authentication")],
                     context.account_key if context else None, plan["targets"]["features"], plan["targets"]["documents"],
                     policy.fingerprint, SCHEMA, sha256(prompt).hexdigest()]
        return sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()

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


def _consent(plan, policy, materials, ref):
    return {**plan, "stage": "analysis_consent", "status": "needs_input", "required": "analysis_consent",
            "message": "요구사항 후보를 위한 별도 Codex 분석 1회입니다. 전송 전 범위와 공통 지침을 확인하세요.",
            "analysis_ref": ref, "common_instructions": policy.instructions,
            "sources": list(materials.source_ranges()),
            "source_bytes": materials.size, "omitted_guidance": len(materials.omitted),
            "conditions": "표시한 원문을 현재 공급자에 보내며 Codex 공통 지침은 작성 방식에만 사용합니다. "
                          "별도 읽기 전용 위치에서 추가 파일 조회와 위임을 제한합니다. "
                          "후보와 사용량은 로컬 상태 DB에 남깁니다. WIKI는 수정하지 않습니다."}


def display_consent(result):
    print_plan(result)
    print("함께 적용할 공통 지침: " + (", ".join(result["common_instructions"]) or "별도 사용자 지침 없음"))
    print(f"전송할 본문: {result['source_bytes']:,} bytes · 제외한 지침/서식 등 {result['omitted_guidance']}개")
    for source in result["sources"]:
        print(f"  {source['root']}/{source['path']} · {source['first']}~{source['last']}줄")
    print(result["notice"])


def print_review(result):
    print_model(result["analysis"])
    summary = result["review"]
    uncited = summary["uncited_sources"]
    print(f"충돌 {summary['conflicts']}건 · 미확인 {summary['unknowns']}건 · "
          f"인용되지 않은 구간 {len(uncited)}/{summary['source_count']}개")
    if uncited:
        print("아래 구간에 빠진 요구사항이 있는지 확인하세요.")
        for source in uncited:
            print(f"  {source['root']}/{source['path']}:{source['first']}~{source['last']}")
    for item in result["items"]:
        evidence = ", ".join(f"{ref['root']}/{ref['path']}:{ref['line']}" for ref in item["evidence"])
        print(f"  [{_LABELS[item['basis']]}] {item['statement']} ({evidence})")
    usage = result["usage"] or {}
    print(f"후보 생성 시 입력 {usage.get('input_tokens', '미확인')} · 출력 {usage.get('output_tokens', '미확인')} 토큰")
    print("기존 요구와 현재 동작이 다른 부분, 누락과 미확인을 검토하세요. 상세 복원과 WIKI 저장은 진행하지 않았습니다.")


def _result(saved, materials, choice, ref, *, reused):
    items = review({"items": saved["items"]}, materials.sources, stored=True)
    return {"operation": "wiki.reconstruct", "stage": "requirements", "status": "needs_review",
            "analysis": choice, "review": materials.review_summary(saved["items"]),
            "analysis_ref": ref, "items": items, "usage": saved["usage"], "reused": reused,
            "message": ("동일 입력의 후보를 다시 열었습니다. 추가 분석은 없었습니다." if reused
                        else "요구사항 후보의 인용 위치를 확인했습니다. 내용은 검토가 필요합니다.")}, 0


def _chat_notice(request, chat, *, continuing, temporary):
    if not chat:
        return request
    if continuing:
        request.update(stage="analysis_ready", status="ready", required="continue_analysis",
                       message="같은 대화에서 직접 요청한 복원입니다. 범위와 모델을 알리고 이번 분석 번호로 진행하세요.")
    else:
        request["chat_consent"] = (
            "동의하면 같은 대화에서 직접 요청한 다음 복원도 해당 범위의 원문을 보내 토큰을 사용합니다. "
            "모델과 강도에 따라 품질과 사용량이 달라집니다. WIKI 저장은 따로 검토합니다.")
        request["model_help"] = (
            "이 채팅에 ‘복원 모델 목록 보여줘’라고 입력하세요. 예를 들어 목록에서 2번을 골랐다면 "
            "‘이번 복원만 2번으로 해줘’ 또는 ‘앞으로 이 대화에서는 2번으로 복원해줘’처럼 요청하세요. "
            "원래 설정으로 돌아가려면 ‘복원 모델을 Codex 설정에 다시 맞춰줘’라고 입력하세요.")
    request["model_scope"] = "once" if temporary else "thread"
    return request


def _confirmed_at_terminal(request, args, session, connection, directory, policy):
    print(request["message"])
    display_consent(request)
    _, approved = confirm(sys.stdin, sys.stdout, "이 범위로 원문을 보내 분석할까요?", default=False)
    if not approved:
        raise Problem("user_cancelled", "분석을 취소했습니다. 원문 전송과 WIKI 변경은 없었습니다.", 4)
    current = discover_codex(explicit_path=args.codex, saved_path=connection.codex_path)
    if current != session.installation:
        raise _changed()
    root, options = session.store.root, session.options
    catalog = read_model_catalog(current, root, options, defaults=True)
    choice = request["analysis"]
    model = select_model(catalog, choice["model_id"], choice["effort"])
    if (model.model != choice["model"] or catalog.authentication != choice["authentication"]
            or catalog.context != session.context
            or analysis.inspect_policy(current, options, root, connection.wiki_root, directory, choice["model"]) != policy):
        raise _changed()


def run(connection, args, plan, inputs, session):
    prompt = inputs.materials.prompt()
    store, chat = session.store, session.chat
    root, installation, options = store.root, session.installation, session.options
    wiki = connection.wiki_root
    with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
        directory = Path(folder).resolve(strict=True)
        choice = plan["analysis"]
        policy = analysis.inspect_policy(installation, options, root, wiki, directory, choice["model"])
        ref = inputs.reference(store, policy, plan, prompt, session.context)
        environment = policy.environment or policy.fingerprint
        continuing = bool(chat and chat.settings.approved_policy == environment)
        confirmation = ref
        if chat:
            # 같은 모델을 이번만 쓸지 대화에 계속 쓸지도 최초 안내의 일부다.
            confirmation = sha256(f"{chat.key}/{bool(args.model_id)}/{ref}".encode()).hexdigest()
        supplied = args.approve_analysis or args.continue_analysis
        if supplied and (supplied != confirmation or (args.continue_analysis and not continuing)):
            raise _changed()
        saved = store.previous(ref)
        if saved is not None:
            inputs.check_current(root, connection, args.feature)
            return _result(saved, inputs.materials, choice, ref, reused=True)

        if not supplied:
            request = _consent(plan, policy, inputs.materials, confirmation)
            if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
                return _chat_notice(request, chat, continuing=continuing, temporary=bool(args.model_id)), 0 if continuing else 3
            _confirmed_at_terminal(request, args, session, connection, directory, policy)

        inputs.check_current(root, connection, args.feature)
        settings = None
        if chat:
            settings = replace(chat.settings, approved_policy=environment) if args.model_id else ChatSettings(
                choice["model_id"], choice["model"], choice["effort"], environment)
        store.reserve(ref, chat=chat, settings=settings)
        candidate, usage = analysis.analyze(installation, options, directory, choice, SCHEMA, prompt)
        review(candidate, inputs.materials.sources)
        saved = record(candidate, usage)
        store.complete(ref, saved)
        inputs.check_current(root, connection, args.feature)
        return _result(saved, inputs.materials, choice, ref, reused=False)
