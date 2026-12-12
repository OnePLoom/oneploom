"""선택된 모델의 도구 선언을 복원 실행에만 제한하고 같은 CLI의 해석 결과와 대조한다."""

from hashlib import sha256
import json
import subprocess

from ..errors import Problem
from ..projects.config import parse_json


def _unsupported():
    return Problem("analysis_tools_unverified", "선택한 모델에서 별도 분석의 도구 제한을 확인할 수 없습니다. "
                   "전송하지 않았습니다. 현재 Codex 설치와 모델 목록을 확인하거나 --inspect로 로컬 점검하세요.", 3)


def _query(command, directory, args, *request):
    result = subprocess.run([*command, *args, "debug", *request], cwd=directory, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False)
    if result.returncode:
        raise _unsupported()
    return parse_json(result.stdout.decode("utf-8"))


def _restricted(models, slug):
    matches = [model for model in models if model["slug"] == slug]
    if len(matches) != 1:
        raise _unsupported()
    # 모델이 선언한 도구 모드는 기능 플래그보다 우선할 수 있다.
    # 현재 목록에 있는 한 모델의 식별자, 지침, 추론 설정과 문맥 정보는 유지한다.
    return dict(matches[0], tool_mode="direct", experimental_supported_tools=[],
                multi_agent_version=None, supports_search_tool=False, apply_patch_tool_type=None)


def catalog_option(directory):
    return "model_catalog_json=" + json.dumps((directory / "analysis-model.json").as_posix())


def _check_preview(messages, common):
    if not isinstance(messages, list):
        raise _unsupported()
    user_texts = []
    for message in messages:
        if message["type"] == "additional_tools":
            for group in message["tools"]:
                if (group["name"] != "message_user" or group["type"] != "namespace"
                        or any(tool["name"] != "request_user_input" for tool in group["tools"])):
                    raise _unsupported()
        elif message["type"] != "message" or message["role"] not in ("developer", "user"):
            raise _unsupported()
        elif message["role"] == "user":
            user_texts.extend(part["text"] for part in message["content"])
    if not user_texts or user_texts.pop() != "oneploom-analysis-check":
        raise _unsupported()
    if common:
        if len(user_texts) != 1 or common.strip() not in user_texts[0]:
            raise _unsupported()
    elif user_texts:
        raise _unsupported()


def prepare_catalog(command, directory, args, model, common):
    """일회용 목록은 분석 폴더 안에만 둔다. 현재 공급자나 사용자 모델을 대체하지 않는다."""
    try:
        models = _query(command, directory, args, "models")["models"]
        selected = _restricted(models, model)
        text = json.dumps({"models": [selected]}, sort_keys=True)
        path = directory / "analysis-model.json"
        if path.exists():
            if path.read_text(encoding="utf-8") != text:
                raise _unsupported()
        else:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(text)
        restricted = (*args, "-c", catalog_option(directory), "-c", "model=" + json.dumps(model))
        actual = _query(command, directory, restricted, "models")["models"]
        if len(actual) != 1 or any(actual[0].get(k) != selected.get(k) for k in actual[0].keys() | selected.keys()):
            raise _unsupported()
        preview = _query(command, directory, restricted, "prompt-input", "oneploom-analysis-check")
        _check_preview(preview, common)
        # 표시 이름 변경은 같은 실행 모델의 분석 조건을 바꾸지 않는다.
        contract = {key: value for key, value in selected.items() if key != "display_name"}
        return sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, AttributeError, TypeError, RecursionError) as error:
        raise _unsupported() from error
