"""등록 WIKI의 문서 위치를 사람과 에이전트에 같은 결과로 제공한다."""

from ..projects.loading import load_connection
from ..wiki.mapping import locate_documents
from ..platforms.windows.files import protected_root


def run(root, args):
    with protected_root(root):
        connection = load_connection(root)
        with protected_root(connection.wiki_root):
            located = locate_documents(root, connection.wiki_root, roles=args.role or (),
                                       scopes=args.scope or (), listing=args.list)
    incomplete = bool(located["issues"])
    message = ("문서 연결에 미확인 항목이 있습니다. issues를 확인하고 필요한 원문을 직접 확인하세요."
               if incomplete else "등록한 문서 위치를 조회했습니다. 원문 본문과 요청한 절은 파일 도구로 확인하세요.")
    return {"operation": "docs", "stage": "locate", "status": "needs_input" if incomplete else "ready",
            "message": message, "roots": {"code": str(root), "wiki": str(connection.wiki_root)},
            **located}, 3 if incomplete else 0


def print_result(result):
    print(f"WIKI: {result['roots']['wiki']}")
    for key, label in (("roles", "지원 역할"), ("registered_roles", "등록 역할"), ("scopes", "등록 범위")):
        if key in result:
            print(f"{label}: {', '.join(result[key]) or '없음'}")
    for entry in result.get("entries", ()):
        print(f"파일: {entry['path']}")
        for reference in entry["references"]:
            section = f" / 절: {reference['section']} (원문 대조 필요)" if "section" in reference else ""
            print(f"  {reference['role']} / {reference['scope']}{section}")
    for issue in result.get("issues", ()):
        position = f" 항목 {issue['position']}" if "position" in issue else ""
        print(f"{issue['source']}{position}: {issue['reason']} — {issue['message']}")
