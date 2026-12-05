"""최초 기록 인계의 내용 기준. 전체 수신/활성화는 아직 수행하지 않는다."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
from pathlib import Path
from types import MappingProxyType
from collections.abc import Mapping

from ..errors import Problem
from ..plans.validation import is_identifier
from ..platforms.windows.files import FileObservation, directory_identity, observe_file, protected_directory
from ..platforms.windows.paths import windows_path
from .content import _check_reader, iter_database_content
from .database import _check_runtime


@dataclass(frozen=True)
class HandoffReferences:
    """같은 DB 내용에 대응하는 파일 참조. 실제 파일 목록/존재 확인이나 복사 허가가 아니다."""

    handoff_id: str
    database_sha256: str
    records: Mapping[str, tuple]


@dataclass(frozen=True)
class HandoffFileObservation:
    """알려진 상태 루트의 명시된 파일 하나. 최종 인계 목록이나 파일의 필수 여부가 아니다."""

    path: str
    root_identity: str
    file: FileObservation


def observe_handoff_file(state_root: Path, relative_path: str) -> HandoffFileObservation:
    """상태 루트 밖으로 나가지 않고 일반 파일의 본문/식별을 확인한다.

    루트가 이 인계에 속하는지는 호출자가 먼저 확인해야 한다. 없는 파일을 정리된
    부재로 인정하거나 경로를 자동 교정하지 않으며, DB/일반 파일은 쓰지 않는다.
    실제 파일 관측은 DB 조회 트랜잭션을 닫은 뒤 수행하고 목록 저장 전 재대조한다.
    """
    try:
        if not isinstance(state_root, Path):
            raise ValueError("상태 루트의 절대 Path가 필요합니다.")
        relative = windows_path(relative_path, relative=True)
        if any(part in ("", ".", "..") for part in relative_path.replace("\\", "/").split("/")):
            raise ValueError("축약하지 않은 상대 파일 경로가 필요합니다.")
        if len(relative.parts) == 1 and relative.name.casefold() in {
            "state.db" + suffix for suffix in ("", "-journal", "-wal", "-shm")
        }:
            raise ValueError("현용 DB와 보조 파일은 일반 파일 조회 대상이 아닙니다.")
    except ValueError as error:
        raise Problem("invalid_handoff_file", "인계할 일반 파일의 상태 루트와 상대 경로를 확인해 주세요.", 2) from error

    with protected_directory(state_root):
        root_identity = directory_identity(state_root)
        observation = observe_file(state_root.joinpath(*relative.parts))
        if directory_identity(state_root) != root_identity:
            raise Problem("state_identity_changed", "파일을 확인하는 동안 상태 폴더 식별이 달라졌습니다. 기존 자료를 보존해 주세요.", 3)
        result = HandoffFileObservation(relative_path, root_identity, observation)
    return result


def database_fingerprint(db, *, handoff_id):
    """준비된 인계 행 하나만 제외한 DB 지문을 반환하며 진행 기록에는 쓰지 않는다."""
    if not is_identifier(handoff_id):
        raise Problem("invalid_handoff_request", "내용을 고정할 인계 시도 식별자를 확인해 주세요.", 2)
    digest = hashlib.sha256()
    with closing(iter_database_content(db, handoff_id=handoff_id)) as records:
        for record in records:
            digest.update(record)
    return digest.hexdigest()


def read_handoff_references(db, *, handoff_id) -> HandoffReferences:
    """준비된 인계의 한 조회 트랜잭션에서 파일 참조와 관리 근거를 읽는다.

    보관 자료는 retired 여부로 제외하지 않는다. code/wiki 역할과 과거 관측도
    원래 값으로 반환하며 현재 파일의 해시/부재로 해석하지 않는다. 반환 뒤 실제
    파일 대조, 백업 목록 해석과 필수 의존 판정이 필요하고 저장 전에는 원래 인계와
    내용 지문을 재대조해야 한다. 이 호출은 파일을 열거나 DB 기록을 바꾸지 않는다.
    """
    sqlite3 = _check_runtime()
    digest = database_fingerprint(db, handoff_id=handoff_id)
    # 읽을 관계와 기본 키 순서는 제품 스키마의 고정 입력이다. 사용자 SQL을 받지 않는다.
    queries = {
        "artifacts": "SELECT * FROM main.artifacts ORDER BY id COLLATE BINARY",
        "backups": "SELECT * FROM main.backups ORDER BY id COLLATE BINARY",
        "transitions": "SELECT * FROM main.transitions ORDER BY attempt_id COLLATE BINARY",
        "attempt_files": "SELECT * FROM main.attempt_files ORDER BY attempt_id COLLATE BINARY, change_id COLLATE BINARY, slot COLLATE BINARY",
        "active_observations": "SELECT id, task_id, plan_id, active_hash, state, sequence, created_at, ended_at "
                               "FROM main.attempts WHERE active_hash IS NOT NULL ORDER BY id COLLATE BINARY",
        "resource_holds": "SELECT * FROM main.resource_holds ORDER BY id COLLATE BINARY",
        "cleanup_plans": "SELECT * FROM main.cleanup_plans ORDER BY plan_id COLLATE BINARY",
        "cleanup_items": "SELECT * FROM main.cleanup_items ORDER BY plan_id COLLATE BINARY, item_id COLLATE BINARY",
        "cleanup_decisions": "SELECT * FROM main.cleanup_decisions ORDER BY id COLLATE BINARY",
        "cleanup_claims": "SELECT * FROM main.cleanup_claims ORDER BY plan_id COLLATE BINARY, item_id COLLATE BINARY",
        "cleanup_observations": "SELECT * FROM main.cleanup_observations ORDER BY id COLLATE BINARY",
    }
    records = {}
    for name, statement in queries.items():
        with closing(db.cursor()) as cursor:
            # 연결의 row_factory는 바꾸지 않는다. Row의 열 이름과 원래 값을 함께 보존한다.
            cursor.row_factory = sqlite3.Row
            records[name] = tuple(cursor.execute(statement))
    _check_reader(db)
    return HandoffReferences(handoff_id, digest, MappingProxyType(records))
