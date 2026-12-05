"""등록된 백업 사본의 유실 복구 근거를 확인한다. 파일과 진행 기록은 변경하지 않는다."""

from dataclasses import dataclass
from enum import StrEnum, unique
from pathlib import Path, PureWindowsPath

from ..errors import Problem
from ..platforms.windows.paths import windows_path
from ..platforms.windows.files import directory_identity, read_observed_file
from .handoff import (HandoffFileObservation, HandoffReferences, MissingBackupFile,
                      ObservedBackup, observe_handoff_backups)
from .manifest import BackupMember, BackupPresence, parse_backup_manifest


def validate_repair_sources(state_root, references, request):
    """준비 뒤에도 두 목록과 원문의 의미, 현재 정리 차단이 같은지 확인한다.

    사본의 현재 존재/식별은 실행 단계가 확인한다. 복사 완료 뒤 출처가 사라져도
    검증된 후보를 사용하기 위해 목록 확인과 사본 존재 확인을 분리한다.
    """
    if directory_identity(state_root) != request["root_identity"]:
        raise Problem("state_identity_changed", "복구 준비 때의 상태 폴더가 아닙니다.", 3)
    registered = {row["id"]: row for row in references.records["backups"]}
    claims = _claimed_items(references)
    members = []
    for prefix in ("target", "source"):
        identifier = request["backup_id" if prefix == "target" else "source_backup_id"]
        row = registered.get(identifier)
        if row is None or row["manifest_sha256"] != request[prefix + "_manifest_sha256"]:
            raise Problem("repair_input_changed", "복구에 사용한 백업 등록이 달라졌습니다.", 3)
        path = windows_path(row["manifest_path"], relative=True)
        observed, body = read_observed_file(state_root.joinpath(*path.parts))
        if observed.sha256 != row["manifest_sha256"]:
            raise Problem("repair_input_changed", "복구에 사용한 목록 내용이 달라졌습니다.", 3)
        manifest = parse_backup_manifest(body)
        if (manifest.id, manifest.attempt_id) != (row["id"], row["attempt_id"]):
            raise Problem("repair_input_changed", "복구 목록과 등록 식별이 다릅니다.", 3)
        selected = [member for member in (manifest.database, *manifest.files)
                    if member.presence is BackupPresence.PRESENT
                    and path.parent.joinpath(member.path) == PureWindowsPath(request[prefix + "_path"])]
        if not selected or any((m.sha256, m.size) != (request["expected_sha256"], request["expected_size"])
                               for m in selected):
            raise Problem("repair_input_changed", "복구할 파일의 목록과 내용 기준이 다릅니다.", 3)
        if any(_claimed(claims, identifier, request[prefix + "_path"], m) for m in selected):
            raise Problem("repair_cleanup_claimed", "복구 자료의 정리가 확정됐습니다. 기존 파일을 보존하고 확인해 주세요.", 3)
        members.append({_content_key(m) for m in selected})
    if not members[0] & members[1]:
        raise Problem("repair_input_changed", "원문이 다른 사본으로 복구하지 않습니다.", 3)


@unique
class RecoveryBlock(StrEnum):
    CLEANUP_CLAIMED = "cleanup_claimed"
    NO_VERIFIED_COPY = "no_verified_copy"


@dataclass(frozen=True)
class BackupReplacement:
    """유실 사본과 동일한 등록 원문의 대응. 실행 허가나 복구 완료가 아니다."""

    backup_id: str
    missing: MissingBackupFile
    source_backup_id: str
    source: HandoffFileObservation


@dataclass(frozen=True)
class BlockedBackupFile:
    backup_id: str
    missing: MissingBackupFile
    reason: RecoveryBlock


@dataclass(frozen=True)
class BackupRecoveryAssessment:
    references: HandoffReferences
    backups: tuple[ObservedBackup, ...]
    replacements: tuple[BackupReplacement, ...]
    blocked: tuple[BlockedBackupFile, ...]


def _content_key(member: BackupMember):
    # 같은 바이트여도 다른 역할/원본의 자료를 복구 근거로 승격하지 않는다.
    return (member.role, member.root, PureWindowsPath(member.original_path).parts,
            member.artifact_id, member.sha256, member.size)


def _claimed_items(references):
    items = {(row["plan_id"], row["item_id"]): row for row in references.records["cleanup_items"]}
    result = []
    for claim in references.records["cleanup_claims"]:
        item = items.get((claim["plan_id"], claim["item_id"]))
        if item is None:
            raise Problem("invalid_recovery_reference", "정리의 사용 차단 기록에 대응하는 자료가 없습니다.", 3)
        try:
            relative = windows_path(item["path"], relative=True)
            if any(part in ("", ".", "..") for part in item["path"].replace("\\", "/").split("/")):
                raise ValueError("축약한 정리 경로")
        except (ValueError, TypeError) as error:
            raise Problem("invalid_recovery_reference", "정리 대상의 경로를 확인할 수 없어 복구를 보류합니다.", 3) from error
        result.append((item, relative.parts))
    return result


