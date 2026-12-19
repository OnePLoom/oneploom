"""현재 문서의 변경안을 보여 주고 실제 사용자 확인이 있는 범위만 저장한다."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import os
from pathlib import PureWindowsPath
import sys

from ..errors import Problem
from ..platforms.windows.files import observe_stream, protected_file, protected_root
from ..platforms.windows.ownership import analysis_ownership, directory_ownership
from ..projects.config import parse_json
from ..wiki.screening import MAX_INPUT_BYTES
from .prompts import confirm


def _changed():
    return Problem("draft_changed", "문서, 검토 의견 또는 연결이 바뀌었습니다. --draft 번호로 현재 "
                   "변경안을 다시 확인하세요. 이전 허가를 사용하지 않았습니다.", 3)


def approval(plan, args, *, display):
    continuing = plan.get("continue_batch")
    if not args.json:
        if continuing:
            return None
        if not sys.stdin.isatty():
            raise Problem("confirmation_required", "터미널에서 변경안을 확인하거나 --json --input -로 "
                          "명시적으로 승인한 변경안을 전달하세요.", 3)
        display(plan)
        question = "표시한 문서 변경과 필요한 위치 연결을 함께 반영할까요?"
        response, yes = confirm(sys.stdin, sys.stdout, question, default=False)
        if not yes:
            raise Problem("user_cancelled", "문서 반영을 취소했습니다. 기존 문서와 검토 의견은 그대로입니다.", 4)
        return {"channel": "terminal", "response": response, "input_ref": plan["plan_ref"]}
    try:
        if sys.stdin.isatty():
            raise ValueError
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_INPUT_BYTES + 1)
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        if len(text.encode()) > MAX_INPUT_BYTES:
            raise ValueError
        request = parse_json(text)
        if continuing:
            if request != {"decision": "continue", "plan_ref": plan["plan_ref"]}:
                raise ValueError
            return None
        if (not isinstance(request, dict) or set(request) != {"plan_ref", "decision", "evidence"}
                or request["decision"] != "approved" or not isinstance(request["evidence"], dict)
                or set(request["evidence"]) != {"channel", "response"}
                or request["evidence"]["channel"] != "agent"
                or request["evidence"]["response"] not in ("y", "Y")):
            raise ValueError
    except (ValueError, RecursionError, UnicodeError) as error:
        raise Problem("invalid_document_approval", "확인한 plan_ref, 승인 결정과 명시적 동의를 나타내는 y가 필요합니다. "
                      "문서를 변경하지 않았습니다.", 2) from error
    if request["plan_ref"] != plan["plan_ref"]:
        raise _changed()
    return {**request["evidence"], "input_ref": plan["plan_ref"]}


@dataclass(frozen=True)
class DraftFile:
    detail: dict
    content: bytes = field(repr=False)

    @classmethod
    def prepare(cls, role, path, before, content):
        return cls({"role": role.value, "path": path, "before": asdict(before) if before else None,
                    "after_sha256": sha256(content).hexdigest(), "after_size": len(content)}, content)


def read_current(wiki, name, inputs):
    path = wiki / name
    checked = next((f for f in inputs.checks.files if f.entry.root == "wiki"
                    and PureWindowsPath(f.entry.path) == PureWindowsPath(name)), None)
    if not checked or not checked.observation:
        raise _changed()
    with protected_file(path, read_shared=True) as stream:
        if os.fstat(stream.fileno()).st_size != checked.observation.size:
            raise _changed()
        before, current = observe_stream(stream, path, read_content=True)
    if before != checked.observation:
        raise _changed()
    return before, current


def change_request(store, wiki, inputs, task):
    return {"target": {"project_id": store.project_id, "project_root": str(store.root), "wiki_root": str(wiki),
                       "wiki_identity": inputs.inventory.wiki_identity, "connection_revision": store.revision},
            "request": {"operation": "wiki.reconstruct", "analysis_id": task.record.id,
                        "analysis_ref": task.record.input_ref, "review_ref": task.reference}}


@contextmanager
def approved_workspace(root, wiki, task):
    """사용자 승인 뒤에만 두 루트를 다시 열고, 원문 대조부터 저장 확인까지 보호한다."""
    with protected_root(root), protected_root(wiki):
        with analysis_ownership(task.record.source_ref), directory_ownership(root), directory_ownership(wiki):
            yield
