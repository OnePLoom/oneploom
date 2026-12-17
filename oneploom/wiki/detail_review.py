"""선별 계획과 실제 문서의 연결을 로컬에서 대조한다. 새 분석이나 저장은 시작하지 않는다."""

from collections import Counter

from .details import Disposition
from .feedback import conflict_references
from .mapping import Role
from .requirements import Basis


def _missing_links(documents, coverage):
    # 한 파일의 역할을 합쳐도 다른 파일에서 확인한 번호로 빈자리를 채울 수는 없다.
    for doc in documents:
        planned = {number for target in doc["targets"]
                   for number in coverage[target["target"] - 1]["related"]}
        linked = {number for item in doc["items"] for number in item["related"]}
        if missing := sorted(planned - linked):
            yield {"unit": doc["unit"], "requirements": missing}


def _locations(item):
    return {(ref["root"], ref["path"], ref["line"]) for ref in item["evidence"]}


def compare(documents, coverage, result, *, pending):
    """뒤에서 발견한 모순도 처음 문서에 적용하도록 모든 수신본을 모은 뒤 대조한다."""
    requirements = result["items"]
    review = result["review"]
    draft = result["feedback"]["draft"]
    held = set(draft["deferred"] + draft["from_user"] + review["unresolved_items"])
    uncertain = (Basis.CONFLICT, Basis.UNKNOWN, Basis.INFERRED)
    held.update(n for n, item in enumerate(requirements, 1) if item["basis"] in uncertain)
    held.update(q["item"] for q in review.get("questions", []))

    conflicts = []
    for doc in documents:
        for n, item in enumerate(doc["items"], 1):
            if item["basis"] == Basis.CONFLICT:
                conflicts.append({"unit": doc["unit"], "item": n, "related": item["related"]})
                held.update(item["related"])

    # 번호가 잘못 붙어도 보류한 조건 전체 또는 그 조건 안의 고유한 분기를 인용했다면 보류한다.
    # 여러 조건이 공유하는 검사 한 줄로는 다른 분기까지 막지 않는다.
    anchors, exclusive = {}, {}
    if held:
        counts = Counter(line for row in requirements for line in _locations(row))
        for n in held:
            if 1 <= n <= len(requirements) and (refs := _locations(requirements[n - 1])):
                anchors.setdefault(min(refs), []).append((n, refs))
                for line in refs:
                    if counts[line] == 1:
                        exclusive[line] = (n, refs)
    by_line = conflict_references(requirements)
    missing = set(range(1, len(requirements) + 1))
    for route in coverage:
        if route.get("status") == Disposition.COVERED and route.get("owner"):
            missing.difference_update(route["related"])
    for doc in documents:
        for item in doc["items"]:
            dependencies = held.intersection(item["related"])
            cited = _locations(item)
            for location in cited:
                dependencies.update(by_line.get(location, ()))
                dependencies.update(n for n, refs in anchors.get(location, ()) if refs <= cited)
                if location in exclusive:
                    number, evidence = exclusive[location]
                    if cited <= evidence:
                        dependencies.add(number)
            item["held_for"] = sorted(dependencies)
            item["held"] = bool(dependencies) or item["basis"] in uncertain
            missing.difference_update(item["related"])
    if not pending:
        recover_observations(documents, coverage, requirements, missing, held)
    comparison = {"missing_links": list(_missing_links(documents, coverage)), "conflicts": conflicts}
    return comparison, sorted(missing), held


def recover_observations(documents, coverage, requirements, missing, held):
    """선별했지만 상세 응답에서 빠진 직접 관찰만 원래 근거와 함께 복원한다."""
    eligible = {}
    owners = {}
    occupied = set()

    for number, item in enumerate(requirements, 1):
        if number in held:
            occupied.update(_locations(item))
    for doc in documents:
        for item in doc["items"]:
            occupied.update(_locations(item))
        for goal in doc["targets"]:
            route = coverage[goal["target"] - 1]
            for number in route["related"]:
                owners.setdefault(number, set()).add(doc["unit"])
                if not doc["path"] and goal["role"] in (Role.ARCHITECTURE, Role.CONTRACT):
                    eligible[number] = doc

    for number in sorted(missing - held):
        doc = eligible.get(number)
        if not doc or len(owners[number]) != 1:
            continue
        item = requirements[number - 1]
        refs = _locations(item)
        if (item["basis"] != Basis.OBSERVED or not refs or not refs.isdisjoint(occupied)
                or any(root != "code" for root, _, _ in refs)):
            continue
        # 원래 후보의 설명을 바꾸거나 코드 관찰을 채택한 정책으로 승격하지 않는다.
        doc["items"].append({**item, "related": [number], "held_for": [], "held": False,
                             "origin": "requirement_observation"})
        occupied.update(refs)
        missing.remove(number)
