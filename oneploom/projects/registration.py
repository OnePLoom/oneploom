"""새 작업 사본에서 실행한 설치 위치를 로컬 발견 정보로 한 번 등록한다."""

import json
import os
from uuid import uuid4

from ..errors import Problem
from ..platforms.windows.files import candidate_file, file_state, rename_file
from ..platforms.windows.ownership import directory_ownership
from ..state.setup import find_setup_records
from .discovery import find_module, resolve_project
from .exclusion import protected_state_exclusion
from .layout import LOCAL_DIRECTORY, SHARED_DIRECTORY
from .loading import find_state_database


def register_module(root, entry_path):
    """첫 준비에 동의한 새 사본만 등록한다. 기존 위치/운영 연결/이력은 교체하지 않는다.

    이 파일은 실행한 설치본에서 다시 계산할 수 있는 발견 정보다. WIKI 변경의
    승인과 저장은 기존 DB 계획이 맡는다. 등록 중단은 같은 명시 진입으로 재시도한다.
    """
    if resolve_project(str(root), root) != root:
        raise Problem("project_mismatch", "확인한 프로젝트 루트에서 첫 연결을 진행해 주세요.", 3)
    with directory_ownership(root):
        module = find_module(root, entry_path=entry_path)
        if module.local is not None or module.path == root / SHARED_DIRECTORY:
            return
        if find_state_database(root) is not None or find_setup_records(root):
            raise Problem("module_registration_recovery_required",
                          "설치 위치 기록 없이 기존 상태 기록이 남아 있습니다. 새 작업 사본으로 등록하지 않습니다. 기존 local.json의 백업과 설치 위치를 먼저 확인해 주세요.", 3)
        with protected_state_exclusion(root, prepare=True):
            area = root / LOCAL_DIRECTORY
            data = {"project_id": module.project_id, "project_root": str(root),
                    "module_path": module.path.relative_to(root).as_posix()}
            body = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf8")
            candidate = area / f"local-{uuid4().hex}.json.pending"
            with candidate_file(candidate) as stream:
                if stream.write(body) != len(body):
                    raise Problem("module_registration_failed", "설치 위치 기록을 끝까지 저장하지 못했습니다. 같은 프로젝트 cli.py connect로 다시 준비해 주세요.", 3)
                stream.flush()
                os.fsync(stream.fileno())
                # 열린 후보를 그대로 옮긴다. 조회 뒤 생긴 local.json도 덮어쓰지 않는다.
                rename_file(stream, area / "local.json", expected=file_state(stream))
            saved = find_module(root)
            if saved.path != module.path or saved.project_id != module.project_id:
                raise Problem("project_mismatch", "등록 후 설치 위치가 달라졌습니다. 남은 파일과 기존 연결을 확인해 주세요.", 3)
