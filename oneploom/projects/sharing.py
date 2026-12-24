"""현재 작업 사본에서 사용자가 게시를 막은 역할만 관리한다."""

from ..errors import Problem
from ..state.database import inspect_database


def local_only(db, *, required=False):
    # 미배포 시험 DB에 선택 기록이 없을 수 있다. 조회 중 구조를 바꾸거나 허용으로 간주하지 않는다.
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='git_local_only'").fetchone():
        if required:
            raise Problem("git_sharing_unknown", "이 사본의 게시 설정을 확인할 수 없습니다. 기존 기록은 보존하고 "
                          "현재 배포본으로 준비한 사본에서 게시 범위를 확인하세요.", 3)
        return None
    return [row[0] for row in db.execute("SELECT role FROM git_local_only ORDER BY role")]


def check_publication(base, requested):
    with inspect_database(base.state_path) as db:
        roles = local_only(db, required=True)
    for role in roles:
        if role in requested:
            label = "코드" if role == "code" else "WIKI"
            raise Problem("git_local_only", f"{label} 게시가 제한돼 있습니다. 해당 대상을 제외하거나 "
                          f"공유를 원하면 oneploom git {role} allow로 제한을 해제하세요.", 3)
    return roles
