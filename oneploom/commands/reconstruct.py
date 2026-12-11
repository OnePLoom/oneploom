"""상세 WIKI 복원 전에 실제 분석 대상과 Codex 선택지를 사용자에게 보여 준다."""

from dataclasses import asdict
from pathlib import Path

from ..codex.discovery import discover_codex
from ..codex.models import read_model_catalog
from ..codex.options import parse_options
from ..projects.loading import load_connection
from ..wiki.sources import SourceStatus, collect_sources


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
    available = [entry for entry in inventory.entries if entry.status == SourceStatus.AVAILABLE]
    return {"operation": "wiki.reconstruct", "stage": "preview", "status": "ready",
            "message": "분석 범위 후보를 확인했습니다. 파일 본문과 이력의 분석, WIKI 변경은 아직 진행하지 않았습니다.",
            "project_root": str(root), "wiki_root": str(connection.wiki_root), "inventory": asdict(inventory),
            "files": len(available), "bytes": sum(entry.size for entry in available),
            "history": "not_selected", "tokens": "unknown"}, 0


def print_result(result):
    if result["stage"] == "models":
        catalog = result["catalog"]
        print(f"인증 방식: {catalog['authentication'] or '현재 공급자의 설정'}")
        for index, model in enumerate(catalog["models"], 1):
            efforts = ", ".join(model["efforts"]) or "추론 강도 선택 없음"
            print(f"  {index}. {model['name']} ({model['id']}) — {efforts}")
        print("목록 조회는 해당 모델의 WIKI 복원 품질 검증을 뜻하지 않습니다.")
    else:
        inventory = result["inventory"]
        print(f"프로젝트: {result['project_root']}\nWIKI: {result['wiki_root']}")
        print("코드 범위: " + ", ".join(inventory["includes"]))
        print(f"자료 후보: {result['files']}개, {result['bytes']:,} bytes. 토큰 사용량은 아직 알 수 없습니다.")
        for item in inventory["entries"]:
            reason = f" ({item['reason']})" if item["reason"] else ""
            print(f"  [{item['status']}] {item['root']}/{item['path']}{reason}")
