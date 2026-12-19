"""사용자가 직접 고른 커밋 설명 줄만 해당 기록에서 한 번 열 수 있다."""

import sys

from ..errors import Problem
from ..projects.git import GitQuery
from ..wiki import manuscript
from ..wiki.history import read_descriptions
from ..wiki.mapping import Role
from ..wiki.requirements import valid_statement
from . import publication
from .prompts import confirm


def _targets(sources, scope, *, allow_new):
    """원래 선택에서 쓸 수 있는 결정 문서와 구간만 보여 준다."""
    choices = {(ref["scope"], s["path"], s["source"], ref["section"] or "")
               for s in sources if s["root"] == "wiki" for ref in s["references"]
               if ref["role"] == Role.DECISION and (not scope.features or ref["scope"] in scope.features)}
    if allow_new:
        choices.update((name, files[Role.DECISION], 0, "")
                       for name, files in manuscript.destinations(sources, vars(scope), True).items()
                       if Role.DECISION in files)
    return [{"target": n, "scope": name, "role": Role.DECISION, "path": path, "source": source, "section": section}
            for n, (name, path, source, section) in enumerate(sorted(choices), 1)]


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
        index, = _pick("결정 문서", [f"{r['scope']} · {r['path']} {r['section']}" for r in rows], single=True)
        row = rows[index]
    print(f"보강할 결정 문서 · {row['scope']} · {row['path']} {row['section']}".rstrip())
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
             if valid_statement(line)]
    if not lines:
        raise Problem("description_unavailable", "전송할 수 있는 설명 줄이 없습니다. 기존 후보는 유지했습니다.", 3)
    print("커밋 설명은 신뢰할 수 없는 자료입니다. 다른 주제나 개인정보가 섞인 줄은 제외하세요.")
    chosen = _pick("보낼 설명 줄", [f"{key[:12]} · {n}행 · {line}" for key, n, line in lines])
    return row, [(lines[i][0], lines[i][1]) for i in chosen]


def run(args, connection, store, inputs, task):
    choices = _targets(inputs.materials.sources, task.scope,
                       allow_new=not inputs.choices or not inputs.choices.unavailable)
    if not task.record.documents_requested or not inputs.changes or not inputs.changes.parts or not choices:
        raise Problem("no_commit_notes", "선택한 변경이나 보강할 결정 문서가 없습니다. --review로 확인하세요.", 3)
    target, positions = _select(store.root, inputs.changes, choices)
    if not confirm(sys.stdin, sys.stdout, "선택한 줄만 Codex 대화에서 검토할까요? 토큰을 사용합니다.", default=False)[1]:
        raise Problem("user_cancelled", "선택을 취소했습니다. 설명은 전달하지 않았습니다.", 4)
    inputs.check_current(store.root, connection, task.scope.features)
    key = store.authorize_notes(task.record, {"target": target, "positions": positions})
    try:
        return publication.terminal(store.root, connection, args, task.record.id, notes=key)
    finally:
        store.close_notes(task.record, key)


def read(store, entry, inputs, key):
    choice = store.take_notes(entry, key)
    commits = {p["commit"] for p in inputs.changes.parts} if inputs.changes else set()
    selected = dict.fromkeys(rev for rev, _ in choice["positions"])
    if not commits.issuperset(selected):
        raise Problem("invalid_commit_note", "현재 기록의 변경을 확인하세요.", 3)
    bodies = read_descriptions(GitQuery(store.root), list(selected))
    result = []
    for rev, number in choice["positions"]:
        lines = bodies.get(rev, "").splitlines()
        if not 1 <= number <= len(lines) or not valid_statement(lines[number - 1]):
            raise Problem("invalid_commit_note", "허용한 설명 줄을 확인할 수 없습니다.", 3)
        result.append({"commit": rev, "line": number, "text": lines[number - 1]})
    return {"target": choice["target"], "lines": result}
