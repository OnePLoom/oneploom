"""설치한 파일을 읽기 전에 미완료 갱신과 현재 프로젝트의 실행을 대조한다."""

from contextlib import contextmanager, ExitStack

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_root
from ..platforms.windows.ownership import directory_ownership, harness_activity
from ..projects.loading import find_state_database
from ..state.database import inspect_database


def require_stable(db):
    pending = db.execute("SELECT json_extract(t.request_json,'$.operation') FROM harness_updates u "
                         "JOIN tasks t ON t.id=u.task_id WHERE u.outcome IS NULL").fetchone()
    if pending == ("project.detach",):
        raise Problem("harness_detach_pending", "이 사본의 해제가 끝나지 않았습니다. oneploom detach --check로 "
                      "상태와 가능한 다음 작업을 확인하세요.", 3)
    if pending:
        raise Problem("harness_update_pending", "이 사본의 하네스 갱신이 끝나지 않았습니다. 같은 배포본에서 "
                      "oneploom.py update --check로 확인한 뒤 --retry 또는 --restore를 선택하세요.", 3)


@contextmanager
def using_harness(root):
    with ExitStack() as handles:
        with protected_root(root), directory_ownership(root):
            path = find_state_database(root)
            if path is not None:
                with inspect_database(path) as db:
                    require_stable(db)
            handles.enter_context(harness_activity(directory_identity(root)))
        yield
