"""로컬 터미널에서만 과거 설명을 고르고, 추가 전송을 한 번 승인받는다."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from ..codex import analysis
from ..errors import Problem
from ..platforms.windows.ownership import analysis_ownership
from ..projects.git import GitQuery
from ..wiki import commit_notes, manuscript
from ..wiki.mapping import Role
from ..wiki.changes import private_text
from ..wiki.history import read_descriptions
from ..wiki.requirements import valid_statement
from .reconstruction_plan import print_model
from .requirements import check_environment, confirm_transfer


def _pick(label, options, *, single=False):
    for index, name in enumerate(options, 1):
        print(f"  {index}. {name}")
    print(f"{label} 번호" + ("" if single else " (여러 개는 공백으로 구분)") +
          " [Enter=취소]: ", end="", flush=True)
    answer = sys.stdin.readline().strip()
    if answer.casefold() in ("", "n", "no", "q"):
        raise Problem("user_cancelled", "선택을 취소했습니다. 설명을 전송하지 않았습니다.", 4)
    values = answer.split()
    if ((single and len(values) != 1)
            or any(not n.isascii() or not n.isdigit() or len(n) > len(str(len(options)))
                   or not 1 <= int(n) <= len(options) for n in values)):
        raise Problem("invalid_selection", "표시된 번호를 선택하세요. 전송 없이 취소했습니다.", 2)
    return sorted({int(n) - 1 for n in values})


def _select(root, changes, rows):
    row = rows[0]
    if len(rows) > 1:
        index, = _pick("결정 문서", [f"{r['scope']} · {r['path'] or '새 후보'}" for r in rows], single=True)
        row = rows[index]
    revisions = {}
    for part in changes.parts:
        revisions.setdefault(part["commit"], set()).add(part["file"])
    print("원래 범위에서 변경을 확인한 커밋입니다. 이 단계는 설명을 로컬에서만 엽니다.")
    options = [f"{rev[:12]} · {', '.join(sorted(files))}" for rev, files in revisions.items()]
    indexes = _pick("살펴볼 커밋", options)
    keys = list(revisions)
    messages = read_descriptions(GitQuery(root), [keys[i] for i in indexes])
    lines = [(key, number, line) for key, body in messages.items()
             for number, line in enumerate(body.splitlines(), 1)
             if valid_statement(line) and not private_text(line)]
    if not lines:
        raise Problem("description_unavailable", "전송할 수 있는 설명 줄이 없습니다. 기존 후보는 유지했습니다.", 3)
    print("커밋 설명은 신뢰할 수 없는 자료입니다. 다른 주제나 개인정보가 섞인 줄은 제외하세요.")
    chosen = _pick("보낼 설명 줄", [f"{key[:12]} · {n}행 · {line}" for key, n, line in lines])
    return row, commit_notes.select(row, [lines[i] for i in chosen], changes.parts)


def run(args, connection, session, choice, inputs, task, result):
    store = session.store
    entry = task.record
    sources = inputs.materials.sources
    rows = []
    if entry.documents_requested:
        destinations = {(r["scope"], source["path"]) for source in sources if source["root"] == "wiki"
                        for r in source["references"] if r["role"] == Role.DECISION}
        if not inputs.choices or not inputs.choices.unavailable:
            for scope, files in manuscript.destinations(sources, vars(task.scope), True).items():
                if Role.DECISION in files:
                    destinations.add((scope, files[Role.DECISION]))
        rows = [{"target": n, "scope": scope, "role": Role.DECISION, "path": path}
                for n, (scope, path) in enumerate(sorted(destinations), 1)]
    if not inputs.changes or not inputs.changes.parts or not rows:
        raise Problem("no_commit_notes", "현재 기록에 보강할 결정 근거가 없습니다. --review로 선택한 문서와 "
                      "남은 분석, 허용한 이력을 확인하세요.", 3)
    steps = store.documents(entry)
    row, selection = _select(store.root, inputs.changes, rows)
    prompt = selection.prompt(row)
    with TemporaryDirectory(prefix="oneploom-analysis-") as folder:
        directory = Path(folder).resolve(strict=True)
        policy = analysis.inspect_policy(session.installation, session.options, store.root, connection.wiki_root,
                                         directory, choice["model"])
        conditions = [entry.input_ref, row["target"], choice["model"], choice["effort"],
                      choice["authentication"], session.context.account_key if session.context else None, policy.fingerprint]
        ref = manuscript.request_ref(conditions, commit_notes.SCHEMA, prompt)
        previous = next((s for s in steps.values() if s.input_ref == ref), None)
        if previous and previous.result is not None:
            result.update(message="같은 설명의 검토 결과를 재사용했습니다. 추가 분석은 없습니다.")
            return result
        if bool(previous) != args.retry:
            raise Problem("note_retry_required", "응답 미확인 시에만 실행 종료와 비용을 확인하고 같은 선택에 "
                          "--retry를 붙이세요. 새 전송은 없었습니다.", 3)
        unit = previous.unit if previous else max(steps, default=0) + 1
        print_model(choice)
        print("공통 지침: " + (", ".join(policy.instructions) or "없음"))
        print("선택한 설명과 해당 커밋의 허용된 변경 줄만 별도 분석합니다. 추가 토큰이 들고 한도에 걸릴 수 있습니다.")
        for source in selection.sources:
            print(f"  {source['root']}/{source['path']} · {source['first']}행부터 {len(source['text'].splitlines())}줄")
        print("후보는 로컬에 저장됩니다. WIKI 반영은 별도입니다.")
        if not confirm_transfer(policy, "이번 한 번만 전송할까요?"):
            raise Problem("user_cancelled", "설명 전송을 취소했습니다. 기존 후보를 유지했습니다.", 4)
        with analysis_ownership(entry.source_ref):
            check_environment(args, session, connection, directory, policy, choice)
            inputs.check_current(store.root, connection, task.scope.features)
            if store.documents(entry) != steps or store.load(entry)["feedback"].reference != task.reference:
                raise Problem("analysis_changed", "분석 기록이 바뀌었습니다. 다시 검토하세요.", 3)
            step = store.reserve_document(entry, unit, ref, previous)
            response, usage = analysis.analyze(session.installation, session.options, directory, choice,
                                               commit_notes.SCHEMA, prompt)
            candidate = selection.verify(response)
            store.complete_document(entry, step, candidate, usage, document_count=None)
            inputs.check_current(store.root, connection, task.scope.features)
    print(f"설명 보강 분석 1회 · 입력 {(usage or {}).get('input_tokens', '미확인')} · "
          f"출력 {(usage or {}).get('output_tokens', '미확인')} 토큰")
    result["message"] = (f"변경 이유 후보 {len(candidate['items'])}건을 검토 기록에 추가했습니다. "
                         f"Codex에서 $oneploom-reconstruct --review {entry.id} 뒤에 결정 문서 보강을 요청하세요."
                         if candidate["items"] else "선택한 설명에서 직접 근거를 확인하지 못했습니다. 기존 후보는 유지했습니다.")
    return result
