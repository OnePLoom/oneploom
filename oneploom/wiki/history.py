"""선택한 현행 코드 경로의 로컬 커밋과 변경 전후 객체를 읽는다."""

from collections import Counter, defaultdict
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


@dataclass(frozen=True)
class Change:
    commit: str
    path: str
    before: bytes | None
    after: bytes | None


def _changes(raw, paths, limit):
    """Git raw -z의 커밋 경계와 파일명을 분리한다. 같은 경로가 예전에 디렉터리였을 수도 있다."""
    fields = iter(raw.split(b"\0"))
    commits, changes = [], []
    special = False
    for field in fields:
        if not field:
            continue
        if _OID.fullmatch(field):
            if len(commits) == limit:
                return commits, changes, special, True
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
        if not _OID.fullmatch(old) or not _OID.fullmatch(new):
            raise ValueError("invalid object id")
        if any(mode not in _REGULAR and mode != b"000000" for mode in (old_mode, new_mode)):
            special = True
            continue
        changes.append(Change(commits[-1].decode("ascii"), path, old if old_mode in _REGULAR else None,
                              new if new_mode in _REGULAR else None))
    if raw and not raw.endswith(b"\0"):
        raise ValueError("incomplete history")
    return commits, changes, special, False


def _blob_paths(rows):
    """동일한 Git 객체가 다른 경로에도 쓰이면 한 경로의 구문만으로 예외를 허용하지 않는다."""
    paths = {}
    for row in rows:
        for oid in (row.before, row.after):
            if oid and paths.setdefault(oid, row.path) != row.path:
                paths[oid] = ""
    return paths


def _check_batch(query, batch, collect):
    stream = io.BytesIO(query.run(*_LOCAL, "cat-file", "--batch", input=b"".join(batch)).stdout)
    for request, (kind, size, path) in batch.items():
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
        finding = check_content(data, code_path=path)
        if finding:
            yield finding
        elif collect:
            collect(oid, data)
    if stream.read(1):
        raise ValueError("unexpected object")


def read_objects(query, objects, collect=None):
    """내용을 크기별로 나눠 검사한다. 경로가 None이면 커밋, 빈 문자열이면 경로가 겹친 파일이다."""
    lines = query.run(*_LOCAL, "cat-file", "--batch-check",
                      input=b"".join(oid + b"\n" for oid in objects)).stdout.splitlines()
    batch, total = {}, 0
    for (oid, path), line in zip(objects.items(), lines, strict=True):
        kind = b"commit" if path is None else b"blob"
        actual, object_type, length = line.split()
        if oid != actual or kind != object_type or not length.isdigit():
            raise ValueError("invalid object")
        size = int(length)
        if size > MAX_INPUT_BYTES:
            yield Finding.LARGE
            continue
        if batch and total + size > MAX_INPUT_BYTES:
            yield from _check_batch(query, batch, collect)
            batch, total = {}, 0
        batch[oid + b"\n"] = kind, size, path or ""
        total += size
    if batch:
        yield from _check_batch(query, batch, collect)


def _head_versions(query, head, paths):
    """현재 경로에 실제로 있는 Git 객체 번호만 묶어 확인한다. 인덱스 본문은 읽지 않는다."""
    if not paths:
        return {}
    request = b"".join(f"{head}:{path}\n".encode() for path in paths)
    lines = query.run(*_LOCAL, "cat-file", "--batch-check", input=request).stdout.splitlines()
    versions = {}
    for path, line in zip(paths, lines, strict=True):
        oid, _, info = line.partition(b" ")
        if _OID.fullmatch(oid) and info.startswith(b"blob "):
            versions[path] = oid
    return versions


