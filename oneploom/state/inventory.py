"""인계 참조와 실제 상태 폴더를 대조한다. 복사나 정리 허가는 만들지 않는다."""

from dataclasses import dataclass
import json
import os
from pathlib import Path, PureWindowsPath
import stat

from ..errors import Problem
from ..platforms.windows.files import FileObservation, directory_identity, protected_directory
from .handoff import (HandoffFileObservation, ObservedBackup, RegisteredHandoffFiles,
                      observe_handoff_file)
from .repair_records import RepairPhase


@dataclass(frozen=True)
class HandoffInventory:
    """같은 등록/백업 관측에 대한 폴더 대조. 부재의 정당성/최종 payload는 별도다."""

    registered: RegisteredHandoffFiles
    backups: tuple[ObservedBackup, ...]
    files: tuple[HandoffFileObservation, ...]
    directories: tuple[str, ...]
    active: HandoffFileObservation | None
    database_entries: tuple[str, ...]


def _entries(directory):
    """순서를 고정하고 현재 lstat을 사용한다. 실패를 빈 목록으로 바꾸지 않는다."""
    result = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                info = os.stat(entry.path, follow_symlinks=False)
                if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                        or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                    raise Problem("unsupported_file", "인계 폴더에 링크나 지원하지 않는 파일 종류가 있습니다. 보존 후 확인해 주세요.", 5)
                result.append((entry.name, stat.S_ISDIR(info.st_mode), info.st_dev, info.st_ino,
                               info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    except OSError as error:
        raise Problem("handoff_listing_failed", "인계 폴더의 전체 목록을 확인하지 못했습니다. 부분 목록으로 진행하지 않습니다.", 3) from error
    return tuple(sorted(result))


def _known_files(registered, backups):
    observations = [observed for item in registered.files for observed in item.observations]
    expected_backups = {row["id"]: row for row in registered.references.records["backups"]}
    if len(backups) != len(expected_backups) or {item.manifest.id for item in backups} != set(expected_backups):
        raise Problem("invalid_handoff_inventory", "같은 DB에서 조회한 모든 백업의 관측이 필요합니다.", 2)
    for item in backups:
        if item.missing:
            raise Problem("incomplete_backup", "유실된 사본이 있는 백업은 인계할 수 없습니다. 복구 상태를 먼저 확인해 주세요.", 3)
        row = expected_backups[item.manifest.id]
        if (item.manifest.attempt_id != row["attempt_id"]
                or item.observation.path != row["manifest_path"]
                or item.observation.file.sha256 != row["manifest_sha256"]):
            raise Problem("handoff_reference_conflict", "백업 관측과 등록 기준이 다릅니다.", 3)
        observations.extend((item.observation, *item.files))
    by_path = {}
    for observed in observations:
        if observed.root_identity != registered.root_identity:
            raise Problem("state_identity_changed", "서로 다른 상태 폴더의 파일 관측을 합칠 수 없습니다.", 3)
        parts = PureWindowsPath(observed.path).parts
        previous = by_path.setdefault(parts, observed)
        if previous.file != observed.file:
            raise Problem("handoff_reference_conflict", "같은 파일 경로의 관측 내용이 다릅니다.", 3)
    return tuple(by_path.values())


def _retained_repair_files(state_root, registered):
    """완료한 복구가 남긴 후보도 인계한다. 미완료 실행은 먼저 재개해야 한다."""
    records = registered.references.records
    repairs = {row["attempt_id"]: row for row in records["backup_repairs"]}
    if any(row["repair_state"] != "ended" or row["unresolved_reason"] is not None
           or row["cancel_requested_at"] is not None for row in repairs.values()):
        raise Problem("handoff_pending_repair", "끝나지 않은 백업 복구가 있습니다. 실제 위치와 기록을 먼저 대조해 주세요.", 3)
    observations = records["repair_observations"]
    parents = {row["previous_id"] for row in observations if row["previous_id"] is not None}
    latest = {row["candidate_id"]: row for row in observations if row["id"] not in parents}
    result = []
    for candidate in records["repair_candidates"]:
        observation = latest.get(candidate["id"])
        if candidate["attempt_id"] not in repairs or observation is None:
            raise Problem("handoff_pending_repair", "복구 후보의 종료 관측을 확인하지 못했습니다.", 3)
        if observation["phase"] == RepairPhase.PLACED:
            # 배치한 사본은 백업 목록에서 현재 내용을 대조한다. 옛 후보 위치는 추가하지 않는다.
            continue
        if observation["phase"] != RepairPhase.RETAINED:
            raise Problem("handoff_pending_repair", "아직 처리 중인 복구 후보가 있습니다.", 3)
        try:
            expected = FileObservation(**json.loads(observation["file_json"]))
        except (ValueError, TypeError) as error:
            raise Problem("invalid_handoff_reference", "보존 후보의 원래 관측을 읽지 못했습니다.", 3) from error
        observed = observe_handoff_file(state_root, candidate["path"])
        if observed.root_identity != registered.root_identity or observed.file != expected:
            raise Problem("handoff_content_mismatch", "보존한 복구 후보가 달라졌습니다. 인계에서 임의로 빼지 않습니다.", 3)
        result.append(observed)
    return tuple(result)


def observe_handoff_inventory(state_root: Path, registered: RegisteredHandoffFiles,
                              backups: tuple[ObservedBackup, ...]) -> HandoffInventory:
    """이미 대조한 등록 파일/백업과 현재 폴더를 연결하고 active를 별도 관측한다.

    호출자는 DB 조회를 닫고 원본의 실행 소유와 쓰기 동결을 확인한다. 알려진 파일의
    부모만 내려가며 미등록 파일/폴더는 읽거나 자동 채택하지 않는다. DB와 sidecar는
    이름/종류만 구별하고 본문은 Backup API에 맡긴다. 폴더 목록과 파일을 재대조하나
    파일시스템 전체의 atomic snapshot은 아니다. 최종 저장/복사 직전 재확인이 필요하다.
    """
    if (not isinstance(state_root, Path) or not isinstance(registered, RegisteredHandoffFiles)
            or not isinstance(backups, tuple) or not all(isinstance(item, ObservedBackup) for item in backups)):
        raise Problem("invalid_handoff_inventory", "같은 인계의 상태 루트, 등록 파일과 백업 관측이 필요합니다.", 2)
    known = _known_files(registered, backups) + _retained_repair_files(state_root, registered)
    # 후보를 찾는 키일 뿐 실제 파일 동일성은 아니다. 이후 보호한 파일 ID/본문을 대조한다.
    candidates = {}
    parents = set()
    for observed in known:
        parts = PureWindowsPath(observed.path).parts
        key = tuple(part.lower() for part in parts)
        candidates.setdefault(key, []).append(observed)
        parents.update(key[:length] for length in range(1, len(key)))

    files, directories, database_entries = [], [], []
    active = None
    seen = set()
    directory_records = []
    with protected_directory(state_root):
        if directory_identity(state_root) != registered.root_identity:
            raise Problem("state_identity_changed", "등록 관측 뒤 상태 폴더가 바뀌었습니다.", 3)
        pending = [()]
        while pending:
            relative = pending.pop()
            directory = state_root.joinpath(*relative)
            with protected_directory(directory):
                identity = directory_identity(directory)
                entries = _entries(directory)
                directory_records.append((directory, identity, entries))
                for name, is_directory, *_ in entries:
                    parts = (*relative, name)
                    key = tuple(part.lower() for part in parts)
                    path = "/".join(parts)
                    if is_directory:
                        if key not in parents:
                            raise Problem("handoff_unregistered_entry", f"인계 참조에 없는 폴더가 있습니다. 자동 수집하지 않습니다: {path}", 3)
                        pending.append(parts)
                        directories.append(path)
                        continue
                    if len(parts) == 1 and name.lower() in {"state.db" + suffix for suffix in ("", "-journal", "-wal", "-shm")}:
                        database_entries.append(path)
                        continue
                    expected = candidates.get(key, ())
                    if not expected and key != ("active.md",):
                        raise Problem("handoff_unregistered_entry", f"인계 참조에 없는 파일이 있습니다. 자동 수집하지 않습니다: {path}", 3)
                    observed = observe_handoff_file(state_root, path)
                    if observed.root_identity != registered.root_identity:
                        raise Problem("state_identity_changed", "목록 확인 중 상태 폴더가 달라졌습니다.", 3)
                    if expected and not any(observed.file == value.file for value in expected):
                        raise Problem("handoff_content_mismatch", f"등록 관측과 실제 파일이 다릅니다: {path}", 3)
                    files.append(observed)
                    seen.add(observed.file.identity)
                    if key == ("active.md",):
                        if active is not None:
                            raise Problem("handoff_path_conflict", "서로 다른 active 파일이 같은 대상 이름으로 해석될 수 있습니다.", 3)
                        active = observed
                if _entries(directory) != entries or directory_identity(directory) != identity:
                    raise Problem("state_identity_changed", "조회 중 인계 폴더 내용이 달라졌습니다.", 3)
        if any(observed.file.identity not in seen for observed in known):
            raise Problem("handoff_file_missing", "등록된 파일이 실제 폴더 목록에 없습니다. 정리된 부재로 추정하지 않습니다.", 3)
        if sum(name.lower() == "state.db" for name in database_entries) != 1:
            raise Problem("handoff_database_missing", "인계 원본의 상태 DB가 하나인지 확인하지 못했습니다.", 3)
        if len({name.lower() for name in database_entries}) != len(database_entries):
            raise Problem("handoff_path_conflict", "서로 다른 DB 보조 파일의 이름이 충돌합니다.", 3)
        # 조회 중 다른 경로의 변경도 확인한다. alias마다 다시 읽어 원래 참조를 보존한다.
        recheck = {PureWindowsPath(item.path).parts: item for item in (*known, *files)}
        for before in recheck.values():
            if observe_handoff_file(state_root, before.path) != before:
                raise Problem("state_identity_changed", "목록 확인 뒤 파일 내용이나 식별이 달라졌습니다.", 3)
        for directory, identity, entries in directory_records:
            with protected_directory(directory):
                if directory_identity(directory) != identity or _entries(directory) != entries:
                    raise Problem("state_identity_changed", "최종 대조에서 인계 폴더가 달라졌습니다.", 3)
        if directory_identity(state_root) != registered.root_identity:
            raise Problem("state_identity_changed", "인계 상태 폴더의 식별이 달라졌습니다.", 3)
    return HandoffInventory(registered, backups, tuple(sorted(files, key=lambda item: item.path)),
                            tuple(sorted(directories)), active, tuple(sorted(database_entries)))
