"""반영한 요구와 연결된 원래 문서와 검사 위치를 찾는다. 새 파일을 탐색하지 않는다."""

from bisect import bisect_right
from collections import defaultdict

from .requirements import SourceRole


def _documents(citations, sources, target, reference):
    # 원래 분석에서 대조한 줄만 사용한다. 경로만으로 다른 기능이나 옆 절을 연결하지 않는다.
    excerpts = defaultdict(list)
    for source in sources:
        if source["root"] == "wiki":
            excerpts[source["path"]].append(source)
    for (path, line), numbers in sorted(citations.items()):
        parts = excerpts[path]
        index = bisect_right(parts, line, key=lambda part: part["first"]) - 1
        if index < 0:
            continue
        refs = parts[index]["references"]
        if path == target:
            refs = [ref for ref in refs if ref != reference]
            if not refs:
                continue
        yield {"path": path, "line": line, "references": refs, "items": sorted(numbers)}


def followup(result, saved, sources, target, reference):
    """같은 검토 기록에서 실제 반영한 번호만 추린다. 인용은 일치 여부를 검토할 위치다."""
    citations = defaultdict(set)
    tests = []
    for number, item in enumerate(result["items"], 1):
        if number in saved:
            for ref in item["evidence"]:
                if ref["root"] == "wiki":
                    citations[ref["path"], ref["line"]].add(number)
    for check in result["review"]["source_checks"]:
        if check["role"] == SourceRole.OUTSIDE_SCOPE:
            continue
        numbers = saved.intersection(check["related"])
        if not numbers:
            continue
        ref = check["evidence"]
        if ref["root"] == "wiki":
            citations[ref["path"], ref["line"]].update(numbers)
        elif check["role"] in (SourceRole.VERIFICATION, SourceRole.VERIFICATION_GAP):
            tests.append({**check, "related": sorted(numbers)})
    return {"items": sorted(saved), "documents": list(_documents(citations, sources, target, reference)),
            "verification": tests}
