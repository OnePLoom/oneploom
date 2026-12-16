"""복원 전용 Codex 실행. 일반 시작/재개의 인수와 사용자의 설정 파일은 바꾸지 않는다."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

from ..errors import Problem
from ..harness import hooks
from ..platforms.windows.files import protected_file, observe_stream
from ..projects.config import parse_json
from ..wiki.screening import MAX_INPUT_BYTES, check_content, suspect_text
from .analysis_catalog import catalog_option, prepare_catalog
from .metadata import MetadataSession, listing


_DISABLED = ("shell_tool", "multi_agent", "multi_agent_v2", "apps", "view_image",
             "image_generation", "plugins", "goals", "memories")
_RESTRICTIONS = (*[arg for name in _DISABLED for arg in ("--disable", name)],
                 "-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0", "-c", "include_environment_context=false")


@dataclass(frozen=True)
class Policy:
    fingerprint: str
    instructions: tuple[str, ...]
    environment: str = ""


def _uncertain():
    return Problem("analysis_policy_unverified", "분석 위치에서 기존 Codex 정책, 공통 지침 또는 도구 제한을 확인하지 "
                   "못했습니다. 원문은 전송하지 않았습니다. 프로젝트와 선택한 프로필의 설정, 훅과 연결 도구를 "
                   "확인하세요. /hooks에서 실행 조건과 출처를 확인할 수 있습니다. --inspect로 로컬 점검은 계속할 수 있습니다.", 3)


def _common_file(root, wiki):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if not home.is_absolute():
        raise _uncertain()
    home = home.resolve(strict=True)
    if any(home.is_relative_to(p) for p in (root, wiki)):
        raise _uncertain()
    for name in ("AGENTS.override.md", "AGENTS.md"):
        path = home / name
        try:
            if path.lstat().st_size > MAX_INPUT_BYTES:
                raise _uncertain()
        except FileNotFoundError:
            continue
        with protected_file(path, read_shared=True) as stream:
            if os.fstat(stream.fileno()).st_size > MAX_INPUT_BYTES:
                raise _uncertain()
            observation, body = observe_stream(stream, path, read_content=True)
        if check_content(body):
            raise _uncertain()
        if body.decode("utf-8-sig").strip():
            return name, observation.sha256, body.decode("utf-8-sig")
    return None, None, ""


def _arguments(options):
    if options.profile is None:
        return (*options.query_arguments, *_RESTRICTIONS)
    return (*options.query_arguments, "--profile", options.profile, *_RESTRICTIONS)


def _check_project_hooks(host, root, project):
    """새 비대화형 분석에서 호출될 수 없는 사용자 훅만 별도로 구분한다."""
    events = {key.casefold(): key for key in hooks.HOOKS}
    possible = {"SessionStart": {"startup", "compact"}, "PreCompact": {"auto"}, "PostCompact": {"auto"}}
    entries = listing(host, root, "hooks")
    inline = Counter()
    registered = {}
    for item in entries:
        if item["enabled"] is False:
            continue
        event = events.get(item["eventName"].casefold())
        source = Path(item["sourcePath"])
        if (item["enabled"] is not True or item["isManaged"] is not False or not event
                or item["handlerType"] != "command" or item["source"] != "project"
                or source not in (root / ".codex/hooks.json", root / ".codex/config.toml")):
            raise _uncertain()
        matcher, command = item.get("matcher"), item["command"]
        if command == "oneploom followup " + hooks.HOOKS[event][1] and not item.get("async"):
            registered.setdefault(event, []).append(item)
        elif (not isinstance(command, str) or not command.strip()
              or hooks.matches(event, matcher) & possible[event]):
            raise _uncertain()
        if source.name == "config.toml":
            inline[event, matcher, command] += 1
    # TOML은 config/read에도 나타난다. 실제 등록으로 확인한 항목만 설정 비교에서 분리한다.
    configured, state = hooks.configured_hooks(project)
    for event, groups in configured.items():
        for group in groups:
            for handler in group["hooks"]:
                if handler["type"] != "command":
                    raise _uncertain()
                command = handler.get("commandWindows") or handler["command"]
                inline[event, group.get("matcher"), command] -= 1
    if any(inline.values()):
        raise _uncertain()
    # 복구의 누락을 여기서 보완하지 않는다. 중복 등록이나 불명확한 조건은 전송 전 보류한다.
    hooks.missing(registered)
    return entries, state


def _check_tools(host, directory, config):
    features = config["features"]
    if (any(features.get(key) is not False for key in _DISABLED)
            or config["web_search"] != "disabled" or config["project_doc_max_bytes"] != 0
            or config.get("include_environment_context") is not False or config.get("model_catalog_json")
            or config.get("model_instructions_file") or config.get("notify")
            or config.get("mcp_servers") or config.get("tools")
            or any(features.get(key) for key in ("js_repl", "code_mode", "computer_use", "browser_use"))):
        raise _uncertain()
    if any(hook["enabled"] is not False for hook in listing(host, directory, "hooks")):
        raise _uncertain()
    for skill in listing(host, directory, "skills"):
        if skill["enabled"] is not False and skill["scope"] != "system":
            raise _uncertain()
    status = host.request("mcpServerStatus/list", {})
    if status["data"] != [] or status["nextCursor"] is not None:
        raise _uncertain()


def inspect_policy(installation, options, root, wiki, directory, model):
    """같은 인수를 양쪽에 적용해 설정 차이를 확인한다. 원문과 설정값은 결과에 넣지 않는다."""
    args = _arguments(options)
    try:
        if (any(directory.is_relative_to(p) for p in (root, wiki))
                or any(file.name != "analysis-model.json" for file in directory.iterdir())):
            raise _uncertain()
        with MetadataSession(installation.command, root, arguments=args) as host:
            project = host.request("config/read", {"cwd": str(root), "includeLayers": False})["config"]
            entries, state = _check_project_hooks(host, root, project)
            policy = host.request("configRequirements/read", {})["requirements"]
        with MetadataSession(installation.command, directory, arguments=args) as host:
            config = host.request("config/read", {"cwd": str(directory), "includeLayers": False})["config"]
            configured, isolated_state = hooks.configured_hooks(config)
            if not config or any(configured.values()) or isolated_state != state:
                raise _uncertain()
            if {**config, "hooks": None} != {**project, "hooks": None}:
                raise _uncertain()
            requirements = host.request("configRequirements/read", {})["requirements"]
            if requirements != policy:
                raise _uncertain()
            if requirements and any(k in requirements for k in ("modelCatalog", "modelCatalogJson", "model_catalog_json")):
                raise _uncertain()
            _check_tools(host, directory, config)
        name, digest, common = _common_file(root, wiki)
        instructions = [f"Codex 공통 {name}"] if name else []
        for key in ("instructions", "developer_instructions"):
            value = config.get(key)
            if value:
                if not isinstance(value, str) or suspect_text(value):
                    raise _uncertain()
                instructions.append("Codex 설정 " + key)
        payload = json.dumps([config, requirements, installation.command, name, digest, entries], sort_keys=True)
    except (KeyError, OSError, ValueError, TypeError, AttributeError, Problem) as error:
        raise _uncertain() from error
    catalog = prepare_catalog(installation.command, directory, args, model, common)
    return Policy(sha256((payload + catalog).encode()).hexdigest(), tuple(instructions),
                  sha256(payload.encode()).hexdigest())


def _interrupted():
    return Problem("analysis_unconfirmed", "분석의 최종 응답을 확인하지 못했습니다. 사용량이 발생했을 수 있습니다. "
                   "자동 재전송하지 않습니다. Codex의 한도와 실행 상태를 먼저 확인하세요.", 3)


def _response(output):
    message = usage = None
    started = completed = False
    for line in output.splitlines():
        event = parse_json(line.decode("utf-8"))
        kind = event["type"]
        if completed:
            raise _interrupted()
        if kind == "thread.started":
            continue
        if kind == "turn.started" and not started:
            started = True
        elif started and kind in ("item.started", "item.completed") and event["item"]["type"] == "reasoning":
            continue
        elif started and kind == "item.started" and event["item"]["type"] == "agent_message" and message is None:
            continue
        elif started and kind == "item.completed" and event["item"]["type"] == "agent_message" and message is None:
            message = event["item"]["text"]
        elif started and kind == "turn.completed" and isinstance(message, str):
            completed = True
            counts = event.get("usage")
            if isinstance(counts, dict):
                usage = {key: counts[key] for key in ("input_tokens", "cached_input_tokens", "output_tokens")
                         if type(counts.get(key)) is int and counts[key] >= 0} or None
        else:
            raise _interrupted()
    if not completed:
        raise _interrupted()
    return parse_json(message), usage


def analyze(installation, options, directory, choice, schema, prompt):
    """한 요청의 최종 응답만 반환한다. 실행 로그, 오류 본문, 호출 인자에 원문을 남기지 않는다."""
    path = directory / "candidate.schema.json"
    args = [*installation.command, "exec", *_arguments(options), "-c", catalog_option(directory),
            "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "read-only", "--json", "--model", choice["model"], "--output-schema", str(path)]
    if choice["effort"] is not None:
        args.extend(("-c", "model_reasoning_effort=" + json.dumps(choice["effort"])))
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(schema, stream)
        result = subprocess.run([*args, "-"], cwd=directory, input=prompt, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=False)
        if result.returncode:
            raise _interrupted()
        return _response(result.stdout)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        raise _interrupted() from error
