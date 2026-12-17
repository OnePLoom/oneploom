"""한 번 허용한 범위에서 필요한 문서만 차례로 분석하고 이미 받은 결과를 재사용한다."""

from dataclasses import dataclass
from hashlib import sha256
import json

from ..errors import Problem
from ..wiki import commit_notes, detail_review, details, features
from . import part_analysis


def authorization(ref, goals, steps, limit):
    # 착수량을 바꾸거나 이미 사용한 번호로 다음 묶음을 시작할 수 없다.
    progress = [(n, step.input_ref, step.attempts, step.result is not None) for n, step in sorted(steps.items())]
    contract = ["documents", ref, goals, details.ROUTING, details.DISCOVERY, details.DOCUMENT, limit, progress]
    return sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()


def _inconsistent():
    return Problem("document_analysis_changed", "기존 문서 선별과 현재 입력을 대조할 수 없습니다. "
                   "원래 범위와 분석 기록을 확인하세요. 자동 재전송하지 않습니다.", 3)


@dataclass(frozen=True)
class Request:
    number: int
    schema: dict
    prompt: bytes
    job: details.Job | None = None
    groups: list | None = None


class Work:
    def __init__(self, goals, sources, saved, entry, steps):
        self.sources = sources
        self.saved = saved
        self.entry = entry
        self.steps = steps
        self.goals = goals
        self.discover = (len(saved["items"]) > 1 and all(g["scope"] == "common" for g in goals)
                         and not any(s["root"] == "wiki" for s in sources))
        self.features = []
        self.started = []
        self.calls = []
        self.coverage = []
        self.requests = {}
        if goals:
            self.requests[0] = None
        if 0 in steps and steps[0].result:
            self._select(steps[0].result["candidate"])
        for number, step in steps.items():
            if number > len(goals):
                if not self.coverage or self.remaining():
                    raise _inconsistent()
                continue
            if number not in self.requests or self.reference(self._request(number)) != step.input_ref:
                raise _inconsistent()

    def _select(self, candidate):
        self.coverage, jobs = details.plan(candidate, self.goals, self.sources, self.saved)
        if self.discover:
            features.check(candidate.get("features"), range(1, len(self.saved["items"]) + 1))
            self.features = features.combine([candidate])
        elif "features" in candidate:
            raise _inconsistent()
        for job in jobs:
            self.requests[job.number] = job

    def _request(self, number):
        # 아직 착수하지 않는 모든 문서의 원문 묶음을 메모리에 복제하지 않는다.
        job = self.requests[number]
        schema, body, groups = part_analysis.prepare(job.sources if job else self.sources, work=self, job=job)
        return Request(number, schema, body, job, groups)

    def reference(self, request):
        return details.request_ref(self.entry.input_ref, request.schema, request.prompt)

    def remaining(self):
        return [n for n in self.requests if n not in self.steps or not self.steps[n].result]

    def run(self, store, session, settings, send, *, retry, limit):
        # 선별 요청이 끝나면 유한한 작업 목록이 확정된다. 문서 응답은 새 작업을 만들 수 없다.
        if 0 in self.requests and (0 not in self.steps or not self.steps[0].result):
            self._execute(self._request(0), store, session, settings, send)
            if retry:
                return
        pending = self.remaining()
        for number in pending[:1 if retry else limit]:
            self._execute(self._request(number), store, session, settings, send)

    def _execute(self, request, store, session, settings, send):
        previous = self.steps.get(request.number)
        ref = self.reference(request)
        chat = session.chat if not self.started else None

        def reserve():
            step = store.reserve_document(self.entry, request.number, ref, previous, chat=chat, settings=settings)
            self.started.append(step.unit)
            return step

        step, response, usage = send(request, reserve)
        if request.job is None:
            self._select(response)
            candidate = response
        elif request.groups:
            details.check_document(response, request.job, stored=True)
            candidate = response
        else:
            candidate = details.check_document(response, request.job)
        count = len(self.requests) - 1 if request.job is None else None
        self.steps[step.unit] = store.complete_document(self.entry, step, candidate, usage, document_count=count)

    def summary(self, result):
        documents = []
        for number, job in self.requests.items():
            step = self.steps.get(number)
            if job is None or not step or not step.result:
                continue
            items = details.check_document(step.result["candidate"], job, stored=True)
            documents.append({"unit": number, "path": job.path, "targets": job.targets, "items": items,
                              "reused": number not in self.started, "usage": step.result["usage"]})
        pending = self.remaining()
        comparison, missing, held = detail_review.compare(documents, self.coverage, result, pending=pending)
        uncertain = [n for n in pending if n in self.steps]
        if uncertain:
            action = ("응답 미확인입니다. 실행 종료와 사용량을 확인하세요. 재전송을 원할 때만 "
                      "같은 범위 명령에 --retry를 붙여 한 건의 추가 비용에 동의하세요.")
        elif pending:
            action = "같은 범위 명령으로 남은 문서를 이어가세요. 한 번에 모두 처리하려면 --max-documents를 빼세요."
        else:
            action = "후보의 근거와 빠진 조건을 검토하세요. 상세 문서 저장이나 전체 복원 완료로 처리하지 않았습니다."
        summary = {"coverage": self.coverage, "documents": documents, "remaining": pending,
                   "run_usage": part_analysis.usage(self.calls),
                   "unconfirmed": uncertain, "started": self.started,
                   "routing_usage": self.steps[0].result["usage"] if self.coverage and self.steps[0].result else None,
                   "unlinked_requirements": missing, "comparison": comparison,
                   "action": action}
        if len(self.features) > 1:
            summary["features"] = self.features
        notes = [step for number, step in self.steps.items() if number > len(self.goals)]
        if notes:
            commit_notes.integrate(summary, notes, self.sources, held)
        return summary


