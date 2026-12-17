"""하나의 동의 범위에서만 분할 분석을 순서대로 실행하고 확인한 응답을 재사용한다."""

from hashlib import sha256
import sys

from ..errors import Problem
from ..wiki import batches, details, requirements
from ..wiki.part_store import Part


def _schema(sources, work, job):
    if work is not None and job is None:
        return details.DISCOVERY if work.discover else details.ROUTING
    return requirements.evidence_schema(details.DOCUMENT if job else requirements.SCHEMA, sources)


def prepare(sources, *, prior=None, work=None, job=None):
    schema = _schema(sources, work, job)
    groups = batches.partition(sources)
    if len(groups) == 1:
        if work is None:
            body = requirements.Materials(sources).prompt(recheck=prior)
        elif job:
            body = job.prompt(work.saved)
        else:
            body = details.route_prompt(work.goals, sources, work.saved, discover=work.discover)
        if len(body) > batches.PROMPT_BYTES:
            raise Problem("split_required", "요구 연결이 너무 많습니다. --scope로 범위를 좁히세요.", 3)
        return schema, body, None
    # 모든 묶음의 실제 입력을 동의에 묶되 메모리에 전체 전송문을 쌓지 않는다.
    if work is None:
        requirements.Materials(sources).require_code()
    fingerprint = sha256(b"sequential")
    for group in groups:
        body = batches.prompt(group, prior=prior, work=work, job=job)
        group_schema = _schema(group, work, job)
        fingerprint.update(details.request_ref("part", group_schema, body).encode())
    return schema, fingerprint.digest(), groups


def usage(calls):
    totals = {"requests": sum((call or {}).get("requests", 1) for call in calls)}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
        values = [(call or {}).get(key) for call in calls]
        totals[key] = sum(values) if all(type(n) is int and n >= 0 for n in values) else None
    return totals


def run(store, entry, groups, send, *, retry, prior=None, work=None, job=None):
    unit = batches.REQUIREMENTS if work is None else job.number if job else 0
    label = "요구사항" if work is None else f"문서 {job.number}" if job else "문서 선별"
    parts, calls = [], []
    total = len(groups)
    for n, group in enumerate(groups, 1):
        body = batches.prompt(group, prior=prior, work=work, job=job)
        group_schema = _schema(group, work, job)
        part = Part(entry.id, unit, n, total, details.request_ref(entry.input_ref, group_schema, body))
        saved = store.reserve_part(part, retry=retry)
        if saved is not None:
            parts.append(saved["candidate"])
            calls.append(saved["usage"])
            continue
        if sys.stderr and sys.stderr.isatty():
            print(f"기록 {entry.id} · {label} {n}/{total} · 이번 묶음 뒤 일시 정지하려면 다른 터미널에서 "
                  f"oneploom reconstruct --resume {entry.id} --pause", file=sys.stderr, flush=True)
        response, cost = send(group_schema, body)
        calls.append(cost)
        candidate = batches.check(response, group, work=work, job=job)
        pause = store.finish_part(part, {"candidate": candidate, "usage": cost})
        parts.append(candidate)
        if pause or retry and n < total:
            raise Problem("analysis_paused", f"기록 {entry.id} · {label} {n}/{total}까지 확인했습니다. "
                          "원래 명령으로 확인한 결과를 합치고 나머지를 이어가세요. --retry는 빼세요.", 3)
    if unit == 0:
        return batches.combine_routes(parts, work.goals, work.sources), usage(calls)
    result = batches.combine_items(parts, document=job is not None)
    return result, usage(calls)
