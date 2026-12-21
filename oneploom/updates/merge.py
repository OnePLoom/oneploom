"""배포본의 변경을 현재 파일에 투영한다. 겹치는 구간은 실제 파일에 표시하지 않는다."""

from difflib import SequenceMatcher

from ..errors import Problem
from ..harness import bundle
from ..projects.privacy import credentials_present


def conflict(name, reason):
    return Problem("update_conflict", f"{name} — {reason} 기존 파일을 유지했습니다. "
                   "팀 변경과 배포본을 비교해 조정한 뒤 update --check로 다시 확인해 주세요.", 3)


def text(name, body, *, operation="update"):
    if len(body) <= 8 * 1024 * 1024 and b"\0" not in body:
        try:
            content = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = None
        if content is not None and not credentials_present(content, markdown=name.endswith(".md")):
            return content.replace("\r\n", "\n")
    raise Problem(f"{operation}_content_unsafe", f"{name} 원문을 안전하게 비교하거나 보관할 수 없습니다. "
                  f"민감한 값과 파일 형식, 크기를 확인한 뒤 oneploom {operation} --check로 다시 확인하세요.", 3)


def _edits(original, changed):
    return [(start, end, changed[left:right])
            for tag, start, end, left, right in SequenceMatcher(None, original, changed, autojunk=False).get_opcodes()
            if tag != "equal"]


def merge_instructions(name, previous, current, incoming, *, managed):
    """저장할 본문과 별도로 팀이 검토할 두 공식본을 돌려준다."""
    if not current or not current.strip():
        raise conflict(name, "활성 지침을 확인할 수 없습니다.")
    old, previous_rules = bundle.split_writing(previous)
    new, incoming_rules = bundle.split_writing(incoming)
    if not managed:
        if previous_rules == incoming_rules:
            return current, None
        # 팀의 통합 지침은 비교 화면이나 저장 후보에 섞지 않는다.
        return current, (text(name, previous_rules), text(name, incoming_rules))
    begin, end = bundle.BEGIN.encode(), bundle.END.encode()
    if current.count(begin) != 1 or current.count(end) != 1 or current.index(begin) >= current.index(end):
        raise conflict(name, "설치한 지침 구간이 이동했거나 누락됐습니다.")
    start, stop = current.index(begin), current.index(end) + len(end)
    block = current[start:stop]
    if old != new and old not in block.splitlines():
        # 팀이 바꾸거나 지운 글쓰기 기준은 유지하고 나머지 배포 변경만 병합한다.
        if old and new:
            incoming = incoming.replace(b"\n" + new + b"\n", b"\n" + old + b"\n")
        else:
            previous, incoming = previous_rules, incoming_rules
    return current[:start] + merge(name, previous, block, incoming) + current[stop:], None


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
