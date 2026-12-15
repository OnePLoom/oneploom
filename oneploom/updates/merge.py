"""배포본의 변경을 현재 파일에 투영한다. 겹치는 구간은 실제 파일에 표시하지 않는다."""

from difflib import SequenceMatcher

from ..errors import Problem
from ..wiki.screening import check_content


def conflict(name, reason):
    return Problem("update_conflict", f"{name} — {reason} 기존 파일을 유지했습니다. "
                   "팀 변경과 배포본을 비교해 조정한 뒤 update --check로 다시 확인해 주세요.", 3)


def text(name, body):
    if check_content(body):
        raise conflict(name, "원문에 민감한 값이 의심되거나 안전하게 비교할 수 없는 형식입니다.")
    return body.decode("utf-8-sig").replace("\r\n", "\n")


def _edits(original, changed):
    return [(start, end, changed[left:right])
            for tag, start, end, left, right in SequenceMatcher(None, original, changed, autojunk=False).get_opcodes()
            if tag != "equal"]


def merge(name, previous, current, incoming):
    """사용자와 배포자가 따로 편집한 줄을 합친다. 같은 경계의 삽입과 대체는 보수적으로 거절한다."""
    if previous == incoming or current == incoming:
        return current
    base, local, target = [text(name, body) for body in (previous, current, incoming)]
    if local == target or base == target:
        return current
    if local == base:
        merged = target
    else:
        if max(base.count("\n"), local.count("\n"), target.count("\n")) > 4096:
            raise conflict(name, "양쪽 변경량이 커서 자동 병합을 보류합니다.")
        original = base.splitlines(keepends=True)
        ours = _edits(original, local.splitlines(keepends=True))
        theirs = _edits(original, target.splitlines(keepends=True))
        changes = list(ours)
        for start, end, lines in theirs:
            if (start, end, lines) in ours:
                continue
            for left, right, _ in ours:
                if (max(start, left) < min(end, right)
                        or start == end and left <= start <= right
                        or left == right and start <= left <= end):
                    raise conflict(name, f"이전 기준 {start + 1}행 부근에서 양쪽 수정이 겹칩니다.")
            changes.append((start, end, lines))
        for start, end, lines in sorted(changes, reverse=True):
            original[start:end] = lines
        merged = "".join(original)
    if b"\r\n" in current:
        merged = merged.replace("\n", "\r\n")
    return merged.encode("utf-8-sig" if current.startswith(b"\xef\xbb\xbf") else "utf-8")
