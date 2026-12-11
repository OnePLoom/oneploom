"""터미널 확인의 표시, 기본값과 실제 응답을 함께 처리한다."""

from ..errors import Problem


def confirm(stream, output, message, *, default):
    label = "[y/n, Enter=진행]" if default else "[y/n, Enter=취소]"
    while True:
        print(f"\n{message}\n{label}: ", end="", file=output, flush=True)
        line = stream.readline()
        if line == "":
            raise Problem("input_ended", "입력이 종료됐습니다. 새 승인은 저장하지 않았습니다. 같은 명령으로 상태를 다시 확인해 주세요.", 3)
        response = line.strip()
        if not response:
            return f"Enter (기본값: {'Yes' if default else 'No'})", default
        if response.casefold() in ("n", "no", "q", "y", "yes"):
            return response, response.casefold() in ("y", "yes")
        print("y 또는 n을 입력해 주세요. Enter는 표시된 기본값을 선택합니다.", file=output)
