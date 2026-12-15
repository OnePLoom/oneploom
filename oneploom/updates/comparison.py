"""프로젝트 설치 기록, 현재 파일과 선택한 배포본을 쓰기 전에 대조한다."""

import ast
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import PurePosixPath

from ..errors import Problem
from ..releases.versions import version_key
from ..harness import bundle
from ..harness.integration import read_source
from ..plans.validation import json_object
from ..projects.config import parse_json
from .merge import conflict, merge, text
from .origin import Origin, origin


OPERATION = "project.update"
DETACH = "project.detach"
HOOKS = ".codex/hooks.json"
CONFIG = ".codex/config.toml"
HANDLER = "oneploom/followup.py"


def unit(name):
    # 기본 스킬·지침·처리기는 서로를 호출한다. 선택 설치한 확장끼리는 호출하지 않는다.
    if name in bundle.GIT_SKILLS.values():
        return "git"
    if name == bundle.EXPLAINER:
        return "explainers"
    return "harness"


@dataclass(frozen=True)
class Comparison:
    origin: Origin
    release: dict
    source: dict
    observed: dict
    before: dict
    after: dict
    operation: str = OPERATION

    def details(self):
        return {"binding": self.origin.binding, "previous": self.origin.version, "release": self.release,
                "inputs": self.observed, "source_sha256": sha256(json_object(self.source).encode()).hexdigest(),
                "outputs": {name: sha256(body).hexdigest() if body is not None else None
                            for name, body in self.after.items()}}


def _instructions(basis, body, template):
    name = basis.instructions
    if not body or not body.strip():
        raise conflict(name, "활성 지침을 확인할 수 없습니다.")
    if not basis.managed_block:
        if template != basis.template:
            raise conflict(name, "기존 규칙에 맞춰 통합한 지침입니다. 새 필수 동작과 의미를 대조해야 합니다.")
        return body
    begin, end = bundle.BEGIN.encode(), bundle.END.encode()
    if body.count(begin) != 1 or body.count(end) != 1 or body.index(begin) >= body.index(end):
        raise conflict(name, "설치한 지침 구간이 이동했거나 누락됐습니다.")
    i, j = body.index(begin), body.index(end) + len(end)
    return body[:i] + merge(name, basis.template, body[i:j], template) + body[j:]


def _hooks(basis, body, config):
    if bundle.hooks(body, config) != body:
        raise conflict(HOOKS, "필수 이벤트의 기존 연결이 없습니다. TOML과 JSON에서 연결을 확인하세요.")
    new = parse_json(bundle.hooks(None, None).decode())["hooks"]
    installed = basis.hook_entries
    entries = parse_json(body.decode("utf-8-sig")).get("hooks", {}) if body else {}
    result = body
    for event, old in installed.items():
        if event not in new or entries.get(event, []).count(old) != 1:
            raise conflict(HOOKS, f"{event} 연결이 변경됐습니다. 호출 규격을 확인하세요.")
        group = new[event][0]
        if group != old:
            # 사용자 JSON 전체를 다시 직렬화하지 않는다. 원래 생성한 구간 하나만 치환한다.
            def fragment(value):
                return json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n      ").encode()
            # 계획의 키 정렬 순서와 프로젝트 JSON의 실제 표현 순서는 다를 수 있다.
            original = next(entry for entry in entries[event] if entry == old)
            previous, candidate = fragment(original), fragment(group)
            if b"\r\n" in result:
                previous = previous.replace(b"\n", b"\r\n")
                candidate = candidate.replace(b"\n", b"\r\n")
            if result.count(previous) != 1:
                raise conflict(HOOKS, f"{event}의 원래 등록 구간을 구별할 수 없습니다.")
            result = result.replace(previous, candidate)
    return result, {event: new[event][0] for event in installed}


def validate_asset(name, body):
    if name == HANDLER:
        try:
            tree = ast.parse(body)
            compile(tree, name, "exec")
        except (SyntaxError, ValueError, RecursionError) as error:
            raise conflict(name, "처리기 문법을 확인하세요.") from error
        if not any(isinstance(node, ast.FunctionDef) and node.name == "main"
                   and len(node.args.args) == 2 for node in tree.body):
            raise conflict(name, "복구 처리기의 main 진입을 확인하세요.")
    elif name.endswith("/SKILL.md"):
        header = body.decode("utf-8-sig").splitlines()
        if not header or header[0] != "---" or "---" not in header[1:]:
            raise conflict(name, "스킬의 머리말을 확인하세요.")
        fields = header[1:header.index("---", 1)]
        if ([line for line in fields if line.startswith("name:")] != ["name: " + PurePosixPath(name).parent.name]
                or not any(s.startswith("description:") and s.split(":", 1)[1].strip() for s in fields)):
            raise conflict(name, "스킬의 이름 또는 설명이 일치하지 않습니다.")


def compare(root, release, *, pending=None):
    basis = origin(root)
    if version_key(release.version) < version_key(basis.version):
        raise Problem("update_older_release", "설치 기준보다 오래된 배포본입니다. 같은 버전 또는 이후 릴리스를 선택하세요.", 3)
    selected = bundle.assets(explainers=True, git=True)
    template = bundle.instructions().replace(b"\r\n", b"\n").strip()
    observed, bodies = {}, {}
    for name in (*basis.assets, HOOKS, CONFIG, "AGENTS.override.md", "AGENTS.md"):
        observed[name], bodies[name] = read_source(root, name)
    if pending:
        # 중단 후 현재 파일을 새 사용자 편집으로 섞지 않는다. 실제 대조는 실행 직전에 한 번 더 한다.
        for name, original in pending.images.items():
            expected = pending.details["inputs"].get(name)
            if (name not in bodies or not expected or sha256(original).hexdigest() != expected["sha256"]):
                raise Problem("update_image_invalid", "직전 파일 사본이 계획과 일치하지 않습니다. 기록을 보존해 주세요.", 3)
            bodies[name], observed[name] = original, expected
    active = "AGENTS.override.md" if bodies["AGENTS.override.md"] is not None else "AGENTS.md"
    if active != basis.instructions:
        raise conflict(active, "우선 지침이 달라졌습니다. 실제 사용할 지침을 확인하세요.")
    proposed = {active: _instructions(basis, bodies[active], template)}
    proposed[HOOKS], hooks = _hooks(basis, bodies[HOOKS], bodies[CONFIG])
    for name, previous in basis.assets.items():
        current = bodies[name]
        if current is None:
            raise conflict(name, "설치한 파일이 없거나 이동했습니다. 자동으로 다시 만들지 않습니다.")
        proposed[name] = merge(name, previous, current, selected[name])
        validate_asset(name, proposed[name])
    changes = {k: v for k, v in proposed.items() if v != bodies[k]}
    for name, content in changes.items():
        text(name, bodies[name])
        text(name, content)
    source = {"assets": {k: selected[k].decode() for k in basis.assets}, "hooks": hooks,
              "template": template.decode(), "managed_block": basis.managed_block,
              "installations": sorted(basis.binding["installations"])}
    if release.version == basis.version and (changes or any(selected[k] != v for k, v in basis.assets.items())):
        raise Problem("update_source_mismatch", "같은 버전의 배포 원본이 다릅니다. 설치 출처와 선택한 ZIP을 확인해 주세요.", 3)
    return Comparison(basis, release.options, source, observed, {k: bodies[k] for k in changes}, changes)
