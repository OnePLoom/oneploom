"""복원에 쓸 모델과 추론 강도를 사용자에게 묻고 이번 점검 범위를 표시한다."""

import sys

from ..codex.models import model_by_id, select_model
from ..errors import Problem
from .prompts import choose_number


def print_catalog(catalog):
    print(f"인증 방식: {catalog['authentication'] or '현재 공급자의 설정'}")
    for number, model in enumerate(catalog["models"], 1):
        efforts = ", ".join(model["efforts"]) or "추론 강도 선택 없음"
        print(f"  {number}. {model['name']} ({model['id']}) — {efforts}")
    print("목록 조회는 해당 모델의 WIKI 복원 품질 검증을 뜻하지 않습니다.")


def _default(catalog, chat):
    if chat and chat.settings.model_id:
        saved = chat.settings
        model = select_model(catalog, saved.model_id, saved.effort)
        if model.model != saved.model:
            raise Problem("chat_model_changed", "저장한 모델의 실행 대상이 바뀌었습니다. "
                          "‘복원 모델 목록 보여줘’로 확인하고 다시 지정하세요.", 3)
        return model, saved.effort, "이 대화의 복원 기본값"
    context = catalog.context
    if context is None:
        return None, None, None
    if context.model:
        matches = [m for m in catalog.models if context.model in (m.id, m.model)]
    else:
        matches = [m for m in catalog.models if m.recommended]
    if len(matches) != 1:
        return None, None, None
    model = matches[0]
    return model, context.effort or model.default_effort, context.source


def choose_analysis(catalog, args, chat=None):
    """번호는 표시한 목록 안에서만 해석한다. 비대화형 요청에는 선택할 값만 돌려준다."""
    interactive = not args.json and sys.stdin.isatty() and sys.stdout.isatty()
    if args.model_id:
        model = model_by_id(catalog, args.model_id)
        effort = args.effort or (model.default_effort if catalog.context else None)
        source = "직접 지정"
    else:
        model, effort, source = _default(catalog, None if args.set_chat_model else chat)
    if model is None:
        if not interactive:
            return None, {"required": "model_id", "catalog": catalog.public(),
                          "message": "기본 모델을 확인하지 못했습니다. 목록에서 --model-id와 지원하는 --effort를 지정하세요."}
        print_catalog(catalog.public())
        index = choose_number(sys.stdin, sys.stdout, "모델", len(catalog.models),
                              missing="codex_model_selection_required")
        model = catalog.models[index]
        source = "직접 지정"
    if model.efforts and effort is None:
        if not interactive:
            return None, {"required": "effort", "model_id": model.id, "efforts": model.efforts,
                          "message": "이 모델에 사용할 추론 강도를 현재 목록에서 골라 --effort로 전달하세요."}
        print(f"추론 강도 · {model.name}")
        for number, level in enumerate(model.efforts, 1):
            print(f"  {number}. {level}")
        index = choose_number(sys.stdin, sys.stdout, "추론 강도", len(model.efforts),
                              missing="codex_effort_selection_required")
        effort = model.efforts[index]
    selected = select_model(catalog, model.id, effort)
    return {"model_id": selected.id, "model": selected.model, "name": selected.name, "effort": effort,
            "authentication": catalog.authentication, "quality": "not_verified", "source": source}, None


def chat_models(catalog, args, chat):
    result = {"operation": "wiki.reconstruct", "stage": "models", "status": "ready",
              "message": "이 대화에서 사용할 수 있는 복원 모델입니다. 분석이나 설정 변경은 없습니다.",
              "catalog": catalog.public(), "quality": "not_verified"}
    try:
        choice, needed = choose_analysis(catalog, args, chat)
    except Problem as error:
        result.update(message=str(error), reason=error.reason)
    else:
        if needed:
            result["message"] = needed["message"]
        else:
            result["analysis"] = choice
    return result, 0


def check_lookup_options(arguments, options):
    """조회에 전달되지 않는 실행 옵션으로 잘못된 계획을 보여 주지 않는다."""
    profiles = [arg for arg in arguments if arg.startswith("--profile=")]
    if (len(profiles) > 1 or (profiles and not options.profile.strip())
            or len(arguments) != len(profiles) + len(options.query_arguments)):
        raise Problem("invalid_plan_options", "복원 계획에는 Codex의 프로필과 설정 조회 옵션만 전달하세요. "
                      "모델과 추론 강도는 -- 앞에 --model-id와 --effort로 지정하세요.", 2)


