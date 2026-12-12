"""선택한 현행 코드 경로의 로컬 커밋과 변경 전후 객체만 점검한다."""

from dataclasses import dataclass
import io
import re

from ..errors import Problem
from .screening import Finding, MAX_INPUT_BYTES, check_content


@dataclass(frozen=True)
class HistoryCheck:
    commits: tuple[str, ...] = ()
    more: bool = False
    shallow: bool = False
    blobs: int = 0
    findings: tuple[Finding, ...] = ()


# 파일 모드와 객체 ID를 그대로 요청한다. 이름 변경으로 허용 밖 옛 경로를 따라가지 않는다.
_REGULAR = {b"100644", b"100755"}
_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_LOCAL = ("--no-lazy-fetch", "--no-replace-objects", "--literal-pathspecs")
# Git의 부호 있는 max-count에 한 건을 더 요청해 뒤에 이력이 남았는지 확인한다.
MAX_HISTORY_LIMIT = (1 << 31) - 2


def _changes(raw, paths, limit):
    """Git raw -z의 커밋 경계와 파일명을 분리한다. 같은 경로가 예전에 디렉터리였을 수도 있다."""
    fields = iter(raw.split(b"\0"))
    commits, blobs = [], {}
    special = False
    for field in fields:
        if not field:
            continue
        if _OID.fullmatch(field):
            if len(commits) == limit:
                return commits, blobs, special, True
            commits.append(field)
            continue
        field = field.lstrip(b"\n")
        if not commits or not field.startswith(b":"):
            raise ValueError("invalid change")
        old_mode, new_mode, old, new, status = field[1:].split()
        path = next(fields, b"").decode("utf-8")
        if not path or status not in (b"A", b"D", b"M", b"T"):
            raise ValueError("invalid path or status")
        if path not in paths:
            special = True
            continue
        for mode, oid in ((old_mode, old), (new_mode, new)):
            if not _OID.fullmatch(oid):
                raise ValueError("invalid object id")
            if mode in _REGULAR:
                blobs[oid] = b"blob"
            elif mode != b"000000":
                special = True
    if raw and not raw.endswith(b"\0"):
        raise ValueError("incomplete history")
    return commits, blobs, special, False


def _check_batch(query, batch):
    stream = io.BytesIO(query.run(*_LOCAL, "cat-file", "--batch", input=b"".join(batch)).stdout)
    for request, (kind, size) in batch.items():
        oid = request.rstrip(b"\n")
        if stream.readline().split() != [oid, kind, str(size).encode()]:
            raise ValueError("object mismatch")
        data = stream.read(size)
        if len(data) != size or stream.read(1) != b"\n":
            raise ValueError("incomplete object")
        if kind == b"commit":
            # 작성자·커미터의 신상 정보나 서명을 문서 근거로 수집하지 않는다.
            _, separator, data = data.partition(b"\n\n")
            if not separator:
                raise ValueError("invalid commit")
        finding = check_content(data)
        if finding:
            yield finding
    if stream.read(1):
        raise ValueError("unexpected object")


def _check_objects(query, objects):
    """파일 수만큼 프로세스를 만들지 않고 크기를 먼저 확인한 뒤 나눠 읽는다."""
    lines = query.run(*_LOCAL, "cat-file", "--batch-check",
                      input=b"".join(oid + b"\n" for oid in objects)).stdout.splitlines()
    batch, total = {}, 0
    for (oid, kind), line in zip(objects.items(), lines, strict=True):
        actual, object_type, length = line.split()
        if oid != actual or kind != object_type or not length.isdigit():
            raise ValueError("invalid object")
        size = int(length)
        if size > MAX_INPUT_BYTES:
            yield Finding.LARGE
            continue
        if batch and total + size > MAX_INPUT_BYTES:
            yield from _check_batch(query, batch)
            batch, total = {}, 0
        batch[oid + b"\n"] = kind, size
        total += size
    if batch:
        yield from _check_batch(query, batch)


def check_history(query, head, paths, limit):
    """현재 커밋에서 허용한 파일 이력만 찾고 남은 범위와 얕은 이력을 명시한다."""
    if type(limit) is not int or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise Problem("invalid_history", "점검할 커밋 수를 양의 정수로 지정하세요.", 2)
    if not head or not paths:
        return HistoryCheck()
    try:
        if not _OID.fullmatch(head.encode()) or any(not path or any(c in path for c in "\0\r\n") for path in paths):
            raise ValueError("invalid history scope")
        shallow = query.run(*_LOCAL, "rev-parse", "--is-shallow-repository").stdout.strip()
        if shallow not in (b"true", b"false"):
            raise ValueError("unknown history depth")
        # --stdin의 -- 이후에는 파일 경로만 허용한다. 빈 목록으로 전체 이력을 조회하지 않는다.
        request = b"--\n" + b"".join(path.encode("utf-8") + b"\n" for path in sorted(paths))
        raw = query.run(*_LOCAL, "log", "--stdin", "--format=%H", "--raw", "-z", "--no-abbrev", "--root",
                        "--no-ext-diff", "--no-textconv", "--no-renames", "--no-notes", "--no-color",
                        "--no-show-signature", "--no-merges", f"--max-count={limit + 1}", head, input=request).stdout
        commits, blobs, special, more = _changes(raw, paths, limit)
        objects = dict.fromkeys(commits, b"commit") | blobs
        findings = [Finding.SPECIAL] if special else []
        if objects:
            findings.extend(_check_objects(query, objects))
        return HistoryCheck(tuple(oid.decode("ascii") for oid in commits), more, shallow == b"true",
                            len(blobs), tuple(findings))
    except (Problem, ValueError) as error:
        raise Problem("history_unavailable", "지정한 이력이나 파일을 대조하지 못했습니다. "
                      "Git의 로컬 객체와 조회 옵션 지원을 확인하거나 이력 없이 현재 파일만 점검하세요.", 3) from error