def check_history(query, head, paths, limit, *, changes=None, working=None):
    """점검은 설명까지 검사한다. 분석 준비는 변경 파일만 받고 커밋 본문은 열지 않는다."""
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
        # 얕은 복제의 경계를 최초 추가로 전송하지 않는다. 로컬 점검은 경계 자체도 확인한다.
        parents = ("--min-parents=1",) if changes is not None and shallow == b"true" else ()
        raw = query.run(*_LOCAL, "log", "--stdin", "--topo-order", "--format=%H", "--raw", "-z", "--no-abbrev", "--root",
                        "--no-ext-diff", "--no-textconv", "--no-renames", "--no-notes", "--no-color",
                        "--no-show-signature", "--no-merges", *parents, f"--max-count={limit + 1}", head, input=request).stdout
        commits, rows, special, more = _changes(raw, paths, limit)
        blobs = _blob_paths(rows)
        findings = [Finding.SPECIAL] if special else []
        if changes is None:
            objects = dict.fromkeys(commits) | blobs
            if objects:
                findings.extend(read_objects(query, objects))
        else:
            edited = sorted({row.path for row in rows if working and row.path in working})
            changes.collect(rows, query, findings, _head_versions(query, head, edited), working, blobs)
        return HistoryCheck(tuple(oid.decode("ascii") for oid in commits), more, shallow == b"true",
                            len(blobs), tuple(findings))
    except (Problem, ValueError) as error:
        raise Problem("history_unavailable", "지정한 이력이나 파일을 대조하지 못했습니다. "
                      "Git의 로컬 객체와 조회 옵션 지원을 확인하거나 이력 없이 현재 파일만 점검하세요.", 3) from error


_PATCH = re.compile(rb"^index ([a-f0-9]+)\.\.([a-f0-9]+)|^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def _span(number, count):
    """Git의 빈 구간은 직전 줄 번호를 준다. 반열림 구간으로 통일한다."""
    length = int(count) if count else 1
    start = int(number) - int(length > 0)
    return start, start + length


def read_hunks(query, approved, totals):
    """줄의 반복 여부와 무관하게 Git이 표시한 변경을 쓴다. 본문과 파일명은 패치에서 가져오지 않는다."""
    checked = Counter(row.commit for row in approved)
    batches = defaultdict(list)
    for row in approved:
        if row.before and row.after and row.before != row.after:
            # 일부만 허용한 커밋에는 다른 커밋의 경로가 섞이지 않게 한다.
            key = None if checked[row.commit] == totals.get(row.commit) else row.commit
            batches[key].append(row)
    result = {}
    for rows in batches.values():
        commits = dict.fromkeys(row.commit for row in rows)
        paths = dict.fromkeys(row.path for row in rows)
        request = "\n".join([*commits, "--", *paths, ""]).encode()
        raw = query.run(*_LOCAL, "log", "--stdin", "--no-walk=unsorted", "--format=", "--no-merges",
                        "--no-ext-diff", "--no-textconv", "--no-renames", "--no-notes", "--no-color",
                        "--no-show-signature", "--diff-filter=M", "--text", "--patch", "--full-index",
                        "--minimal", "--unified=0", "--inter-hunk-context=0", input=request).stdout
        expected = {(r.before, r.after) for r in rows}
        pair = None
        for match in _PATCH.finditer(raw):
            old, new, a, m, b, n = match.groups()
            if old:
                pair = old, new
                if pair not in expected:
                    raise ValueError("unexpected file pair")
                result[pair] = []
            elif pair is not None:
                result[pair].append((_span(a, m), _span(b, n)))
        if any(not result.get(pair) for pair in expected):
            raise ValueError("missing edit ranges")
    return result


def read_descriptions(query, commits):
    """전용 로컬 선택 화면에서 요청한 커밋만 읽는다. 본문 전체 검사 뒤 헤더 없는 내용을 반환한다."""
    try:
        ids = [commit.encode("ascii") for commit in commits]
        if not ids or any(not _OID.fullmatch(oid) for oid in ids):
            raise ValueError
        messages = {}

        def collect(oid, data):
            messages[oid.decode()] = data.decode("utf-8-sig")

        issues = tuple(read_objects(query, dict.fromkeys(ids), collect))
        if issues:
            raise Problem("description_unavailable", "민감 자료 의심 또는 크기·형식 제한으로 커밋 설명을 보류했습니다. "
                          "다른 커밋을 선택하거나 설명 없이 기존 후보를 검토하세요.", 3)
        return messages
    except (ValueError, Problem) as error:
        if isinstance(error, Problem) and error.reason == "description_unavailable":
            raise
        raise Problem("history_unavailable", "선택한 설명을 읽지 못했습니다. 원래 이력을 확인하세요.", 3) from error
