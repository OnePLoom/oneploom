"""이번 연결에서 사용자 답변을 기다리는 후보와 원래 선택 조건을 찾는다."""

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import PureWindowsPath

from ..errors import Problem
from ..platforms.windows.paths import windows_path
from .feedback import Decision
from .history import MAX_HISTORY_LIMIT
from .requirements import valid_statement


def workspace_key(store, project_identity, wiki_identity):
    values = [store.db_id, store.project_id, store.revision, project_identity, wiki_identity]
    return sha256(json.dumps(values).encode()).hexdigest()


@dataclass(frozen=True)
class ReviewScope:
    workspace: str
    includes: tuple[str, ...]
    excludes: tuple[str, ...]
    wiki_excludes: tuple[str, ...]
    features: tuple[str, ...]
    documents: tuple[str, ...]
    max_documents: int | None
    change_limit: int | None = None

    def __post_init__(self):
        if self.change_limit is not None and (type(self.change_limit) is not int
                                              or not 1 <= self.change_limit <= MAX_HISTORY_LIMIT):
            raise ValueError("invalid history limit")
        if (not self.includes or not isinstance(self.workspace, str) or len(self.workspace) != 64
                or self.max_documents is not None and (type(self.max_documents) is not int or self.max_documents < 1)):
            raise ValueError("invalid scope")
        for name in self.features:
            if not valid_statement(name):
                raise ValueError("invalid feature")
        for value in self.includes + self.excludes + self.wiki_excludes + self.documents:
            if not valid_statement(value):
                raise ValueError("invalid path")
            if value != "." and ".." in windows_path(value, relative=True).parts:
                raise ValueError("invalid parent")

    @classmethod
    def capture(cls, store, inventory, args):
        # 코드와 외부 WIKI의 상대 경로는 서로 다른 기준점으로 되돌린다.
        try:
            scope = cls(workspace_key(store, inventory.project_identity, inventory.wiki_identity),
                        inventory.includes, inventory.excludes, inventory.wiki_excludes,
                        tuple(sorted(set(args.feature or ()))),
                        tuple(PureWindowsPath(name).as_posix() for name in args.document or ()),
                        args.max_documents, args.change_limit)
        except ValueError:
            # 보관하면 안 되는 이름은 생략해서 범위를 넓히지 않고 원래 범위의 --review만 허용한다.
            return None
        return asdict(scope)

    @classmethod
    def restore(cls, values):
        if not isinstance(values, dict):
            raise ValueError("invalid scope")
        fields = dict(values)
        for name in ("includes", "excludes", "wiki_excludes", "features", "documents"):
            if not isinstance(fields[name], list):
                raise ValueError("invalid scope")
            fields[name] = tuple(fields[name])
        return cls(**fields)

    def check(self, inventory):
        if (inventory.includes, inventory.excludes, inventory.wiki_excludes) != (
                self.includes, self.excludes, self.wiki_excludes):
            raise Problem("resume_scope_changed", "저장한 경로 또는 제외 범위가 달라졌습니다. "
                          "원래 범위와 실제 위치를 확인해 주세요. 의견은 적용하지 않았습니다.", 3)


def open_items(feedback):
    return [number for number, answer in enumerate(feedback.answers, 1) if answer.incomplete]


def check_answers(before, after):
    """답변에 같은 항목의 시행 조건을 붙여도 확정한 항목과 다른 요구는 바꾸지 않는다."""
    if len(after.answers) == len(before.answers):
        for old, new in zip(before.answers, after.answers):
            if old == new:
                continue
            if (len(old.conditions) != len(new.conditions)
                    or any(a is not None and a != b for a, b in zip(old.conditions, new.conditions))):
                break
            if (old.decision not in (Decision.PENDING, Decision.DEFERRED)
                    and replace(old, conditions=new.conditions) != new):
                break
        else:
            return
    raise Problem("resume_answer_mismatch", "미검토·보류 항목과 답이 남은 질문만 처리할 수 있습니다. "
                  "기존 답을 바꾸거나 별개 요구를 추가하려면 원래 범위의 --review --edit를 사용하세요.", 3)
