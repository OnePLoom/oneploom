"""현재 Codex의 인증 상태와 선택 가능한 모델을 조회한다. AI turn은 시작하지 않는다."""

from dataclasses import asdict, dataclass
import os

from ..errors import Problem
from ..platforms.windows.paths import profile_mismatch
from .metadata import MetadataSession
from .model_context import ModelContext, read_context


@dataclass(frozen=True)
class ModelOption:
    id: str
    model: str
    name: str
    efforts: tuple[str, ...]
    default_effort: str | None
    recommended: bool


@dataclass(frozen=True)
class ModelCatalog:
    """공개 목록과 이번 복원에서만 사용하는 로컬 설정을 구분한다."""

    authentication: str | None
    requires_openai_auth: bool
    models: tuple[ModelOption, ...]
    context: ModelContext | None = None

    def public(self):
        return {"authentication": self.authentication, "requires_openai_auth": self.requires_openai_auth,
                "models": [asdict(model) for model in self.models]}


def _label(value):
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise Problem("codex_models_invalid", "Codex 모델 목록의 필수 값이 올바르지 않습니다. 목록을 다시 조회해 주세요.", 3)
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise Problem("codex_models_invalid", "Codex 목록의 문자를 해석하지 못했습니다. 목록을 다시 조회해 주세요.", 3) from error
    return value


def _model(entry):
    if not isinstance(entry, dict) or type(entry.get("hidden")) is not bool:
        raise Problem("codex_models_invalid", "Codex 모델의 공개 선택 여부를 확인하지 못했습니다. 목록을 다시 조회해 주세요.", 3)
    if entry["hidden"]:
        return None
    efforts = entry.get("supportedReasoningEfforts")
    if not isinstance(efforts, list) or any(not isinstance(item, dict) for item in efforts):
        raise Problem("codex_models_invalid", "Codex 모델의 추론 강도 목록을 확인하지 못했습니다.", 3)
    efforts = tuple(_label(item.get("reasoningEffort")) for item in efforts)
    default = entry.get("defaultReasoningEffort")
    if (len(set(efforts)) != len(efforts) or (default is not None and default not in efforts)
            or type(entry.get("isDefault")) is not bool):
        raise Problem("codex_models_invalid", "Codex 모델의 기본값과 선택 목록이 일치하지 않습니다. 목록을 다시 조회해 주세요.", 3)
    return ModelOption(_label(entry.get("id")), _label(entry.get("model")),
                       _label(entry.get("displayName")), efforts, default, entry["isDefault"])


def read_model_catalog(installation, root, options, *, defaults=False, chat=False):
    """기존 인증을 확인하고 모든 페이지를 모은다. 실패 시 부분 목록이나 다른 설정을 쓰지 않는다."""
    # 기본 홈은 Windows 실행 계정에 따라 달라진다. 별도 계정에 DB를 만들거나 로그인을 유도하지 않는다.
    if not os.environ.get("CODEX_HOME") and profile_mismatch():
        raise Problem("codex_user_context_required",
                      "현재 Windows 실행 환경에서 원래 사용자의 Codex 프로필을 확인할 수 없습니다. "
                      "이곳에서 다시 로그인하지 마세요. Codex의 기존 승인 절차로 같은 조회를 원래 사용자 환경에서 "
                      "실행하거나, 보통 Codex를 여는 터미널에서 같은 프로젝트와 옵션으로 실행하세요.", 3)
    arguments = (*options.query_arguments, "--profile", options.profile) if options.profile is not None else options.query_arguments
    with MetadataSession(installation.command, root, arguments=arguments) as host:
        account = host.request("account/read", {"refreshToken": False})
        required = account.get("requiresOpenaiAuth")
        identity = account.get("account")
        if type(required) is not bool or "account" not in account or (identity is not None and not isinstance(identity, dict)):
            raise Problem("codex_auth_invalid", "Codex 인증 상태를 확인하지 못했습니다. 선택한 Codex의 로그인 상태를 확인해 주세요.", 3)
        if required and identity is None:
            raise Problem("codex_login_required", "선택한 Codex에 먼저 로그인해 주세요. OnepLoom은 인증값을 받거나 다른 결제 방식으로 전환하지 않습니다.", 3)
        authentication = _label(identity.get("type")) if identity is not None else None
        context = read_context(host, root, identity, options, chat=chat) if defaults or chat else None
        models, cursors = {}, set()
        cursor = None
        while True:
            response = host.request("model/list", {"includeHidden": False, "cursor": cursor})
            if not isinstance(response.get("data"), list) or "nextCursor" not in response:
                raise Problem("codex_models_invalid", "Codex 모델 목록의 범위를 확인하지 못했습니다. 일부 목록으로 실행하지 않습니다.", 3)
            for entry in response["data"]:
                model = _model(entry)
                if model is None:
                    continue
                if model.id in models and models[model.id] != model:
                    raise Problem("codex_models_changed", "조회 중 같은 모델의 정보가 달라졌습니다. 모델 목록을 다시 확인해 주세요.", 3)
                models[model.id] = model
            cursor = response["nextCursor"]
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise Problem("codex_models_invalid", "Codex 모델 목록의 이어 조회가 유효하지 않습니다. 일부 목록을 사용하지 않습니다.", 3)
            cursors.add(cursor)
        if not models:
            raise Problem("codex_models_empty", "선택 가능한 Codex 모델이 없습니다. 선택한 실행기의 계정과 공급자 설정을 확인해 주세요.", 3)
        return ModelCatalog(authentication, required, tuple(models.values()), context)


def model_by_id(catalog, identifier):
    model = next((item for item in catalog.models if item.id == identifier), None)
    if model is None:
        raise Problem("codex_model_selection_required", "선택한 모델이 현재 목록에 없습니다. --models에서 모델을 다시 선택해 주세요. "
                      "기존 후보만 보려면 같은 복원 범위로 --review를 실행하세요.", 3)
    return model


def select_model(catalog, identifier, effort):
    """화면 또는 저장된 선택을 현재 목록에 대조한다. 사라진 선택을 자동 교체하지 않는다."""
    model = model_by_id(catalog, identifier)
    if effort not in model.efforts and not (effort is None and not model.efforts):
        raise Problem("codex_effort_selection_required", "선택한 추론 강도를 현재 모델에서 확인하지 못했습니다. --models 목록에서 다시 선택해 주세요.", 3)
    return model
