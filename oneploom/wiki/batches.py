"""큰 분석의 원문 경계와 결과 통합. 경로나 이전 응답으로 선택 범위를 확대하지 않는다."""

from dataclasses import replace
import json

from ..errors import Problem
from . import citations, configuration, details, features, requirements


# 모델의 문맥 크기로 간주하지 않는다. 원문 외에 지시, 출력, 근거 좌표를 위한 여유를 둔다.
SOURCE_BYTES = 96 * 1024
SOURCE_COUNT = 48
PROMPT_BYTES = 160 * 1024
REQUIREMENTS = -1
_INSTRUCTION = """현재 묶음에 있는 원문과 근거 번호만 사용하세요. 다른 묶음의 내용을 추측하지 마세요.
근거가 전혀 없는 묶음에서는 요구나 문장 배열을 비워 두세요. 다른 묶음에 있는 문서의 소유권을 정하지 마세요.
"""


def _large():
    return Problem("split_required", "한 줄 또는 근거 목록이 분석 한도를 넘었습니다. "
                   "원문을 자르지 않았습니다. 긴 생성 파일을 제외하거나 --scope로 범위를 좁히세요.", 3)


def _size(source):
    size = len(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode()) + 1
    # 분할이 이미 필요한 큰 원문은 조각을 나눌 때만 번호를 센다.
    if size <= SOURCE_BYTES:
        size += sum(len(prefix) for prefix, _ in citations.numbered_lines(source))
    return size


def _segments(source, capacity):
    if _size(source) <= capacity:
        yield source
        return
    # 한 줄을 자르면 원문 인용을 확인할 수 없다. 줄바꿈과 첫 줄 번호를 그대로 유지한다.
    budget = capacity - _size(dict(source, text="")) - 16
    first, size, lines = source["first"], 0, []
    for prefix, line in citations.numbered_lines(source):
        cost = len(prefix) + len(json.dumps(line, ensure_ascii=False).encode()) - 2
        if lines and size + cost > budget:
            yield dict(source, text="".join(lines), first=first)
            first, size, lines = first + len(lines), 0, []
        if cost > budget:
            # 공통 자료를 빼면 들어가는 줄은 원문 그대로 별도 묶음에서 처리한다.
            single = dict(source, text=line, first=first)
            if _size(single) > SOURCE_BYTES:
                raise _large()
            yield single
            first += 1
            continue
        size += cost
        lines.append(line)
    if lines:
        yield dict(source, text="".join(lines), first=first)


def partition(sources):
    """같은 경로와 설정 사용처를 가깝게 놓고, 짧은 공통 문서는 남는 공간에서만 함께 본다."""
    sizes = {s["source"]: _size(s) for s in sources}
    if len(sources) <= SOURCE_COUNT and sum(sizes.values()) <= SOURCE_BYTES:
        return [sources]
    links = configuration.connections(sources)
    by_number = {s["source"]: s for s in sources}
    common = [s for s in sources if s["root"] == "wiki" and any(
        ref["role"] == "requirements" or ref["scope"] == "common" for ref in s["references"])]
    if len(common) > SOURCE_COUNT // 4 or sum(sizes[s["source"]] for s in common) > SOURCE_BYTES // 4:
        common = []
    shared = {s["source"] for s in common}
    remaining = set(by_number) - shared
    ordered = []
    for number in by_number:
        if number in remaining:
            group = [number, *sorted(remaining.intersection(links.get(number, ())))]
            ordered.extend(by_number[n] for n in group)
            remaining.difference_update(group)
    batches, group = [], []
    included_common = False
    reserve = sum(sizes[n] for n in shared)
    size = reserve
    for source in ordered:
        for part in _segments(source, SOURCE_BYTES - reserve):
            cost = _size(part)
            if group and (size + cost > SOURCE_BYTES or len(group) + len(common) >= SOURCE_COUNT
                          or group[-1]["source"] == part["source"]):
                batches.append(group + common)
                included_common = True
                group, size = [], reserve
            if cost + reserve > SOURCE_BYTES:
                batches.append([part])
                continue
            group.append(part)
            size += cost
    if group:
        batches.append(group + common)
    elif common and not included_common:
        batches.append(common)
    return batches


def _visible(saved, sources):
    visible = {s["source"]: requirements.source_lines(s) for s in sources}
    return [n for n, item in enumerate(saved["items"], 1)
            if any(ref["line"] in visible.get(ref["source"], ()) for ref in item["evidence"])]


