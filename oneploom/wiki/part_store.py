"""복원 단계가 여러 요청일 때만 시도와 검증된 부분 결과를 기록한다."""

from dataclasses import dataclass
from hashlib import sha256
import json

from ..errors import Problem
from ..projects.config import parse_json


def _changed():
    return Problem("analysis_changed", "분할 복원의 진행 상태 또는 입력이 변경됐습니다. "
                   "기존 기록과 원래 범위를 확인하세요. 자동 재전송하지 않습니다.", 3)


@dataclass(frozen=True)
class Progress:
    unit: int
    total: int
    started: int
    received: int
    blocked: bool

    @property
    def pending(self):
        return self.received < self.started

    def summary(self):
        return {"unit": self.unit, "total": self.total, "received": self.received, "pending": self.pending,
                "blocked": self.blocked}


def progress(db, number):
    # 원고 크기를 실제로 확인한 뒤 작성 또는 검토 횟수가 늘 수 있다.
    rows = db.execute("SELECT unit,MAX(total),MAX(part),count(result),count(*) FROM reconstruction_parts "
                      "WHERE analysis_id=? GROUP BY unit", (number,)).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise _changed()
    unit, total, last, received, count = rows[0]
    if last != count or count - received not in (0, 1):
        raise _changed()
    blocked = False
    if received == last and last < total:
        ref, = db.execute("SELECT input_ref FROM reconstruction_parts WHERE analysis_id=? AND unit=? AND part=?",
                          (number, unit, last)).fetchone()
        result = Part(number, unit, last, total, ref).reserve(db, retry=False)
        blocked = result.get("blocked", False)
    return Progress(unit, total, last, received, blocked)


@dataclass(frozen=True)
class Part:
    number: int
    unit: int
    ordinal: int
    total: int
    input_ref: str

    @property
    def key(self):
        return self.number, self.unit, self.ordinal, self.total, self.input_ref

    def digest(self, text):
        return sha256(json.dumps([self.key, text]).encode()).hexdigest()

    def reserve(self, db, *, retry):
        row = db.execute("SELECT total,input_ref,result,result_sha256 FROM reconstruction_parts "
                         "WHERE analysis_id=? AND unit=? AND part=?", self.key[:3]).fetchone()
        if row is None:
            if retry:
                raise _changed()
            db.execute("INSERT INTO reconstruction_parts(analysis_id,unit,part,total,input_ref) "
                       "VALUES(?,?,?,?,?)", self.key)
            return None
        total, ref, text, digest = row
        if total != self.total or ref != self.input_ref:
            raise _changed()
        if text is None:
            if not retry:
                raise _changed()
            return None
        if self.digest(text) != digest:
            raise _changed()
        return parse_json(text)

    def finish(self, db, value):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        cursor = db.execute("UPDATE reconstruction_parts SET result=?,result_sha256=? WHERE analysis_id=? "
                            "AND unit=? AND part=? AND total=? AND input_ref=? AND result IS NULL",
                            (text, self.digest(text), *self.key))
        if cursor.rowcount != 1:
            raise _changed()
        return db.execute("SELECT pause_requested FROM reconstruction_parts WHERE analysis_id=? "
                          "AND unit=? AND part=?", self.key[:3]).fetchone()[0]


def pause(db, number):
    cursor = db.execute("UPDATE reconstruction_parts SET pause_requested=1 "
                        "WHERE analysis_id=? AND result IS NULL", (number,))
    if cursor.rowcount != 1:
        raise Problem("no_active_part", "진행 중인 분할 요청을 찾지 못했습니다. --resume으로 기록을 확인하세요.", 3)


def settle(db, number, unit):
    db.execute("DELETE FROM reconstruction_parts WHERE analysis_id=? AND unit=?", (number, unit))
