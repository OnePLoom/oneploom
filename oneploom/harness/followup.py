"""현재 작업 사본의 편집 가능한 복구 처리기를 설치된 Python 환경으로 호출한다."""

from ..errors import Problem
from ..platforms.windows.files import protected_root, read_observed_file
from . import FOLLOWUP_HANDLER


def run(root, mode):
    with protected_root(root):
        path = root / FOLLOWUP_HANDLER
        _, body = read_observed_file(path)
        try:
            code = compile(body, str(path), "exec")
        except (SyntaxError, ValueError) as error:
            raise Problem("followup_script_invalid", "프로젝트 복구 처리기의 문법을 확인해 주세요. 사용자 편집을 자동 교체하지 않습니다.", 3) from error
        namespace = {"__name__": "oneploom_project_followup", "__file__": str(path)}
        exec(code, namespace)
        handler = namespace.get("main")
        if mode not in ("status", "mark", "session-start", "pre-compact", "post-compact") and namespace.get("TASK_RESUME") != 1:
            raise Problem("followup_handler_incompatible", "팀의 복구 처리기에서 작업 전환을 확인할 수 없습니다. "
                          "현재 기록을 유지하고 새 처리기와 팀 지침을 대조하세요.", 3)
        if not callable(handler):
            raise Problem("followup_script_invalid", "프로젝트 복구 처리기에 main(mode, root) 진입이 없습니다. 사용자 변경을 확인해 주세요.", 3)
        result = handler(mode, root)
        if type(result) is not int or not 0 <= result <= 255:
            raise Problem("followup_result_invalid", "복구 처리기의 종료 결과를 확인하지 못했습니다.", 3)
        return result
