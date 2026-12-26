"""작업 사본별 목록과 대화의 현재 선택. 어떤 일을 이어갈지는 호출자가 결정한다."""

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import time
from uuid import UUID, uuid4

from ..errors import Problem


LABELS = {"open": "진행", "waiting": "답변 대기", "paused": "보류"}


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def session_key(value):
    """명령 환경과 훅 입력에서 같은 대화만 찾는다. 대화 원본 식별자는 기록하지 않는다."""
    try:
        session = UUID(value) if isinstance(value, str) else None
        if session and session.int and str(session) == value.lower():
            return digest("session", str(session))
    except ValueError:
        pass
    return None


def command_session(env):
    key = session_key(env.get("CODEX_THREAD_ID"))
    if "CODEX_SESSION_ID" in env and session_key(env["CODEX_SESSION_ID"]) != key:
        return None
    return key


def changed():
    return Problem("followup_changed", "작업 선택이나 기록이 달라졌습니다. 현재 목록과 해당 작업을 다시 확인한 뒤 "
                   "바뀐 내용과 함께 저장하세요. 실행을 반복하지 마세요.", 3)


def invalid():
    return Problem("followup_invalid", "작업 기록과 요청이 맞지 않습니다. oneploom followup list로 현재 상태를 확인하세요.", 3)


def task_path(key):
    if not isinstance(key, str) or len(key) != 32 or any(char not in "0123456789abcdef" for char in key):
        raise invalid()
    return f"tasks/{key}/"


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    status: str
    at_root: bool
    revision: str
    wiki_identity: str | None
    files: dict
    keep: bool = False

    def __post_init__(self):
        task_path(self.id)
        if (not isinstance(self.title, str) or not self.title.strip() or not self.title.isprintable()
                or not isinstance(self.status, str) or self.status not in LABELS or not isinstance(self.files, dict)):
            raise invalid()

    @property
    def folder(self):
        return "" if self.at_root else task_path(self.id)

    def info(self):
        result = {"id": self.id, "title": self.title, "status": self.status}
        if self.status == "waiting":
            result["question"] = "do_not_ask"
        return result


@dataclass(frozen=True)
class Selection:
    session: str
    task: str
    visit: str
    selected_ms: int

    def accepts(self, event):
        """이전 선택에서 뒤늦게 도착한 관측을 현재 작업에 붙이지 않는다."""
        if (session_key(event.get("session_id")) != self.session or event.get("agent_id")
                or event.get("agent_type") or event.get("hook_event_name") != "PreCompact"):
            return False
        try:
            turn = UUID(event["turn_id"])
        except (ValueError, AttributeError, TypeError, KeyError):
            return False
        # 훅에 선택 번호가 없다. 시점을 담은 턴만 사용하고, 같은 턴에 바뀐 선택도 추측하지 않는다.
        return turn.version == 7 and self.selected_ms < turn.int >> 80 <= time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Catalog:
    revision: str
    latest: str | None
    index_stamp: str | None
    tasks: dict[str, Task]
    selection: Selection | None
    pending: dict | None
    other_selections: frozenset[str] = frozenset()
    active_visits: frozenset[str] = frozenset()

    @property
    def current(self):
        return self.selection.task if self.selection else None

    def index(self):
        """표시는 DB에서만 만든다. 편집된 목록에서 경로나 선택을 역으로 가져오지 않는다."""
        lines = ["# 이어갈 작업", ""]
        for task in self.tasks.values():
            label = task.title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            last = " (마지막 선택)" if task.id == self.latest else ""
            lines.append(f"- [{label}]({task.folder}active.md) — {LABELS[task.status]}{last}")
        return ("\n".join(lines) + "\n").encode()

    def select(self, key, session):
        if not session:
            raise Problem("followup_session_required", "이 대화를 구별할 수 없습니다. 목록과 지정한 기록만 조회하고 "
                          "원래 Codex 대화에서 전환하거나 저장하세요.", 3)
        if key not in self.tasks:
            raise changed()
        if key == self.current:
            return self
        # 중단됐다가 나중에 확정할 수도 있다. 관측의 시작 시점은 실제 DB 반영 시에 정한다.
        choice = Selection(session, key, uuid4().hex, 0)
        return replace(self, selection=choice, latest=key)

    def without(self, key):
        return replace(self, tasks={i: t for i, t in self.tasks.items() if i != key},
                       latest=None if self.latest == key else self.latest,
                       selection=None if self.current == key else self.selection)


