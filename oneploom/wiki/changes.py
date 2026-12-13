"""상세 문서에만 사용할 변경 전후 줄과 조사하지 못한 범위를 준비한다."""

from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import re

from ..errors import Problem
from ..projects.git import GitQuery
from .documents import is_guidance
from .history import MAX_HISTORY_LIMIT, check_history, read_blobs
from .requirements import MAX_INPUT_BYTES as MAX_PREPARED_BYTES
from .screening import Finding


# 과거에 삭제한 개인 경로와 연락처도 모델에 전달하지 않는다.
_PRIVATE = re.compile(r"(?i)[a-z]:[\\/]|\\\\|/(?:home|Users|mnt)/|[\w.+-]@[\w.-]+\.\w+|\b(?:\d{1,3}\.){3}\d{1,3}\b")
_CHANGE_BATCH_SIZE = 32


def private_text(text):
    return bool(_PRIVATE.search(text))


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

    def collect(self, rows, query, findings):
        # 원문 객체는 한 묶음에서만 재사용한다. 한 쪽이 의심되면 변경 양쪽을 보류한다.
        for start in range(0, len(rows), _CHANGE_BATCH_SIZE):
            if self.size >= self.available:
                self.skipped += len(rows) - start
                findings.append(Finding.LARGE)
                break
            batch = rows[start:start + _CHANGE_BATCH_SIZE]
            blobs = {}

            def accept(oid, data):
                text = data.decode("utf-8-sig")
                if private_text(text):
                    findings.append(Finding.SENSITIVE)
                else:
                    blobs[oid] = text

            ids = [oid for row in batch for oid in (row.before, row.after) if oid]
            findings.extend(read_blobs(query, ids, accept))
            for row in batch:
                if any(oid and oid not in blobs for oid in (row.before, row.after)):
                    self.skipped += 1
                    continue
                parts = list(_diff(row, blobs))
                size = sum(len(part["text"].encode()) for part in parts)
                if self.size + size > self.available:
                    findings.append(Finding.LARGE)
                    self.skipped += 1
                    continue
                self.parts.extend(parts)
                self.size += size


def _diff(row, blobs):
    """문맥 줄이나 Git 헤더를 넣지 않는다. 인용 위치는 변경 전·후 원본의 줄 번호다."""
    before, after = (re.split(r"\r\n?|\n", blobs.get(oid, "")) for oid in (row.before, row.after))
    for action, a, b, c, d in SequenceMatcher(None, before, after).get_opcodes():
        if action == "equal":
            continue
        for side, lines, first, end in (("before", before, a, b), ("after", after, c, d)):
            text = "\n".join(lines[first:end])
            if text.strip():
                yield {"root": "history", "path": f"{row.commit}/{side}/{row.path}",
                       "commit": row.commit, "file": row.path, "side": side,
                       "first": first + 1, "references": [], "text": text}


def collect_changes(root, inventory, checks, limit, current_bytes):
    if not limit or not inventory.head:
        return None
    paths = {item.entry.path for item in checks.files
             if item.entry.root == "code" and item.entry.tracked and item.observation is not None
             and not is_guidance(item.entry.path) and not private_text(item.entry.path)}
    if not paths:
        return None
    changes = Changes(limit, MAX_PREPARED_BYTES - current_bytes)
    try:
        result = check_history(GitQuery(root), inventory.head, paths, limit, changes=changes)
    except Problem as error:
        if error.reason != "history_unavailable":
            raise
        # 읽다 실패한 일부 묶음을 온전한 변경으로 사용하지 않는다.
        return Changes(limit, changes.available, findings=(Finding.UNAVAILABLE,))
    changes.more, changes.shallow, changes.findings = result.more, result.shallow, result.findings
    return changes
