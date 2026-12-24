"""터미널 확인의 표시, 기본값과 실제 응답을 함께 처리한다."""

import os

from ..errors import Problem
from .progress import fit_line


def show(output, *lines):
    """긴 경로와 변경 내역을 자르지 않고 콘솔에서만 본문에 맞춰 이어 쓴다."""
    try:
        width = os.get_terminal_size(output.fileno()).columns - 1 if output.isatty() else 0
    except (AttributeError, OSError, ValueError):
        width = 0
    for text in lines:
        for line in text.replace("\r\n", "\n").split("\n"):
            line = "".join(c if c.isprintable() else repr(c)[1:-1] for c in line)
            prefix = ""
            while width >= 12 and len(line) * 2 > width - len(prefix):
                part, _ = fit_line(line, width - len(prefix))
                if len(part) == len(line):
                    break
                # 긴 경로도 끝까지 표시한다. 설명은 가능하면 단어 사이에서 나눈다.
                space = part.rfind(" ")
                end = space + 1 if space >= len(part) // 2 else len(part)
                print(prefix + line[:end], file=output)
                if not prefix:
                    prefix = " " * min(len(line) - len(line.lstrip()) + 2, width // 2)
                line = line[end:]
            print(prefix + line, file=output)


def ask(stream, output, question):
    show(output, "", question)
    print("> ", end="", file=output, flush=True)
    try:
        return stream.readline()
    finally:
        print(file=output)


def choose_number(stream, output, label, count, *, missing):
    """방금 표시한 목록에서만 위치를 고른다. Enter로 첫 항목을 대신 선택하지 않는다."""
    while True:
        try:
            raw = ask(stream, output, f"{label} 번호 (필수 입력, 기본값 없음, n/q로 취소)")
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
        show(output, "목록의 번호가 필요합니다. n 또는 q로 취소할 수 있습니다.")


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


def confirm(stream, output, message, *, default, details=None):
    label = "[y/n, Enter=진행]" if default else "[y/n, Enter=취소]"
    if details:
        show(output, "전체 파일 목록과 검토 근거를 보려면 d를 입력하세요.")
    while True:
        line = ask(stream, output, f"{message} {label}")
        if line == "":
            raise Problem("input_ended", "입력이 종료됐습니다. 새 승인은 저장하지 않았습니다. 같은 명령으로 상태를 다시 확인해 주세요.", 3)
        response = line.strip()
        if details and response.casefold() == "d":
            details()
            continue
        if not response:
            return f"Enter (기본값: {'Yes' if default else 'No'})", default
        if response.casefold() in ("n", "no", "q", "y", "yes"):
            return response, response.casefold() in ("y", "yes")
        show(output, "y 또는 n을 입력해 주세요. Enter는 표시된 기본값을 선택합니다.")