def display_comparison(comparison, *, limit=None):
    gaps, conflicts = comparison["missing_links"], comparison["conflicts"]
    for gap in gaps[:limit]:
        print(f"상세 문서 {gap['unit']} · 연결 미확인 · 요구", *gap["requirements"])
    for conflict in conflicts[:limit]:
        label = f"상세 문서 {conflict['unit']} · 문장 {conflict['item']} · 충돌"
        if conflict["related"]:
            label += " · 영향받는 요구 " + ", ".join(map(str, conflict["related"]))
        print(label)


def display_empty(unit, roles):
    print(f"상세 문서 {unit} · {', '.join(roles)}에 복원할 문장이 없습니다. "
          "해당 범위의 원문과 요구사항을 대조해 빠진 내용이 있는지 확인하세요.")


def display(result):
    summary = result["details"]
    print("\n상세 문서 검토")
    labels = {"needed": "보강 대상", "covered": "기존 내용", "insufficient": "자료 부족", "blocked": "판단 보류"}
    for row in summary["coverage"]:
        print(f"  {row['scope']} / {row['role']} · {labels[row['status']]} · {row['reason']}")
    for document in summary["documents"]:
        roles = [goal["role"] for goal in document["targets"]]
        if not document["items"]:
            display_empty(document["unit"], roles)
            continue
        roles = ", ".join(roles)
        print(f"\n상세 문서 {document['unit']} · {document['path'] or roles} · " + ("기존 후보" if document["reused"] else "새 후보"))
        for number, item in enumerate(document["items"], 1):
            label = "보류" if item["held"] else "검토"
            if item.get("origin") == "requirement_observation":
                label = "첫 분석의 관찰로 보완"
            links = ", ".join(str(n) for n in item["related"])
            print(f"  [{number} · {label} · {item['basis']}] {item['statement']}" + (f" (요구 {links})" if links else ""))
            for ref in item["evidence"]:
                print(f"    {ref['root']}/{ref['path']}:{ref['line']}")
    comparison = summary["comparison"]
    display_comparison(comparison)
    if comparison["missing_links"]:
        print("선별한 요구와 위 문서의 근거를 대조하세요. 다른 문서의 문장을 자동 복사하지 않습니다.")
    affected = {n for conflict in comparison["conflicts"] for n in conflict["related"]}
    draft = result["feedback"]["draft"]
    affected.difference_update(draft["from_user"], draft["deferred"])
    if affected:
        edit = f"oneploom reconstruct --review {result['record']['id']} --edit" if result["saved_scope"] else "원래 범위의 --review --edit"
        print(f"현재 기준을 확정하려면 {edit}에서 정정 {min(affected)} <현재 기준>처럼 입력하세요.")
    if comparison["conflicts"] and result.get("applied_documents"):
        print("앞서 저장한 문서도 해당 조건을 확인하세요. 이미 반영한 부분은 자동 변경하지 않습니다.")
    if summary["unlinked_requirements"]:
        print("상세 후보와 직접 연결되지 않은 요구 번호:", *summary["unlinked_requirements"])
    if summary["remaining"]:
        print("선별 대기" if 0 in summary["remaining"] else f"남은 문서 {len(summary['remaining'])}개")
    usage = summary["run_usage"]
    if usage["requests"]:
        values = {k: "미확인" if v is None else f"{v:,}" for k, v in usage.items()}
        print(f"이번 분석 착수 {usage['requests']}회 · 입력 {values['input_tokens']} "
              f"(캐시 {values['cached_input_tokens']}) · 출력 {values['output_tokens']} 토큰")
    print(summary["action"])
