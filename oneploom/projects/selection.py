"""한 번 표시한 프로젝트 목록에서 사용자가 선택한 경로를 반환한다."""

from pathlib import PureWindowsPath

from ..commands.prompts import choose_number, show
from ..errors import Problem


def choose_project(paths, stream, output):
    """표시한 경로 배열을 유지한다. 다른 호출이 목록을 바꿔도 번호를 재해석하지 않는다."""
    if not paths:
        raise Problem("project_selection_required", "등록된 프로젝트가 없습니다. start --project PATH로 대상을 지정해 주세요.", 3)
    if not stream.isatty():
        raise Problem("project_selection_required", "프로젝트 선택이 필요합니다. start --project PATH로 대상을 지정해 주세요.", 3)
    show(output, "\n[프로젝트 선택]\n")
    for number, path in enumerate(paths, 1):
        show(output, f"{number}. {PureWindowsPath(path).name} — {path}")
    index = choose_number(stream, output, "프로젝트", len(paths), missing="project_selection_required")
    return paths[index]