def read_catalog(db, session, *, selected_only=False):
    state = db.execute("SELECT revision, latest, index_stamp, pending FROM followup_registry WHERE singleton=1").fetchone()
    row = db.execute("SELECT session_key, task_id, visit, selected_ms FROM followup_sessions WHERE session_key=?",
                     (session,)).fetchone() if session else None
    sql = "SELECT id, title, status, at_root, revision, wiki_identity, files_json, keep FROM followup_tasks"
    rows = db.execute(sql + " WHERE id=?", (row[1] if row else None,)) if selected_only else db.execute(sql + " ORDER BY rowid")
    tasks = {i: Task(i, label, status, bool(main), rev, wiki, json.loads(files), bool(keep))
             for i, label, status, main, rev, wiki, files, keep in rows}
    if not state:
        if tasks or row:
            raise invalid()
        return Catalog("", None, None, {}, None, None)
    if row and row[1] not in tasks:
        raise invalid()
    others = frozenset()
    visits = frozenset()
    if selected_only and row:
        visits = frozenset(v for v, in db.execute("SELECT visit FROM followup_sessions WHERE task_id=?", (row[1],)))
    elif session and not selected_only:
        others = frozenset(t for t, in db.execute("SELECT DISTINCT task_id FROM followup_sessions WHERE session_key<>?",
                                                  (session,)))
    return Catalog(*state[:3], tasks, Selection(*row) if row else None,
                   json.loads(state[3]) if state[3] else None, others, visits)


def record_pending(db, previous, pending):
    """파일을 바꾸기 전에 전환을 기록한다. 이전 연결의 판본이 다르면 진행하지 않는다."""
    db.execute("INSERT OR IGNORE INTO followup_registry(singleton,revision) VALUES(1,'')")
    result = db.execute("UPDATE followup_registry SET pending=? WHERE singleton=1 AND revision=? AND pending IS ?",
                        (json.dumps(pending) if pending else None, previous.revision,
                         json.dumps(previous.pending) if previous.pending else None))
    if result.rowcount != 1:
        raise changed()


def changes(previous, target):
    """영향받은 행만 보존한다. 다른 창의 선택은 복제하지 않는다."""
    return {"upsert": [asdict(t) for k, t in target.tasks.items() if t != previous.tasks.get(k)],
            "remove": [k for k in previous.tasks if k not in target.tasks],
            "select": asdict(target.selection) if target.selection and target.selection != previous.selection else None,
            "index": target.index_stamp, "latest": target.latest}


def apply_changes(db, delta, revision):
    for key in delta["remove"]:
        db.execute("DELETE FROM followup_tasks WHERE id=?", (key,))
    for values in delta["upsert"]:
        item = Task(**values)
        db.execute("INSERT INTO followup_tasks(id,title,status,at_root,revision,wiki_identity,files_json,keep) "
                   "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,status=excluded.status,"
                   "at_root=excluded.at_root,revision=excluded.revision,wiki_identity=excluded.wiki_identity,"
                   "files_json=excluded.files_json,keep=excluded.keep",
                   (item.id, item.title, item.status, item.at_root, item.revision,
                    item.wiki_identity, json.dumps(item.files), item.keep))
    if delta["select"]:
        visit = Selection(**delta["select"])
        db.execute("INSERT INTO followup_sessions(session_key,task_id,visit,selected_ms) VALUES(?,?,?,?) "
                   "ON CONFLICT(session_key) DO UPDATE SET task_id=excluded.task_id,visit=excluded.visit,"
                   "selected_ms=excluded.selected_ms", (visit.session, visit.task, visit.visit, time.time_ns() // 1_000_000))
    db.execute("UPDATE followup_registry SET revision=?,latest=?,index_stamp=? WHERE singleton=1",
               (revision, delta["latest"], delta["index"]))
