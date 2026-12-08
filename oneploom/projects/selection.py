"""한 번 표시한 프로젝트 목록에서 사용자가 선택한 경로를 반환한다."""

from pathlib import PureWindowsPath

from ..errors import Problem


def choose_project(paths, stream, output):
    """표시한 경로 배열을 유지한다. 다른 호출이 목록을 바꿔도 번호를 재해석하지 않는다."""
    if not paths:
        raise Problem("project_selection_required", "등록된 프로젝트가 없습니다. start --project PATH로 대상을 지정해 주세요.", 3)
    if not stream.isatty():
        raise Problem("project_selection_required", "프로젝트 선택이 필요합니다. start --project PATH로 대상을 지정해 주세요.", 3)
    for number, path in enumerate(paths, 1):
        print(f"{number}. {PureWindowsPath(path).name} — {path}", file=output)
    while True:
        print("프로젝트 번호 (필수 입력, 기본값 없음; n/q: 취소): ", end="", file=output, flush=True)
        try:
            raw = stream.readline()
        except KeyboardInterrupt as error:
            raise Problem("user_cancelled", "프로젝트 선택을 취소했습니다.", 4) from error
        if raw == "":
            raise Problem("project_selection_required", "입력이 종료되어 프로젝트를 선택하지 못했습니다. 같은 명령을 다시 실행하거나 --project PATH로 대상을 지정해 주세요.", 3)
        choice = raw.strip()
        if choice.lower() in ("n", "no", "q"):
            raise Problem("user_cancelled", "프로젝트 선택을 취소했습니다.", 4)
        if choice.isascii() and choice.isdigit() and len(choice) <= len(str(len(paths))):
            number = int(choice)
            if 1 <= number <= len(paths):
                return paths[number - 1]
        print("목록의 번호가 필요합니다. n 또는 q로 취소할 수 있습니다.", file=output)
