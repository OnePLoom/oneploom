"""고정한 인계 목록의 일반 파일 본문을 복사하고 같은 생성 기록으로 재개한다.

권한/추가 스트림의 보존이나 최종 수신/활성화는 수행하지 않는다. 반환된 본문
관측만으로 전체 인계 완료를 선언하면 안 된다.
"""

import json
from pathlib import Path

from ..errors import Problem
from ..platforms.windows import files
from ..platforms.windows.ownership import directory_ownership
from .access import HandoffPhase, connection_location, same_location
from .database import SCHEMA_VERSION, transaction
from .handoff import HandoffFileObservation, observe_handoff_file
from .handoff_copy import _check_no_companions, resume_handoff_copy
from .handoff_format import CopyPhase, HandoffPresence, relative_file
from .handoff_progress import record_copy_progress
from .handoff_records import (_check_frozen_content, _same_transfer, handoff_transaction,
                              read_handoff_record)
from .inventory import _entries


def _inspect_tree(root, record, payload, *, source):
    """알려진 부모만 내려가며 미등록/빠진 파일과 폴더를 확인한다."""
    location = record.source if source else record.target
    progress = (json.loads(record.copy_progress_json) if record.copy_progress_json is not None
                else {"directories": [], "files": []})
    manifest = {item["path"]: item for item in payload["files"] if item["presence"] == HandoffPresence.PRESENT}
    known_files = (manifest if source else {item["path"]: item for item in progress["files"]})
    known_directories = (dict.fromkeys(payload["directories"]) if source else
                         {item["path"]: item["identity"] for item in progress["directories"]})
    found, found_directories, directory_records = {}, set(), []
    with files.protected_directory(root):
        if files.directory_identity(root) != location.root_identity:
            raise Problem("handoff_location_changed", "인계 목록을 확인할 상태 폴더가 바뀌었습니다.", 3)
        pending = [""]
        while pending:
            relative = pending.pop()
            directory = root.joinpath(*relative.split("/")) if relative else root
            with files.protected_directory(directory):
                identity, entries = files.directory_identity(directory), _entries(directory)
                if relative and not source and identity != known_directories[relative]:
                    raise Problem("handoff_copy_conflict", "생성한 대상 폴더의 식별이 바뀌었습니다.", 3)
                directory_records.append((directory, identity, entries))
                for name, is_directory, *_ in entries:
                    path = relative + "/" + name if relative else name
                    if not relative and name == "state.db" and not is_directory:
                        continue
                    if is_directory:
                        if path not in known_directories:
                            raise Problem("handoff_unregistered_entry", f"인계 생성/목록에 없는 폴더를 보존합니다: {path}", 3)
                        found_directories.add(path)
                        pending.append(path)
                    else:
                        if path not in known_files:
                            raise Problem("handoff_unregistered_entry", f"인계 생성/목록에 없는 파일을 보존합니다: {path}", 3)
                        observed = observe_handoff_file(root, path)
                        expected_identity = (manifest[path]["basis"]["identity"] if source else known_files[path]["identity"])
                        if observed.file.identity != expected_identity:
                            raise Problem("handoff_copy_conflict", "기록한 실제 파일과 현재 대상이 다릅니다.", 3)
                        entry = manifest[path]
                        if (observed.file.sha256, observed.file.size) != (entry["sha256"], entry["size"]):
                            raise Problem("handoff_copy_mismatch", "부분 파일 또는 바뀐 본문이 있습니다. 덮지 않고 보존합니다.", 3)
                        found[path] = observed
        if found.keys() != known_files.keys() or found_directories != known_directories.keys():
            raise Problem("handoff_file_missing", "인계 목록/생성 기록의 파일 또는 폴더가 없습니다.", 3)
        for directory, identity, entries in directory_records:
            with files.protected_directory(directory):
                if files.directory_identity(directory) != identity or _entries(directory) != entries:
                    raise Problem("handoff_copy_conflict", "인계 폴더 목록이 조회 중 바뀌었습니다.", 3)
        for path, observed in found.items():
            if observe_handoff_file(root, path) != observed:
                raise Problem("handoff_copy_conflict", "목록 조회 뒤 인계 파일이 바뀌었습니다.", 3)
    return found


