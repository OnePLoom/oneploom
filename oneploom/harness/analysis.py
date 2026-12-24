"""최초 통합에만 설치된 Codex를 사용한다. 분석 결과와 실제 파일 적용은 분리한다."""

from importlib.resources import files
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import tomllib

from ..codex.discovery import discover_codex
from ..codex.options import parse_options
from ..errors import Problem
from ..platforms.windows.process import run_console
from ..projects.config import parse_json
from ..projects.loading import load_connection
from . import bundle, host, integration
from .installation import inspect_assets


_ANALYSIS_SETTINGS = {"--model", "--profile", "--config", "--enable", "--disable", "--strict-config", "--oss", "--local-provider"}


def settings_key(arguments):
    """미적용 후보에 다른 프로필/설정 옵션을 섞지 않는다. 옵션 원문은 기록에 복제하지 않는다."""
    values = [value for value in arguments if value.partition("=")[0] in _ANALYSIS_SETTINGS]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()


def _instruction_options(arguments):
    """파일에 없는 이번 호출의 지침 옵션만 분석에 전달한다. 다른 config 원문은 복사하지 않는다."""
    result = {}
    for argument in arguments:
        name, separator, value = argument.partition("=")
        if name == "--profile" and separator:
            result["profile"] = value
        elif name == "--config" and separator:
            try:
                data = tomllib.loads(value)
            except ValueError:
                continue  # 옵션 진단은 실제 Codex가 수행한다.
            for key in ("project_doc_fallback_filenames", "project_doc_max_bytes"):
                if key in data:
                    result[key] = data[key]
    return result


def environment(connection, codex_path, arguments):
    """분석·승인·적용 뒤 등록 확인에서 같은 실행 파일과 프로필을 사용한다."""
    executable = discover_codex(explicit_path=codex_path, saved_path=connection.codex_path)
    settings = [value for value in arguments if value.partition("=")[0] in _ANALYSIS_SETTINGS]
    return executable.command, settings


def analyze(root, *, codex_path=None, arguments=()):
    """모델/프로필은 상속한다. 분석의 셸은 읽기 전용이고 결과는 비공개 임시 위치로 받는다."""
    connection = load_connection(root)
    parse_options(arguments, root=root, wiki_root=connection.wiki_root, cwd=Path.cwd())
    # 형식/이름 충돌처럼 모델이 필요 없는 실패는 사용량이 생기기 전에 확인한다.
    before, candidates, _ = inspect_assets(root)
    executable, settings = environment(connection, codex_path, arguments)
    host.check_installation(executable, root, settings, bundle.added_hooks(before, candidates))
    guards = {name: integration.read_source(root, name)[0]
              for name in (*integration.INSTRUCTION_FILES, ".codex/config.toml", ".codex/hooks.json", *bundle.assets())}
    source = files(__package__) / "templates"
    prompt = (source / "integration.md").read_text(encoding="utf-8")
    instruction_options = _instruction_options(arguments)
    prompt += "\n<explicit_instruction_options>\n" + json.dumps(instruction_options, ensure_ascii=False) + "\n</explicit_instruction_options>\n"
    prompt += "\n<observed_sources>\n" + json.dumps(
        [{"path": name, "exists": before is not None} for name, before in guards.items()],
        ensure_ascii=False) + "\n</observed_sources>\n"
    _, required = bundle.split_writing(bundle.instructions())
    prompt += "\n<oneploom_contract>\n" + required.decode("utf-8") + "\n</oneploom_contract>\n"
    prompt += "\n<available_assets>\n" + json.dumps({name: body.decode("utf-8") for name, body in bundle.assets().items()}, ensure_ascii=False) + "\n</available_assets>\n"
    # 고정 스키마는 배포 자산을 읽고, 결과는 공식 stdout으로 받는다.
    # Windows 임시 핸들은 부모/자식이 모두 닫히면 강제 종료 뒤에도 제거된다.
    schema_path = source / "integration.schema.json"
    with tempfile.TemporaryFile(mode="w+b", prefix="integration-", dir=root / ".oneploom/state") as output:
        command = (*executable, "exec", *settings, "--cd", str(root), "--sandbox=read-only",
                   "--ephemeral", "--output-schema", str(schema_path), "-")
        try:
            # exec의 진행 로그에는 요청 원문과 실행 식별 정보가 섞인다. 최종 응답만 받는다.
            code = run_console(command, root, input_text=prompt, stdout=output, stderr=subprocess.DEVNULL)
        except OSError as error:
            raise Problem("harness_analysis_start_failed", "Codex 분석을 시작하지 못했습니다. 현재 설치와 실행 권한을 확인하고 init을 다시 실행해 주세요.", 3) from error
        if code:
            raise Problem("harness_analysis_failed",
                          "Codex 분석이 끝나지 않았습니다. WIKI 연결은 유지했고 하네스 파일은 적용하지 않았습니다.\n"
                          "이 터미널에서 codex login status를 실행하세요. 로그인이 필요하면 codex login을 실행하세요.\n"
                          "이미 로그인했다면 사용 한도와 실행 옵션을 확인하세요.\n"
                          "문제를 해결한 뒤 같은 명령을 실행하면 분석부터 이어집니다.", 3)
        try:
            output.seek(0)
            proposal = parse_json(output.read().decode("utf-8"))
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            raise Problem("harness_analysis_invalid", "Codex의 완전한 분석 결과를 읽지 못했습니다. 원본은 적용하지 않았으며 init으로 다시 분석할 수 있습니다.", 3) from error
        reviewed = integration.validate(root, proposal, observed_sources=guards)
        if ("project_doc_fallback_filenames" in instruction_options
                and proposal["fallback_names"] != instruction_options["project_doc_fallback_filenames"]):
            raise Problem("harness_analysis_invalid", "Codex의 후보가 이번 호출에서 지정한 대체 지침 이름과 다릅니다. "
                          "원본은 적용하지 않았습니다. 같은 옵션으로 init을 다시 검토해 주세요.", 3)
        return replace(reviewed, settings_key=settings_key(arguments))