def local_goals(goals, sources):
    numbers = {s["source"] for s in sources}
    return [dict(g, existing=[n for n in g["existing"] if n in numbers]) for g in goals]


def prompt(sources, *, prior=None, work=None, job=None):
    if work is None:
        body = requirements.Materials(sources).prompt(recheck=prior, part=True)
    elif job is None:
        body = details.route_prompt(local_goals(work.goals, sources), sources, work.saved,
                                    numbers=_visible(work.saved, sources), discover=work.discover)
    else:
        related = sorted(set(job.related).intersection(_visible(work.saved, sources)))
        body = replace(job, sources=sources, related=related).prompt(work.saved)
    result = _INSTRUCTION.encode() + body
    if len(result) > PROMPT_BYTES:
        raise _large()
    return result


def check(response, sources, *, work=None, job=None):
    """전역 번호를 유지하되 현재 묶음에 실제로 보낸 줄에서만 인용을 받는다."""
    if work is None:
        if response != {"items": [], "source_checks": []}:
            requirements.review(response, {s["source"]: s for s in sources})
        return requirements.record(response, None)
    allowed = {s["source"] for s in sources}
    visible = set(_visible(work.saved, sources))
    if job is not None:
        related = sorted(visible.intersection(job.related))
        return details.check_document(response, replace(job, sources=sources, related=related))
    goals = local_goals(work.goals, sources)
    coverage, _ = details.plan(response, goals, work.sources, work.saved, validate_only=True)
    if work.discover:
        features.check(response.get("features"), visible)
    elif "features" in response:
        raise Problem("invalid_document_candidate", "선택한 원본의 기능을 바꿀 수 없습니다.", 3)
    for row in coverage:
        if (not set(row["sources"]) <= allowed or not set(row["related"]) <= visible
                or row["owner"] and row["owner"] not in allowed):
            raise Problem("invalid_document_candidate", "묶음 밖의 문서 또는 요구를 참조했습니다.", 3)
    return response


def combine_items(parts, *, document=False):
    """같은 근거와 문장만 합치고, 묶음 안의 요구 번호를 최종 번호로 바꾼다."""
    items, checks, indexes = [], [], {}
    for part in parts:
        mapping = {}
        for n, item in enumerate(part["items"], 1):
            key = (item["basis"], item["statement"], tuple(sorted(
                (r["source"], r["line"]) for r in item["evidence"])))
            if key not in indexes:
                items.append(item.copy())
                indexes[key] = len(items)
            elif document:
                old = items[indexes[key] - 1]
                old["related"] = sorted(set(old["related"]).union(item["related"]))
            mapping[n] = indexes[key]
        for check in part.get("source_checks", ()):
            related = sorted({mapping[n] for n in check["related"]})
            updated = dict(check, related=related)
            if updated not in checks:
                checks.append(updated)
    return {"items": items} if document else {"items": items, "source_checks": checks}


def combine_routes(parts, goals, sources):
    """대상마다 한 작업으로 환원한다. 서로 다른 소유 문서를 임의로 결정하지 않는다."""
    routes = []
    # 같은 대상 전체가 보류된 묶음은 다른 묶음의 보강 제안으로 해제하지 않는다.
    ranks = ["insufficient", "covered", "needed", "blocked"]
    grouped = {g["target"]: [] for g in goals}
    for part in parts:
        for row in part["routes"]:
            grouped[row["target"]].append(row)
    for goal in goals:
        rows = grouped[goal["target"]]
        best = max(rows, key=lambda r: ranks.index(r["status"]))
        owners = {r["owner"] for r in rows if r["owner"]} | set(goal["existing"])
        paths = {sources[n - 1]["path"] for n in owners}
        merged = dict(best, owner=min(goal["existing"] or owners, default=0),
                      standalone=any(r["standalone"] for r in rows))
        for field in ("sources", "related"):
            merged[field] = sorted({n for r in rows for n in r[field]})
        if len(paths) > 1:
            merged.update(status="blocked", owner=min(goal["existing"], default=0),
                          reason="묶음마다 소유 문서가 다릅니다. 기존 문서의 역할을 확인하세요.")
        routes.append(merged)
    result = {"routes": routes}
    if any("features" in part for part in parts):
        result["features"] = features.combine(parts)
    return result
