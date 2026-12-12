"""상세 WIKI 복원 전에 실제 분석 대상과 Codex 선택지를 사용자에게 보여 준다."""

from dataclasses import asdict
from pathlib import Path

from ..codex.discovery import discover_codex
from ..codex.models import read_model_catalog
from ..codex.options import parse_options
from ..projects.loading import load_connection
from ..wiki.sources import SourceStatus, collect_sources


def _preview(inventory, *, summary):
    result = {
        "operation": "wiki.reconstruct", "stage": "preview", "status": "ready",
        "message": "복원 자료의 목록만 확인했습니다. AI 분석과 WIKI 변경은 시작하지 않았습니다.",
        "notice": "AI 복원은 토큰을 사용하며 한도에 도달하면 중단될 수 있습니다. "
                  "전체를 복원할 수도 있고, 규모가 크면 --scope로 폴더를 나눠 진행하는 것을 권장합니다.",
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


def run(root, args):
    connection = load_connection(root)
    if args.models:
        installation = discover_codex(explicit_path=args.codex, saved_path=connection.codex_path)
        options = parse_options(args.forwarded, root=root, wiki_root=connection.wiki_root, cwd=Path.cwd())
        catalog = read_model_catalog(installation, root, options)
        return {"operation": "wiki.reconstruct", "stage": "models", "status": "ready",
                "message": "현재 Codex 모델 목록을 조회했습니다. AI 분석은 시작하지 않았습니다.",
                "catalog": asdict(catalog), "quality": "not_verified"}, 0
    inventory = collect_sources(root, connection.wiki_root, cwd=Path.cwd(),
                                includes=args.scope or (), excludes=args.exclude or ())
    result = _preview(inventory, summary=args.summary)
    if not args.summary:
        result.update(project_root=str(root), wiki_root=str(connection.wiki_root))
    return result, 0


def print_result(result):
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
    print(result["notice"])
