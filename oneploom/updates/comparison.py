"""프로젝트 설치 기록, 현재 파일과 선택한 배포본을 쓰기 전에 대조한다."""

import ast
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath

from ..errors import Problem
from ..harness import FOLLOWUP_HANDLER as HANDLER
from ..releases.versions import version_key
from ..harness import bundle, hook_edits, hooks
from ..harness.integration import read_source
from ..plans.validation import json_object
from .merge import conflict, merge, merge_instructions, text
from .origin import Origin, origin, upgrade_available


OPERATION = "project.update"
DETACH = "project.detach"
HOOKS = ".codex/hooks.json"
CONFIG = ".codex/config.toml"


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
    instruction_review: tuple[str, str] | None = None

    def units(self):
        # 선택 기능도 기본 하네스의 고지를 공유한다. 해제할 때는 선택 기능부터 걷어 낸다.
        groups = ("harness", "git", "explainers")
        removing = self.operation == DETACH
        for group in reversed(groups) if removing else groups:
            names = sorted(name for name in self.after if unit(name) == group)
            if bundle.NOTICE in names:
                names.remove(bundle.NOTICE)
                names.insert(len(names) if removing else 0, bundle.NOTICE)
            if names:
                yield group, names

    def details(self):
        # 중단된 요청도 같은 비교 기록을 사용한다. 각 설치의 원본은 binding에서 확인한다.
        scope = {"binding": self.origin.binding, "previous": self.origin.newest_version, "release": self.release,
                 "inputs": self.observed, "source_sha256": sha256(json_object(self.source).encode()).hexdigest(),
                 "outputs": {name: sha256(body).hexdigest() if body is not None else None
                             for name, body in self.after.items()}}
        if self.instruction_review:
            scope["reviewed_template_sha256"] = sha256(self.origin.template).hexdigest()
        return scope


def _hooks(basis, body, config):
    value, registered = hooks.settings(body, config)
    if hooks.missing(registered):
        raise conflict(HOOKS, "기존 복구 연결에 빠진 조건이 있습니다. TOML과 JSON을 확인하세요.")
    positions = {}
    for event, old in basis.hook_entries.items():
        entries = value.get("hooks", {}).get(event, [])
        if entries.count(old) != 1 or old not in registered.get(event, []):
            raise conflict(HOOKS, f"{event} 연결이 변경됐습니다. 호출 규격을 확인하세요.")
        positions[event] = entries.index(old)
        registered[event].remove(old)
    # 팀이 맡던 조건까지 새 배포본의 전체 패턴으로 덮지 않는다.
    expected = hooks.missing(registered, owned=positions)
    if expected.keys() != positions.keys():
        raise conflict(HOOKS, "기존 설치와 새 배포본에서 맡을 복구 조건이 다릅니다.")
    changes = []
    for event, index in positions.items():
        old, new = basis.hook_entries[event], expected[event]
        if old["hooks"] != new["hooks"]:
            raise conflict(HOOKS, f"{event}의 명령이 달라졌습니다. 변경된 명령을 검토하세요.")
        if old["matcher"] != new["matcher"]:
            changes.append((("hooks", event, index, "matcher"), new["matcher"]))
    return (hook_edits.edit(body, changes) if changes else body), expected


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
    if version_key(release.version) < version_key(basis.newest_version):
        raise Problem("update_older_release", f"이미 설치한 구성 중 {basis.newest_version} 버전이 있습니다. "
                      "같은 버전 또는 이후 릴리스를 선택하세요.", 3)
    selected = bundle.assets(explainers=bundle.EXPLAINER in basis.assets,
                             git=any(name in basis.assets for name in bundle.GIT_SKILLS.values()))
    template = bundle.instructions().replace(b"\r\n", b"\n").strip()
    observed, bodies = {}, {}
    for name in (*basis.assets, HOOKS, CONFIG, "AGENTS.override.md", "AGENTS.md"):
        observed[name], bodies[name] = read_source(root, name)
    if upgrade_available(basis.versions, release.version):
        observed[bundle.NOTICE], bodies[bundle.NOTICE] = read_source(root, bundle.NOTICE)
    if pending:
        # 중단 후 현재 파일을 새 사용자 편집으로 섞지 않는다. 실제 대조는 실행 직전에 한 번 더 한다.
        for name, original in pending.images.items():
            expected = pending.details["inputs"].get(name)
            if name == bundle.NOTICE and name in bodies and expected is None and original == b"":
                # 없는 상태에서 시작한 파일이다. 현재 파일의 소유와 실제 반영은 재개 시 대조한다.
                observed[name], bodies[name] = None, None
                continue
            if (name not in bodies or not expected or sha256(original).hexdigest() != expected["sha256"]):
                raise Problem("update_image_invalid", "직전 파일 사본이 계획과 일치하지 않습니다. 기록을 보존해 주세요.", 3)
            bodies[name], observed[name] = original, expected
    active = "AGENTS.override.md" if bodies["AGENTS.override.md"] is not None else "AGENTS.md"
    if active != basis.instructions:
        raise conflict(active, "우선 지침이 달라졌습니다. 실제 사용할 지침을 확인하세요.")
    instructions, rules = merge_instructions(active, basis.template, bodies[active], template, managed=basis.managed_block)
    proposed = {active: instructions}
    proposed[HOOKS], hooks = _hooks(basis, bodies[HOOKS], bodies[CONFIG])
    if bundle.NOTICE in bodies:
        notice = bundle.notice(bodies[bundle.NOTICE])
        if observed[bundle.NOTICE] is None:
            proposed[bundle.NOTICE] = notice
            bodies[bundle.NOTICE] = b""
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
    base_version = basis.versions["harness"]
    changed_source = any(basis.versions.get(unit(name), base_version) == release.version and selected[name] != previous
                         for name, previous in basis.assets.items())
    if changed_source or (release.version == base_version and (rules or active in changes or HOOKS in changes)):
        raise Problem("update_source_mismatch", "같은 버전의 배포 원본이 다릅니다. 설치 출처와 선택한 ZIP을 확인해 주세요.", 3)
    return Comparison(basis, release.options, source, observed, {k: bodies[k] for k in changes}, changes,
                      instruction_review=rules)
