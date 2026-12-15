"""터미널 확인의 표시, 기본값과 실제 응답을 함께 처리한다."""

from ..errors import Problem


def choose_number(stream, output, label, count, *, missing):
    """방금 표시한 목록에서만 위치를 고른다. Enter로 첫 항목을 대신 선택하지 않는다."""
    while True:
        print(f"{label} 번호 (필수 입력, 기본값 없음, n/q로 취소): ", end="", file=output, flush=True)
        try:
            raw = stream.readline()
        except KeyboardInterrupt as error:
            raise Problem("user_cancelled", f"{label} 선택을 취소했습니다.", 4) from error
        if raw == "":
            raise Problem(missing, f"입력이 종료됐습니다. 같은 명령을 다시 실행해 {label} 번호를 선택해 주세요.", 3)
        choice = raw.strip()
        if choice.casefold() in ("n", "no", "q"):
            raise Problem("user_cancelled", f"{label} 선택을 취소했습니다.", 4)
        if choice.isascii() and choice.isdigit() and len(choice) <= len(str(count)):
            number = int(choice)
            if 1 <= number <= count:
                return number - 1
        print("목록의 번호가 필요합니다. n 또는 q로 취소할 수 있습니다.", file=output)


def cleanup_notice(cleanup, *, root=None):
    """완료한 본 작업과 남은 후처리를 구별하고 실제 보존 위치와 다음 행동을 안내한다."""
    if cleanup.get("status") != "pending":
        return ""
    if any(item.get("reason") == "catalog_move_pending" for item in cleanup["retained"]):
        return "WIKI는 연결됐지만 목록 갱신이 남았습니다. 목록 파일과 사용 중인 창을 확인한 뒤 oneploom projects reconnect --project . 을 다시 실행해 주세요."
    lines = ["요청한 설정은 유지되며 내부 자료 정리가 남았습니다."]
    location = cleanup.get("source_root") or root
    if location:
        lines.append(f"보존 위치: {location}")
    for item in cleanup["retained"]:
        lines.append(f"  - {item.get('path', '정리 기록')}: {item['reason']}")
    lines.append("사용 중인 실행을 마친 뒤 같은 관리 명령을 다시 실행하면 남은 정리만 확인합니다. "
                 "직접 추가하거나 수정한 자료는 자동 삭제하지 않습니다. 같은 오류가 계속되면 원본을 보존하고 오류 코드를 알려 주세요.")
    return "\n".join(lines)


def confirm(stream, output, message, *, default):
    label = "[y/n, Enter=진행]" if default else "[y/n, Enter=취소]"
    while True:
        print(f"\n{message} {label}: ", end="", file=output, flush=True)
        line = stream.readline()
        if line == "":
            raise Problem("input_ended", "입력이 종료됐습니다. 새 승인은 저장하지 않았습니다. 같은 명령으로 상태를 다시 확인해 주세요.", 3)
        response = line.strip()
        if not response:
            return f"Enter (기본값: {'Yes' if default else 'No'})", default
        if response.casefold() in ("n", "no", "q", "y", "yes"):
            return response, response.casefold() in ("y", "yes")
        print("y 또는 n을 입력해 주세요. Enter는 표시된 기본값을 선택합니다.", file=output)
