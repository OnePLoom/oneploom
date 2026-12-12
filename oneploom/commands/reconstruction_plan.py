"""복원에 쓸 모델과 추론 강도를 사용자에게 묻고 이번 점검 범위를 표시한다."""

from dataclasses import asdict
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


def choose_analysis(catalog, args):
    """번호는 표시한 목록 안에서만 해석한다. 비대화형 요청에는 선택할 값만 돌려준다."""
    interactive = not args.json and sys.stdin.isatty() and sys.stdout.isatty()
    if args.model_id is None:
        if not interactive:
            return None, {"required": "model_id", "catalog": asdict(catalog),
                          "message": "현재 목록에서 모델을 선택해 --model-id로 전달하세요. 강도 선택지가 있으면 --effort도 지정하세요."}
        print_catalog(asdict(catalog))
        index = choose_number(sys.stdin, sys.stdout, "모델", len(catalog.models),
                              missing="codex_model_selection_required")
        model = catalog.models[index]
    else:
        model = model_by_id(catalog, args.model_id)
    effort = args.effort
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
            "authentication": catalog.authentication, "quality": "not_verified"}, None


def check_lookup_options(arguments, options):
    """조회에 전달되지 않는 실행 옵션으로 잘못된 계획을 보여 주지 않는다."""
    profiles = [arg for arg in arguments if arg.startswith("--profile=")]
    if (len(profiles) > 1 or (profiles and not options.profile.strip())
            or len(arguments) != len(profiles) + len(options.query_arguments)):
        raise Problem("invalid_plan_options", "복원 계획에는 Codex의 프로필과 설정 조회 옵션만 전달하세요. "
                      "모델과 추론 강도는 -- 앞에 --model-id와 --effort로 지정하세요.", 2)


def lookup_failed():
    """하위 프로세스의 사전 조회가 막혔을 때도 권한을 바꾸거나 원문을 읽지 않는다."""
    return {"operation": "wiki.reconstruct", "stage": "models", "status": "needs_input",
            "reason": "codex_query_failed", "required": "model_catalog",
            "message": "Codex 모델 목록을 조회하지 못했습니다. 본문 점검, AI 분석과 WIKI 저장은 시작하지 않았습니다. "
                       "같은 프로젝트의 일반 터미널에서 기존 Codex 설정을 유지하고 oneploom reconstruct --models로 확인하세요. "
                       "목록이 보이면 선택한 범위와 옵션 그대로 --plan을 실행하세요. "
                       "목록 없이 파일만 점검하려면 --inspect --scope로 대상을 지정하세요."}, 3


def print_model(analysis):
    print(f"모델: {analysis['name']} ({analysis['model_id']}) · 추론 강도: {analysis['effort'] or '선택 항목 없음'}")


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
    print(f"인증 방식: {analysis['authentication'] or '현재 공급자의 설정'} · 복원 품질 미검증")
    if "scope" in result:
        print("프로젝트 기준 범위: " + ", ".join(result["scope"]))
        print("지정한 제외: " + (", ".join(result["exclude"]) or "없음"))
        if result.get("wiki_exclude"):
            print("외부 WIKI에서 제외: " + ", ".join(result["wiki_exclude"]))
    if result["history"] == "not_selected":
        print("코드 이력: 선택하지 않음")
    current = result.get("current_input")
    amount = f"현재 파일 점검량: {result['bytes']:,} bytes"
    if current and current["bytes"] != result["bytes"]:
        amount += f" · 선택 본문: {current['bytes']:,} bytes"
    print(amount + " · 예상 토큰 수 미확인")
    print(result["conditions"])
