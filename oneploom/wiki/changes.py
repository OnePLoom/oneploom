"""상세 문서에만 사용할 변경 전후 줄과 조사하지 못한 범위를 준비한다."""

from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import re

from ..errors import Problem
from ..projects.git import GitQuery
from .batches import fits_lines
from .documents import is_guidance
from .history import MAX_HISTORY_LIMIT, check_history, read_hunks, read_objects
from .requirements import MAX_INPUT_BYTES as MAX_PREPARED_BYTES
from .screening import Finding


_CHANGE_BATCH_SIZE = 32


@dataclass
class Changes:
    limit: int
    available: int
    parts: list = field(default_factory=list, repr=False)
    size: int = 0
    skipped: int = 0
    more: bool = False
    shallow: bool = False
    findings: tuple = ()

    def summary(self):
        return {"limit": None if self.limit == MAX_HISTORY_LIMIT else self.limit,
                "commits": list(dict.fromkeys(p["commit"] for p in self.parts)),
                "bytes": self.size, "skipped": self.skipped, "more": self.more, "shallow": self.shallow,
                "findings": dict(Counter(self.findings))}

    def sources(self, current):
        return current + [{**part, "source": n} for n, part in enumerate(self.parts, len(current) + 1)]

    def collect(self, rows, query, findings, versions, working, paths):
        # 원문 객체는 한 묶음에서만 재사용한다. 한 쪽이 의심되면 변경 양쪽을 보류한다.
        order = {}
        totals = {} if Finding.SPECIAL in findings else Counter(r.commit for r in rows)
        for start in range(0, len(rows), _CHANGE_BATCH_SIZE):
            if self.size >= self.available:
                self.skipped += len(rows) - start
                findings.append(Finding.LARGE)
                break
            batch = rows[start:start + _CHANGE_BATCH_SIZE]
            blobs = {}

            def accept(oid, data):
                blobs[oid] = data.decode("utf-8-sig")

            selected = {oid: paths[oid] for row in batch for oid in (row.before, row.after) if oid}
            findings.extend(read_objects(query, selected, accept))
            approved = [r for r in batch if all(not oid or oid in blobs for oid in (r.before, r.after))]
            self.skipped += len(batch) - len(approved)
            changes = read_hunks(query, approved, totals)
            for row in approved:
                rank = order.setdefault(row.commit, len(order) + 1)
                current = None
                if row.after and versions.get(row.path) == row.after:
                    current = working[row.path]
                    del versions[row.path]
                parts = list(_diff(row, blobs, rank, current, changes.get((row.before, row.after), [])))
                size = sum(len(part["text"].encode()) for part in parts)
                # 자료 번호는 현재 파일을 다 모은 뒤 정하므로 자릿수의 상한으로 확인한다.
                if self.size + size > self.available or any(
                        not fits_lines(dict(part, source=MAX_PREPARED_BYTES)) for part in parts):
                    findings.append(Finding.LARGE)
                    self.skipped += 1
                    continue
                self.parts.extend(parts)
                self.size += size


def _lines(text):
    return re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+", text)


def _ranges(lines, hunks, index):
    """Git은 LF로 줄을 센다. CR만 쓴 본문도 원문에 표시한 줄 번호로 돌려준다."""
    spans = [hunk[index] for hunk in hunks]
    if any(line.endswith("\r") for line in lines):
        ends = [0] + [n for n, line in enumerate(lines, 1) if line.endswith("\n") or n == len(lines)]
        if any(b >= len(ends) for _, b in spans):
            raise ValueError("missing original line")
        spans = [(ends[a], ends[b]) for a, b in spans]
    return spans


def _diff(row, blobs, rank, current, hunks):
    """커밋에서 바뀐 줄과 작업 사본 비교에 필요한 문맥을 구별한다."""
    before, after = (_lines(blobs.get(oid, "")) for oid in (row.before, row.after))
    # 생성과 삭제는 파일 전체가 근거다. 수정은 검사를 통과한 두 객체의 구간만 쓴다.
    for index, (side, lines) in enumerate((("before", before), ("after", after))):
        edits = _ranges(lines, hunks, index) if row.before and row.after else [(0, len(lines))]
        spans = [(max(0, a - 8), min(len(lines), b + 8)) for a, b in edits]
        baseline = current is not None and side == "after"
        if baseline:
            # Windows 체크아웃에서 줄바꿈만 바뀌어 파일 전체를 다시 보내지 않는다.
            matcher = SequenceMatcher(None, [s.rstrip("\r\n") for s in after],
                                      [s.rstrip("\r\n") for s in _lines(current)])
            spans.extend((g[0][1], g[-1][2]) for g in matcher.get_grouped_opcodes(n=8))
        regions = []
        for start, end in sorted(spans):
            if regions and start <= regions[-1][1]:
                regions[-1][1] = max(end, regions[-1][1])
            elif start < end:
                regions.append([start, end])
        pos = 0
        for first, end in regions:
            ranges = []
            while pos < len(edits) and edits[pos][0] < end:
                a, b = edits[pos]
                if a < b:
                    ranges.append([a + 1, b])
                pos += 1
            yield {"root": "history", "path": f"{row.commit}/{side}/{row.path}",
                   "commit": row.commit, "order": rank, "file": row.path, "side": side,
                   **({"head_version": True} if baseline else {}),
                   "changed": ranges, "first": first + 1, "references": [], "text": "".join(lines[first:end])}


def collect_changes(root, inventory, checks, limit, current_bytes, working):
    if not limit or not inventory.head:
        return None
    paths = {item.entry.path for item in checks.files
             if item.entry.root == "code" and item.entry.tracked and item.observation is not None
             and not is_guidance(item.entry.path)}
    if not paths:
        return None
    changes = Changes(limit, MAX_PREPARED_BYTES - current_bytes)
    try:
        result = check_history(GitQuery(root), inventory.head, paths, limit, changes=changes, working=working)
    except Problem as error:
        if error.reason != "history_unavailable":
            raise
        # 읽다 실패한 일부 묶음을 온전한 변경으로 사용하지 않는다.
        return Changes(limit, changes.available, findings=(Finding.UNAVAILABLE,))
    changes.more, changes.shallow, changes.findings = result.more, result.shallow, result.findings
    return changes
