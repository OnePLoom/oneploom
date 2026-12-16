"""최초 보존 기록에서 아직 실행하지 않은 연결 계획을 읽기 전용으로 다시 확인한다."""

from pathlib import Path

from ..errors import Problem
from ..plans.models import PlanReview
from ..plans.review import read_review
from ..platforms.windows.files import directory_identity, protected_directory
from ..platforms.windows.ownership import directory_ownership
from ..state.database import inspect_database
from ..state.setup import find_setup_records
from .connection import resolve_connection
from .folders import inspect_parent
from .discovery import resolve_project
from .loading import find_state_database
from .store import parse_connection_change, read_settings


def load_setup_review(root: Path) -> tuple[Path, PlanReview]:
    """현재 위치의 유일한 최초 후보에서 DB 경로와 저장된 확인 범위를 반환한다.

    첫 계획을 다시 보여주는 조회이며 생성/승인/적용/인계는 하지 않는다. 여러 후보,
    프로젝트 DB와의 공존 또는 실행 이력이 있으면 별도 복구 판단이 필요하다.
    반환은 조회 시점의 관측이다. 실제 반영은 실행 소유를 다시 얻고 원래 계획과
    사용자 확인, 현재 파일을 재대조해야 한다. 정상 운영 조회에서는 호출하지 않는다.
    """
    if not isinstance(root, Path) or resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "확인한 프로젝트 루트에서 최초 기록을 조회해 주세요.", 3)
    # 비정상 종료 관측은 새 생성의 허가가 아니다. 이 경로에서는 읽기 조사만 한다.
    with directory_ownership(root), protected_directory(root):
        if find_state_database(root) is not None:
            raise Problem("setup_recovery_required", "프로젝트 DB가 이미 있습니다. 기존 DB와 최초 기록의 인계 관계를 먼저 확인해 주세요.", 3)
        records = find_setup_records(root)
        if not records:
            raise Problem("setup_record_not_found", "현재 프로젝트 위치에 최초 보존 기록이 없습니다. 이동 또는 기록 유실 여부를 확인해 주세요.", 3)
        if len(records) != 1:
            raise Problem("setup_records_ambiguous", "최초 보존 기록이 여러 개입니다. 최근 기록을 임의로 고르지 않고 관계를 확인해야 합니다.", 3)
        record, = records
        with protected_directory(record):
            path = record / "state.db"
            with inspect_database(path) as db:
                # 구조/외래키의 예비 검사다. 읽기 전용 SQLite에서 CHECK가 생략되는
                # 경우가 있으므로 아래 현용 값/계획의 업무 검사를 대신하지 않는다.
                # 1은 첫 오류에서 멈추는 개수이며 검사할 행/페이지의 제한이 아니다.
                if (db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]
                        or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                    raise Problem("invalid_setup_state", "최초 DB의 무결성 또는 참조 관계가 맞지 않습니다. 원본을 보존하고 복구 상태를 확인해 주세요.", 3)
                saved = read_settings(db, root=root)
                tasks = db.execute("SELECT id,current_choice_id FROM tasks ORDER BY id").fetchmany(2)
                if tasks != [(record.name, None)]:
                    raise Problem("setup_task_mismatch", "최초 폴더와 단일 작업의 연결을 확인하지 못했습니다. 다른 작업을 대신 선택하지 않습니다.", 3)
                if (saved.revision != 0 or saved.values
                        or db.execute("SELECT 1 FROM attempts LIMIT 1").fetchone()
                        or db.execute("SELECT 1 FROM handoffs LIMIT 1").fetchone()):
                    raise Problem("setup_recovery_required", "이미 실행하거나 인계를 시작한 기록입니다. 첫 계획으로 되돌리지 않고 실제 진행을 확인해야 합니다.", 3)
                review = read_review(db, [record.name], operation="wiki.connect")
                plan, before, after, revision, _, _ = parse_connection_change(review.scope_json)
                expected = {"project_id": saved.project_id, "project_root": str(root)}
                if plan["target"] != expected:
                    raise Problem("project_mismatch", "저장된 첫 계획의 프로젝트가 현재 대상과 다릅니다.", 3)
                context = plan["change"]["context"]
                if before != saved.values or revision != saved.revision:
                    raise Problem("connection_changed", "계획 준비 뒤 연결 기준이 달라졌습니다. 같은 계획으로 처리하지 않습니다.", 3)
                if "wiki_parent_identity" in context:
                    matches = inspect_parent(root, Path(after["wiki_path"])) == context["wiki_parent_identity"]
                else:
                    connection = resolve_connection(root, after)
                    matches = (str(connection.wiki_root) == after["wiki_path"]
                               and directory_identity(connection.wiki_root) == context["wiki_identity"])
                if not matches:
                    raise Problem("connection_changed", "계획의 WIKI 폴더가 달라졌습니다. 현재 조건을 다시 확인해 주세요.", 3)
    return path, review
