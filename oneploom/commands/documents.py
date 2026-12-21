"""등록 WIKI의 문서 위치를 사람과 에이전트에 같은 결과로 제공한다."""

from ..projects.loading import load_connection
from ..wiki.mapping import locate_documents
from ..wiki.reviews import review_documents
from ..platforms.windows.files import protected_root


def run(root, args):
    with protected_root(root):
        connection = load_connection(root)
        with protected_root(connection.wiki_root):
            located = locate_documents(root, connection.wiki_root, roles=args.role or (),
                                       scopes=args.scope or (), listing=args.list)
            if (args.code_path or args.code_file) and not located["issues"]:
                located["review"] = review_documents(
                    root, connection, located["entries"], roles=args.role, scope=(args.scope or ["common"])[0],
                    paths=args.code_path or (), files=args.code_file or (), record=args.record)
    incomplete = bool(located["issues"])
    message = ("문서 연결에 미확인 항목이 있습니다. issues를 확인하고 필요한 원문을 직접 확인하세요."
               if incomplete else "등록한 문서 위치를 조회했습니다. 원문 본문과 요청한 절은 파일 도구로 확인하세요.")
    stage = "locate"
    if "review" in located:
        review = located["review"]
        if args.record is not None:
            stage = "record"
            message = ("선택 범위의 비교 기준만 저장했습니다. 코드와 WIKI는 수정하지 않았습니다."
                       if review["recorded"] else "선택 범위의 차이가 없어 기존 기준을 유지했습니다.")
        else:
            stage = "changes"
            if review["baseline"] != "comparable":
                message = "이전 기준으로 비교할 수 없습니다. 선택한 코드와 원문부터 대조하세요."
            elif review["needs_review"]:
                message = "선택 범위의 변경을 확인하세요. 문서 반영 여부는 원문과 대조해 판단하세요."
            else:
                message = "선택 범위의 차이가 없습니다. 기존 검토를 재사용하고 새 요청에 필요한 원문만 확인하세요."
    return {"operation": "docs", "stage": stage, "status": "needs_input" if incomplete else "ready",
            "message": message, "roots": {"code": str(root), "wiki": str(connection.wiki_root)},
            **located}, 3 if incomplete else 0


def print_result(result):
    print(f"WIKI: {result['roots']['wiki']}")
    if result["stage"] == "changes":
        review = result["review"]
        for key, label in (("committed", "커밋 사이 차이"), ("staged", "스테이징"),
                           ("unstaged", "작업 트리"), ("untracked", "추적 전")):
            if review[key] is not None:
                print(f"{label}: {', '.join(review[key]) or '없음'}")
        if review["documents_changed"]:
            print("문서 또는 연결이 변경됐습니다.")
        if review["pending_changed"]:
            print("커밋 전 변경 상태가 달라졌습니다.")
        if review["needs_review"]:
            print(f"검토 후 같은 범위에 사용할 비교 값: --record {review['review_token']}")
    for key, label in (("roles", "지원 역할"), ("registered_roles", "등록 역할"), ("scopes", "등록 범위")):
        if key in result:
            print(f"{label}: {', '.join(result[key]) or '없음'}")
    for entry in result.get("entries", ()):
        print(f"파일: {entry['path']}")
        for reference in entry["references"]:
            section = f" / 절: {reference['section']} (원문 대조 필요)" if "section" in reference else ""
            note = " (참고용)" if reference.get("read_only") else ""
            print(f"  {reference['role']} / {reference['scope']}{section}{note}")
    for issue in result.get("issues", ()):
        source = issue["source"]
        if "map_position" in issue:
            source += f" 하위 위치표 {issue['map_position']}번"
        position = f" 항목 {issue['position']}" if "position" in issue else ""
        print(f"{source}{position}: {issue['reason']} — {issue['message']}")