def _claimed(claims, backup_id, path, member):
    parts = tuple(part.casefold() for part in PureWindowsPath(path).parts)
    for item, cleanup_parts in claims:
        if item["backup_id"] == backup_id or (member.artifact_id is not None and item["artifact_id"] == member.artifact_id):
            return True
        if (item["root"] == member.root and item["sha256"] == member.sha256
                and tuple(part.casefold() for part in cleanup_parts)
                == tuple(part.casefold() for part in PureWindowsPath(member.original_path).parts)):
            return True
        if item["root"] in ("state", "bootstrap"):
            prefix = tuple(part.casefold() for part in cleanup_parts)
            if parts[:len(prefix)] == prefix:
                # 정리 충돌을 보수적으로 차단하는 키다. 물리 파일의 동일성으로 사용하지 않는다.
                return True
    return False


def assess_backup_recovery(state_root: Path, references: HandoffReferences) -> BackupRecoveryAssessment:
    """같은 DB에 등록된 백업 안에서만 유실 사본의 동일 내용 출처를 찾는다.

    호출자는 DB 조회를 닫고 상태 루트의 실행 소유를 확인해야 한다. 사용 차단이
    기록된 정리 대상은 되살리거나 출처로 쓰지 않는다. 실제 복구 전 DB/원문/대상을
    다시 대조하고 작업/후보를 기록해야 하며 이 조회 자체는 재개 또는 쓰기 허가가 아니다.
    """
    if not isinstance(references, HandoffReferences):
        raise Problem("invalid_recovery_reference", "같은 DB에서 확인한 백업과 정리 참조가 필요합니다.", 2)
    claims = _claimed_items(references)
    backups = observe_handoff_backups(state_root, references, report_missing=True)
    missing_keys = {
        tuple(part.casefold() for part in PureWindowsPath(item.path).parts)
        for backup in backups for item in backup.missing
    }
    sources = {}
    destinations = {}
    for backup in backups:
        parent = PureWindowsPath(backup.observation.path).parent
        observations = {PureWindowsPath(item.path).parts: item for item in backup.files}
        for member in (backup.manifest.database, *backup.manifest.files):
            if member.presence is not BackupPresence.PRESENT:
                continue
            path = parent.joinpath(member.path).as_posix()
            # 아직 없는 경로는 물리 식별로 별칭을 판별할 수 없다. 상충하거나
            # 대소문자만 다른 목적지를 합쳐 쓰지 않고 판단을 보류한다.
            path_key = tuple(part.casefold() for part in PureWindowsPath(path).parts)
            meaning = (path, member.sha256, member.size)
            previous = destinations.setdefault(path_key, meaning)
            if path_key in missing_keys and previous != meaning:
                raise Problem("backup_path_conflict", "백업 사본의 대상 이름 또는 내용 기준이 겹칩니다. 자동으로 합치지 않습니다.", 3)
            observed = observations.get(PureWindowsPath(path).parts)
            if observed is not None and path_key in missing_keys:
                raise Problem("backup_changed", "없는 것으로 관측한 백업 경로에 파일이 확인됐습니다. 다시 조회해 주세요.", 3)
            if observed is not None and not _claimed(claims, backup.manifest.id, path, member):
                sources.setdefault(_content_key(member), []).append((backup.manifest.id, observed))

    replacements, blocked = [], []
    seen = set()
    for backup in backups:
        for missing in backup.missing:
            key = (backup.manifest.id, missing.path, _content_key(missing.member))
            if key in seen:
                continue
            seen.add(key)
            if _claimed(claims, backup.manifest.id, missing.path, missing.member):
                blocked.append(BlockedBackupFile(backup.manifest.id, missing, RecoveryBlock.CLEANUP_CLAIMED))
                continue
            candidates = sorted(sources.get(_content_key(missing.member), ()), key=lambda item: (item[0], item[1].path))
            if not candidates:
                blocked.append(BlockedBackupFile(backup.manifest.id, missing, RecoveryBlock.NO_VERIFIED_COPY))
                continue
            source_backup_id, source = candidates[0]
            replacements.append(BackupReplacement(backup.manifest.id, missing, source_backup_id, source))
    return BackupRecoveryAssessment(references, backups, tuple(replacements), tuple(blocked))