def copy_handoff_file_contents(source: Path, *, db_id: str, handoff_id: str) -> tuple[HandoffFileObservation, ...]:
    """준비된 DB 사본과 일반 파일의 생성/본문 확인을 이어간다.

    호출자는 프로젝트 승인, 제외 효력와 실행 소유를 확인해야 한다. 소유를 기록한
    온전한 사본만 재사용하고 부분 파일/미등록 잔여 파일은 보존 후 중단한다. DB
    기록은 파일을 쓰기 전과 검증 후 짧게 저장하며 원본 일반 이력을 수정하지 않는다.
    """
    if not isinstance(source, Path):
        raise Problem("invalid_state_request", "확인한 인계 원본 DB 경로가 필요합니다.", 2)
    with directory_ownership(source.parent):
        expected = resume_handoff_copy(source, db_id=db_id, handoff_id=handoff_id)
        if expected.phase is not HandoffPhase.PREPARED:
            raise Problem("handoff_wrong_phase", "이미 수신한 인계는 복사 단계로 돌아가지 않습니다.", 3)
        target = Path(expected.target.path)
        with directory_ownership(target.parent), files.protected_database(target) as identity:
            if identity != expected.target.database_identity:
                raise Problem("handoff_location_changed", "인계 대상 DB의 식별이 달라졌습니다.", 3)
            with transaction(source, db_id=db_id, schema_version=SCHEMA_VERSION) as original:
                prepared = read_handoff_record(original, handoff_id)
                _same_transfer(prepared, expected)
                if prepared.phase is not HandoffPhase.PREPARED or not same_location(prepared.source, connection_location(original)):
                    raise Problem("handoff_wrong_phase", "현재 원본의 준비 상태와 실제 위치를 다시 확인해야 합니다.", 3)
                _check_frozen_content(original, prepared)
                with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION) as copied:
                    record = read_handoff_record(copied, handoff_id)
                    _same_transfer(record, expected)
                    if record.phase is not HandoffPhase.PREPARED or not same_location(record.target, connection_location(copied)):
                        raise Problem("handoff_wrong_phase", "현재 대상의 준비 상태와 실제 위치를 다시 확인해야 합니다.", 3)
                    payload = _check_frozen_content(copied, record)
                _check_no_companions(source)
                _check_no_companions(target)
                _inspect_tree(source.parent, prepared, payload, source=True)
                observed = _inspect_tree(target.parent, record, payload, source=False)
                progress = (json.loads(record.copy_progress_json) if record.copy_progress_json is not None
                            else {"directories": [], "files": []})

                def remember(path, identity, *, phase=None, file=None):
                    nonlocal record
                    with handoff_transaction(target, db_id=db_id, handoff_id=handoff_id) as db:
                        record = record_copy_progress(db, record, path=path, identity=identity, phase=phase, file=file)

                existing_directories = {item["path"] for item in progress["directories"]}
                for relative in sorted(payload["directories"], key=lambda name: (len(relative_file(name).parts), name)):
                    if relative not in existing_directories:
                        destination = target.parent.joinpath(*relative_file(relative).parts)
                        with files.protected_directory(destination, create=True, exclusive=True):
                            remember(relative, files.directory_identity(destination))
                for entry in payload["files"]:
                    if entry["presence"] == HandoffPresence.ABSENT:
                        continue
                    relative = entry["path"]
                    destination = target.parent.joinpath(*relative_file(relative).parts)
                    if relative in observed:
                        result = observed[relative].file
                    else:
                        baseline = files.FileObservation(entry["basis"]["identity"], entry["sha256"], entry["size"],
                                                         entry["basis"]["file_id"])
                        result = files.copy_verified_file(source.parent.joinpath(*relative_file(relative).parts), destination,
                            expected=baseline, on_created=lambda created: remember(relative, created.identity, phase=CopyPhase.CREATED))
                    with files.verified_file(destination, expected=result):
                        remember(relative, result.identity, phase=CopyPhase.VERIFIED, file=result)
                # 본문 복사는 최종 수신이 아니다. 양쪽의 잔여 파일과 본문을 다시 확인한다.
                _inspect_tree(source.parent, prepared, payload, source=True)
                found = _inspect_tree(target.parent, record, payload, source=False)
                with transaction(target, db_id=db_id, schema_version=SCHEMA_VERSION) as copied:
                    final = read_handoff_record(copied, handoff_id)
                    if final != record:
                        raise Problem("handoff_copy_conflict", "본문 확인 뒤 인계 진행 기록이 달라졌습니다.", 3)
                    _check_frozen_content(copied, final)
                return tuple(found[path] for path in sorted(found))
