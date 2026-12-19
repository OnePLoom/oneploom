"""복원 요청에서만 실행 기본값과 대화의 적용 범위를 확인한다."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
import tomllib
import uuid

from ..errors import Problem
from .metadata import thread_identity


@dataclass(frozen=True)
class ModelContext:
    model: str | None
    effort: str | None
    source: str
    account_key: str
    thread_key: str | None = None


def _digest(values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _thread(host, root, provider):
    try:
        identifier = str(uuid.UUID(os.environ.get("CODEX_THREAD_ID", "")))
    except ValueError as error:
        raise Problem("chat_unavailable", "현재 Codex 대화를 확인할 수 없습니다. 터미널에서 --chat 없이 "
                      "이번 복원을 실행하거나 원래 대화에서 다시 요청하세요.", 3) from error
    thread = host.request("thread/read", {"threadId": identifier, "includeTurns": False}).get("thread")
    if thread_identity(thread, root) != identifier or thread.get("modelProvider") != provider:
        raise Problem("chat_mismatch", "현재 대화와 복원의 프로젝트 또는 공급자가 다릅니다. "
                      "원래 프로젝트와 Codex 프로필을 확인하세요.", 3)
    return thread


def _overrides_model(options):
    if options.profile:
        return True
    for option in options.query_arguments:
        if option.startswith("--config="):
            key = option.removeprefix("--config=").partition("=")[0]
            try:
                if {"model", "model_reasoning_effort"} & tomllib.loads(key + "=0").keys():
                    return True
            except ValueError:
                # 잘못된 인자의 해석과 진단은 Codex에 맡긴다.
                continue
    return False


def _object(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise Problem("codex_config_invalid", "Codex 실행 설정의 형식을 확인할 수 없습니다. 프로필을 확인하세요.", 3)
    return value


def read_context(host, root, identity, options, *, chat):
    config = host.request("config/read", {"cwd": str(root), "includeLayers": False}).get("config")
    if not isinstance(config, dict):
        raise Problem("codex_config_invalid", "Codex의 실행 설정을 확인할 수 없습니다. 프로필을 확인하세요.", 3)
    provider = config.get("model_provider")
    if not provider:
        # 터미널과 대화가 동일한 기본 공급자에 서로 다른 계정 키를 만들지 않도록 한다.
        try:
            provider = host.request("modelProvider/list", {}).get("defaultProviderId")
        except Problem as error:
            # 공급자 조회가 없는 구버전은 터미널에서만 기존 방식으로 동의를 받는다.
            if chat or error.reason != "codex_query_unsupported":
                raise
    model, effort = config.get("model"), config.get("model_reasoning_effort")
    source = "Codex 실행 설정"
    requirements = _object(host.request("configRequirements/read", {}).get("requirements"))
    managed = _object(requirements.get("models"))
    defaults = _object(managed.get("newThread"))
    if (defaults.get("model") or defaults.get("modelReasoningEffort")) and not _overrides_model(options):
        model = defaults.get("model") or model
        effort = defaults.get("modelReasoningEffort") or effort
        source = "Codex 새 대화 기본값"
    identity = identity or {}
    account = [identity.get(key) for key in ("accountId", "email")]
    key = _digest([provider, identity.get("type"), account, identity.get("workspaceId"), identity.get("workspaceName")])
    thread_key = None
    if chat:
        if not provider or not any(isinstance(value, str) and value for value in account):
            raise Problem("chat_unavailable", "계정을 구분할 수 없어 대화별 설정을 재사용하지 않습니다. "
                          "--chat 없이 이번 복원에 사용할 모델을 확인하세요.", 3)
        thread = _thread(host, root, provider)
        thread_key = _digest([key, thread["id"]])
        if thread.get("model"):
            model, effort = thread["model"], thread.get("reasoningEffort")
            loaded = _object(thread.get("status")).get("type") in ("active", "idle")
            source = "현재 대화 설정" if loaded else "대화에 마지막으로 저장된 설정"
    if not model:
        source = "Codex 추천 기본값"
    return ModelContext(model, effort, source, key, thread_key)
