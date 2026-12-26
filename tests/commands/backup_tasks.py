"""백업할 진행 기록은 파일 위치를 추측하지 않고 실제 작업 등록 절차로 만든다."""

from uuid import uuid4

from oneploom.followup import requests
from oneploom.followup.catalog import session_key
from oneploom.followup.observation import observe
from oneploom.followup.workspace import Workspace
from oneploom.platforms.windows.files import protected_root
from oneploom.platforms.windows.ownership import directory_ownership
from oneploom.projects.exclusion import protected_state_exclusion


def register_task(root, note, *, status="open", scope=None, compact=False, session=None):
    with protected_root(root), directory_ownership(root), protected_state_exclusion(root):
        store = Workspace(root)
        session = session or session_key(str(uuid4()))
        base = requests.run(store, session, "list", {})["base"]
        task = requests.run(store, session, "create", {"base": base, "title": "검증", "status": status,
                                                       "note": note, "scope": scope or {}})
        if compact:
            observe(store, store.load(session, selected_only=True), "pre-compact")
        return task
