"""요구사항 후보 한 건의 입력 확인, 분석 동의, 중단과 재사용을 조정한다."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from ..codex import analysis
from ..codex.discovery import discover_codex
from ..codex.models import read_model_catalog, select_model
from ..errors import Problem
from ..platforms.windows.files import protected_root
from ..projects.loading import load_connection
from ..wiki.analysis_store import AnalysisStore
from ..wiki.inspection import Inspection, recheck_inputs
from ..wiki.requirements import Basis, Materials, SCHEMA, record, review
from ..wiki.selection import Choices, document_choices
from ..wiki.sources import SourceInventory
from .prompts import confirm
from .reconstruction_plan import print_model, print_plan


_LABELS = {Basis.DOCUMENTED: "기존 문서", Basis.OBSERVED: "관찰", Basis.INFERRED: "추정",
           Basis.UNKNOWN: "미확인", Basis.CONFLICT: "충돌"}


@dataclass(frozen=True)
class Inputs:
    inventory: SourceInventory
    checks: Inspection
    choices: Choices | None
    materials: Materials

    def reference(self, store, policy, plan, prompt):
        inventory = self.inventory
        # 후속 문서 착수량은 이 요구사항 입력의 변경이 아니다.
        selection = [store.db_id, store.project_id, store.revision, inventory.project_identity,
                     inventory.wiki_identity, inventory.includes, inventory.excludes, inventory.wiki_excludes,
                     plan["analysis"], plan["targets"]["features"], plan["targets"]["documents"],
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


def run(root, connection, args, plan, inputs, installation, options):
    prompt = inputs.materials.prompt()
    store = AnalysisStore.open(root, connection)
    wiki = connection.wiki_root
    with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
        directory = Path(folder).resolve(strict=True)
        choice = plan["analysis"]
        policy = analysis.inspect_policy(installation, options, root, wiki, directory, choice["model"])
        ref = inputs.reference(store, policy, plan, prompt)
        if args.approve_analysis is not None and args.approve_analysis != ref:
            raise _changed()
        saved = store.previous(ref)
        if saved is not None:
            inputs.check_current(root, connection, args.feature)
            return _result(saved, inputs.materials, choice, ref, reused=True)

        if args.approve_analysis is None:
            request = _consent(plan, policy, inputs.materials, ref)
            if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
                return request, 3
            print(request["message"])
            display_consent(request)
            _, approved = confirm(sys.stdin, sys.stdout, "이 범위로 원문을 보내 분석할까요?", default=False)
            if not approved:
                raise Problem("user_cancelled", "분석을 취소했습니다. 원문 전송과 WIKI 변경은 없었습니다.", 4)
            current = discover_codex(explicit_path=args.codex, saved_path=connection.codex_path)
            if current != installation:
                raise _changed()
            catalog = read_model_catalog(current, root, options)
            model = select_model(catalog, choice["model_id"], choice["effort"])
            if (model.model != choice["model"] or catalog.authentication != choice["authentication"]
                    or analysis.inspect_policy(current, options, root, wiki, directory, choice["model"]) != policy):
                raise _changed()

        inputs.check_current(root, connection, args.feature)
        store.reserve(ref)
        candidate, usage = analysis.analyze(installation, options, directory, choice, SCHEMA, prompt)
        review(candidate, inputs.materials.sources)
        saved = record(candidate, usage)
        store.complete(ref, saved)
        inputs.check_current(root, connection, args.feature)
        return _result(saved, inputs.materials, choice, ref, reused=False)