def user_context_required(args, error):
    """계정 확인에서 멈춘 원래 명령의 효과를 알린다. 여기서 다시 실행하지 않는다."""
    if args.draft and args.apply:
        action = "apply_draft"
        guidance = ("원래 사용자 환경에서 승인한 변경안 한 건만 저장하세요. 거절하면 변경안을 유지합니다. "
                    f"일반 터미널에서도 oneploom reconstruct --draft {args.review_id} --apply로 확인할 수 있습니다.")
    elif (args.resume or args.review) and (args.input or args.edit):
        action = "save_review"
        guidance = "확인한 검토 답변만 원래 사용자 환경에서 기록하세요. 문서 저장이나 분석은 포함하지 않습니다."
    elif args.set_chat_model:
        action = "set_chat_model" if args.model_id else "reset_chat_model"
        change = "지정한 모델 저장" if args.model_id else "현재 Codex 설정으로 복귀"
        guidance = (f"이 대화의 복원 설정을 변경하지 못했습니다. 요청한 변경({change}) 한 건에 대해 "
                    "Codex의 별도 실행 승인이 필요합니다. 거절하면 기존 설정을 유지합니다. "
                    "이번 복원에만 지정하려면 --model-id와 필요한 --effort를 사용하세요.")
    elif args.analyze and (not args.json or args.approve_analysis or args.continue_analysis):
        action = "analysis"
        guidance = ("분석을 시작하지 않았습니다. 원문 전송 범위와 분석 동의를 확인하세요. "
                    "조회나 설정 변경 승인으로 분석 명령을 다시 실행하지 마세요.")
    else:
        action = "lookup"
        guidance = ("원래 사용자 환경에서 같은 조회 한 건만 Codex의 승인 절차로 요청할 수 있습니다. "
                    "이 승인은 설정 저장이나 AI 분석을 허용하지 않습니다.")
    stage = "record" if args.draft or args.resume or args.review else "models"
    return {"operation": "wiki.reconstruct", "stage": stage, "status": "needs_input",
            "reason": error.reason, "required": "user_context", "context_action": action,
            "message": f"{error} {guidance}"}, error.code


def lookup_failed(options):
    """하위 프로세스의 사전 조회가 막혔을 때도 권한을 바꾸거나 원문을 읽지 않는다."""
    if options.profile:
        action = ("지정한 프로필로 조회하지 못했습니다. 설치한 Codex가 --profile을 모델 조회에도 지원하는지 "
                  "확인하세요. 다른 프로필로 바꾸지 않았습니다.")
    else:
        action = ("같은 프로젝트의 일반 터미널에서 기존 Codex 설정을 유지하고 oneploom reconstruct --models로 확인하세요. "
                  "목록이 보이면 선택한 범위와 옵션 그대로 --plan을 실행하세요.")
    return {"operation": "wiki.reconstruct", "stage": "models", "status": "needs_input",
            "reason": "codex_query_failed", "required": "model_catalog",
            "message": "Codex 모델 목록을 조회하지 못했습니다. 본문 점검, AI 분석과 WIKI 저장은 시작하지 않았습니다. "
                       f"{action} 전송 없이 파일만 점검하려면 --inspect --scope로 대상을 지정하세요."}, 3


def print_model(analysis):
    print(f"모델: {analysis['name']} ({analysis['model_id']}) · 추론 강도: {analysis['effort'] or '선택 항목 없음'}")


def print_withheld(state):
    if counts := state.get("withheld"):
        names = {"binary": "바이너리", "sensitive_content": "민감 정보 의심", "unsupported_encoding": "인코딩",
                 "split_required": "크기 제한"}
        reasons = ", ".join(f"{names.get(key, key)} {value}개" for key, value in counts.items())
        print(f"분석에서 보류한 코드 파일과 해당 이력 · {reasons}. 전체 범위는 미완료로 남습니다.")
        print("  같은 범위로 oneploom reconstruct --inspect를 실행해 보류한 파일을 확인하세요. "
              "원인을 해결하거나 불필요한 파일을 --exclude로 뺀 뒤 다시 요청할 수 있습니다.")


def print_plan(result):
    if result.get("required") in ("model_id", "effort"):
        if result["required"] == "model_id":
            print_catalog(result["catalog"])
        else:
            print("추론 강도: " + ", ".join(result["efforts"]))
        print(result["notice"])
        return
    analysis = result["analysis"]
    print_model(analysis)
    print(f"선택 기준: {analysis['source']}. 모델과 추론 강도에 따라 품질과 사용량이 달라집니다.")
    if result["stage"] == "analysis_consent":
        print("모델을 바꾸려면 아래 확인에서 Enter로 취소하세요. 원문을 보내지 않습니다.")
    print("모델 목록: oneploom reconstruct --models")
    print("이번 명령만 변경: 원래 명령에 --model-id 모델ID를 추가하세요. 강도를 고르려면 --effort 강도도 붙이세요.")
    print(f"인증 방식: {analysis['authentication'] or '현재 공급자의 설정'} · 복원 품질 미검증")
    if "scope" in result:
        print("프로젝트 기준 범위: " + ", ".join(result["scope"]))
        print("지정한 제외: " + (", ".join(result["exclude"]) or "없음"))
        if result.get("wiki_exclude"):
            print("외부 WIKI에서 제외: " + ", ".join(result["wiki_exclude"]))
    if "changes" in result:
        changes = result["changes"]
        print(changes["scope"])
        commits = changes["commits"]
        count = len(commits) if isinstance(commits, list) else commits
        print(f"선택한 코드의 Git 변경분: {count}개 커밋 · {changes['bytes']:,} bytes · 커밋 설명 제외")
        if changes.get("action"):
            print(changes["action"])
    elif result.get("history_notice"):
        print(result["history_notice"])
    elif result["history"] == "not_selected":
        print("코드 이력: 선택하지 않음")
    current = result.get("current_input")
    amount = f"현재 파일 점검량: {result['bytes']:,} bytes"
    if current and current["bytes"] != result["bytes"]:
        amount += f" · 선택 본문: {current['bytes']:,} bytes"
    print(amount + " · 예상 토큰 수 미확인")
    print_withheld(result)
    print(result["conditions"])
