"""상세 WIKI 복원 전에 실제 분석 대상과 Codex 선택지를 사용자에게 보여 준다."""

from dataclasses import asdict
from pathlib import Path

from ..codex.discovery import discover_codex
from ..codex.models import read_model_catalog
from ..codex.options import parse_options
from ..errors import Problem
from ..platforms.windows.files import protected_root
from ..projects.loading import load_connection
from ..wiki.selection import document_choices, select_documents
from ..wiki.sources import SourceStatus, collect_sources


_NOTICE = ("AI 복원은 토큰을 사용하며 한도에 도달하면 중단될 수 있습니다. "
           "전체를 복원할 수도 있고, 규모가 크면 --scope로 폴더를 나눠 진행하는 것을 권장합니다.")


def _preview(inventory, *, summary):
    result = {
        "operation": "wiki.reconstruct", "stage": "preview", "status": "ready",
        "message": "복원 자료의 목록만 확인했습니다. AI 분석과 WIKI 변경은 시작하지 않았습니다.",
        "notice": _NOTICE,
        "history": "not_selected", "tokens": "unknown",
    }
    counts = {root: dict.fromkeys(SourceStatus, 0) for root in ("code", "wiki")}
    total_bytes = 0
    for entry in inventory.entries:
        counts[entry.root][entry.status] += 1
        if entry.status == SourceStatus.AVAILABLE:
            total_bytes += entry.size
    result["files"] = sum(group[SourceStatus.AVAILABLE] for group in counts.values())
    result["bytes"] = total_bytes
    if summary:
        result["counts"] = counts
    else:
        result["inventory"] = asdict(inventory)
    return result


def _choices(choices):
    unknown = bool(choices.unknown_features)
    message = ("미등록 기능이 있습니다. 목록의 이름을 확인하거나 --scope로 코드 경로를 지정하세요."
               if unknown else "등록 문서와 경로 후보입니다. 코드 범위는 --scope로 지정하세요.")
    return {"operation": "wiki.reconstruct", "stage": "choices",
            "status": "needs_input" if unknown else "ready", "message": message,
            "notice": _NOTICE, **asdict(choices)}, 3 if unknown else 0


def _targets(args, choices):
    selected = select_documents(choices, args.document or ()) if choices else ()
    targets = {"goal": "selected" if selected else "all_core", "max_documents": args.max_documents,
               "selected_count": len(selected), "feature_count": len(set(args.feature or ())),
               "unavailable": choices.unavailable if choices else None}
    if not args.summary:
        targets.update(features=sorted(set(args.feature or ())), documents=[asdict(doc) for doc in selected])
    return targets


def run(root, args):
    if not (args.models or args.preview or args.choices):
        return {"operation": "wiki.reconstruct", "stage": "guide", "status": "ready",
                "message": "WIKI 복원 준비 · 조회만 하며 AI 분석이나 저장을 시작하지 않습니다.",
                "examples": ["--preview --summary", "--preview --scope src --exclude src/private",
                             "--choices", "--choices --feature payment", "--models"],
                "notice": _NOTICE}, 0
    connection = load_connection(root)
    if args.models:
        installation = discover_codex(explicit_path=args.codex, saved_path=connection.codex_path)
        options = parse_options(args.forwarded, root=root, wiki_root=connection.wiki_root, cwd=Path.cwd())
        catalog = read_model_catalog(installation, root, options)
        return {"operation": "wiki.reconstruct", "stage": "models", "status": "ready",
                "message": "현재 Codex 모델 목록을 조회했습니다. AI 분석은 시작하지 않았습니다.",
                "catalog": asdict(catalog), "quality": "not_verified"}, 0
    if args.preview and args.feature and not args.scope:
        raise Problem("feature_scope_required", "기능 이름만으로 코드 범위를 넓히지 않습니다. "
                      "--choices --feature 이름으로 후보를 확인하고 --scope에 경로를 지정하세요.", 3)
    with protected_root(root), protected_root(connection.wiki_root):
        inventory = collect_sources(root, connection.wiki_root, cwd=Path.cwd(),
                                    includes=args.scope or (), excludes=args.exclude or ())
        choices = None
        if args.choices or args.feature or args.document:
            choices = document_choices(connection.wiki_root, inventory, args.feature or ())
    if args.choices:
        return _choices(choices)
    result = _preview(inventory, summary=args.summary)
    if args.feature or args.document or args.max_documents:
        result["targets"] = _targets(args, choices)
    if not args.summary:
        result.update(project_root=str(root), wiki_root=str(connection.wiki_root))
    return result, 0


def _print_documents(documents):
    for number, item in enumerate(documents, 1):
        labels = [f"{ref['scope']} / {ref['role']}" + (f" / {ref['section']}" if ref["section"] else "")
                  for ref in item["references"]]
        print(f"  {number}. {item['path']} ({', '.join(labels)})")


def print_result(result):
    if result["stage"] == "guide":
        for example in result["examples"]:
            print(f"  oneploom reconstruct {example}")
        print(result["notice"])
        return
    if result["stage"] == "choices":
        print("등록 기능: " + (", ".join(result["features"]) or "없음"))
        if result["code_hints"]:
            print("이름이 일치하는 경로 후보 (프로젝트 기준): " + ", ".join(result["code_hints"]))
        _print_documents(result["documents"])
        print(f"확인하지 못한 문서: {result['unavailable']}개")
        print(result["notice"])
        return
    if result["stage"] == "models":
        catalog = result["catalog"]
        print(f"인증 방식: {catalog['authentication'] or '현재 공급자의 설정'}")
        for index, model in enumerate(catalog["models"], 1):
            efforts = ", ".join(model["efforts"]) or "추론 강도 선택 없음"
            print(f"  {index}. {model['name']} ({model['id']}) — {efforts}")
        print("목록 조회는 해당 모델의 WIKI 복원 품질 검증을 뜻하지 않습니다.")
        return
    if "counts" in result:
        for root, title in (("code", "코드"), ("wiki", "WIKI")):
            counts = result["counts"][root]
            print(f"{title}: 후보 {counts[SourceStatus.AVAILABLE]}개, 제외 {counts[SourceStatus.EXCLUDED]}건, "
                  f"누락 {counts[SourceStatus.MISSING]}건, 접근 실패 {counts[SourceStatus.UNREADABLE]}건")
    else:
        inventory = result["inventory"]
        print(f"프로젝트: {result['project_root']}\nWIKI: {result['wiki_root']}")
        print("코드 범위: " + ", ".join(inventory["includes"]))
        for item in inventory["entries"]:
            reason = f" ({item['reason']})" if item["reason"] else ""
            print(f"  [{item['status']}] {item['root']}/{item['path']}{reason}")
    print(f"자료 후보: {result['files']}개, {result['bytes']:,} bytes. 예상 토큰 수는 아직 알 수 없습니다.")
    if "targets" in result:
        targets = result["targets"]
        goal = f"선택 문서 {targets['selected_count']}개" if targets["selected_count"] else "범위 내 핵심 문서 전체"
        print(f"요구사항 검토 후 목표: {goal}")
        _print_documents(targets.get("documents", []))
        if targets["max_documents"]:
            print(f"이번 착수 한도: {targets['max_documents']}개 문서 (AI 호출 수나 토큰 상한과 다름)")
        if targets["unavailable"]:
            print(f"확인하지 못한 문서: {targets['unavailable']}개")
    print(result["notice"])
