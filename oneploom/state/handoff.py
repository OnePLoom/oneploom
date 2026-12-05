"""최초 기록 인계의 내용 기준. 전체 수신/활성화는 아직 수행하지 않는다."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from types import MappingProxyType
from collections.abc import Mapping

from ..errors import Problem
from ..plans.validation import is_identifier
from ..platforms.windows.files import (FileObservation, directory_identity, observe_file,
                                       protected_directory, read_observed_file)
from ..platforms.windows.paths import windows_path
from .content import _check_reader, iter_database_content
from .database import _check_runtime
from .manifest import BackupManifest, BackupMember, BackupPresence, parse_backup_manifest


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


@dataclass(frozen=True)
class RegisteredHandoffFile:
    """같은 실제 파일의 경로별 관측과 등록 참조. 원래 DB 행은 바꾸지 않는다."""

    observations: tuple[HandoffFileObservation, ...]
    artifact_ids: tuple[str, ...]
    backup_ids: tuple[str, ...]


@dataclass(frozen=True)
class RegisteredHandoffFiles:
    """DB 조회 기준에 연결된 등록 파일 관측. 전체 인계 목록이나 복사 허가가 아니다."""

    references: HandoffReferences
    root_identity: str
    files: tuple[RegisteredHandoffFile, ...]


@dataclass(frozen=True)
class MissingBackupFile:
    """목록에는 존재로 기록됐으나 조회 시 찾지 못한 사본. 정리된 부재의 승인이 아니다."""

    path: str
    member: BackupMember


@dataclass(frozen=True)
class ObservedBackup:
    """목록과 명시된 존재 사본의 관측. 부재 설명을 현재 파일 부재로 승인하지 않는다."""

    manifest: BackupManifest
    observation: HandoffFileObservation
    files: tuple[HandoffFileObservation, ...]
    missing: tuple[MissingBackupFile, ...] = ()


def _handoff_file_path(relative_path):
    try:
        relative = windows_path(relative_path, relative=True)
        if any(part in ("", ".", "..") for part in relative_path.replace("\\", "/").split("/")):
            raise ValueError("축약하지 않은 상대 파일 경로가 필요합니다.")
        if len(relative.parts) == 1 and relative.name.casefold() in {
            "state.db" + suffix for suffix in ("", "-journal", "-wal", "-shm")
        }:
            raise ValueError("현용 DB와 보조 파일은 일반 파일 조회 대상이 아닙니다.")
    except ValueError as error:
        raise Problem("invalid_handoff_file", "인계할 일반 파일의 상태 루트와 상대 경로를 확인해 주세요.", 2) from error
    return relative


def observe_handoff_file(state_root: Path, relative_path: str) -> HandoffFileObservation:
    """상태 루트 밖으로 나가지 않고 일반 파일의 본문/식별을 확인한다.

    루트가 이 인계에 속하는지는 호출자가 먼저 확인해야 한다. 없는 파일을 정리된
    부재로 인정하거나 경로를 자동 교정하지 않으며, DB/일반 파일은 쓰지 않는다.
    실제 파일 관측은 DB 조회 트랜잭션을 닫은 뒤 수행하고 목록 저장 전 재대조한다.
    """
    if not isinstance(state_root, Path):
        raise Problem("invalid_handoff_file", "인계할 상태 루트의 절대 Path를 확인해 주세요.", 2)
    relative = _handoff_file_path(relative_path)

    with protected_directory(state_root):
        root_identity = directory_identity(state_root)
        observation = observe_file(state_root.joinpath(*relative.parts))
        if directory_identity(state_root) != root_identity:
            raise Problem("state_identity_changed", "파일을 확인하는 동안 상태 폴더 식별이 달라졌습니다. 기존 자료를 보존해 주세요.", 3)
        result = HandoffFileObservation(relative_path, root_identity, observation)
    return result


def observe_registered_handoff_files(state_root: Path, references: HandoffReferences) -> RegisteredHandoffFiles:
    """state 등록 자료와 백업 목록 파일을 실제 본문과 대조한다.

    DB 조회를 닫고 같은 인계의 원본 루트 소유를 확인한 호출자가 사용한다. 정리
    기록으로 대상을 제외하지 않으며, 부재/불일치/중단은 부분 성공으로 반환하지
    않는다. 백업 내부 사본, active/과거 관측, 정리된 부재와 미등록 파일은 아직
    해석하지 않는다. 파일 전체의 동시 snapshot이 아니므로 저장/복사 전 재대조한다.
    """
    if not isinstance(state_root, Path) or not isinstance(references, HandoffReferences):
        raise Problem("invalid_handoff_request", "상태 루트와 같은 인계에서 조회한 DB 참조가 필요합니다.", 2)

    # 같은 경로의 여러 등록을 먼저 모은다. 구분자만 비교하고 대소문자/Unicode는
    # 바꾸지 않는다. 문자열을 소문자로 만든 결과로 실제 파일의 동일성을 추정하지 않는다.
    by_path = {}
    registrations = [
        (row["path"], row["sha256"], "artifacts", row["id"])
        for row in references.records["artifacts"] if row["root"] == "state"
    ]
    registrations.extend(
        (row["manifest_path"], row["manifest_sha256"], "backups", row["id"])
        for row in references.records["backups"]
    )
    for path, digest, table, identifier in registrations:
        parts = _handoff_file_path(path).parts
        if (not is_identifier(identifier) or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            raise Problem("invalid_handoff_reference", "등록 파일의 식별자와 SHA-256 형식을 확인해 주세요.", 3)
        group = by_path.setdefault(parts, [])
        if group and group[0][1] != digest:
            raise Problem("handoff_reference_conflict", f"같은 인계 경로의 등록 내용이 다릅니다: {path}", 3)
        group.append((path, digest, table, identifier))
    for group in by_path.values():
        group.sort()

    by_identity = {}
    with protected_directory(state_root):
        root_identity = directory_identity(state_root)
        for group in sorted(by_path.values(), key=lambda rows: rows[0][0]):
            path, expected, _, _ = group[0]
            observed = observe_handoff_file(state_root, path)
            if observed.root_identity != root_identity:
                raise Problem("state_identity_changed", "등록 파일을 확인하는 동안 상태 폴더 식별이 달라졌습니다.", 3)
            if observed.file.sha256 != expected:
                raise Problem("handoff_content_mismatch", f"등록 내용과 실제 인계 파일이 다릅니다: {path}", 3)
            previous = by_identity.get(observed.file.identity)
            if previous and previous.observations[0].file != observed.file:
                raise Problem("state_identity_changed", "같은 실제 파일의 인계 관측이 서로 다릅니다. 다시 확인해 주세요.", 3)
            artifacts = tuple(row[3] for row in group if row[2] == "artifacts")
            backups = tuple(row[3] for row in group if row[2] == "backups")
            observations = (observed,)
            if previous:
                # 별칭을 하나의 새 경로로 덮어쓰지 않는다. 후속 재대조에 쓸 관측을 남긴다.
                observations = previous.observations + observations
                artifacts = previous.artifact_ids + artifacts
                backups = previous.backup_ids + backups
            by_identity[observed.file.identity] = RegisteredHandoffFile(
                observations, tuple(sorted(artifacts)), tuple(sorted(backups))
            )
        if directory_identity(state_root) != root_identity:
            raise Problem("state_identity_changed", "등록 파일을 확인하는 동안 상태 폴더 식별이 달라졌습니다.", 3)
        result = RegisteredHandoffFiles(
            references, root_identity,
            tuple(sorted(by_identity.values(), key=lambda item: item.observations[0].path)),
        )
    return result


def observe_handoff_backups(state_root: Path, references: HandoffReferences, *,
                           report_missing: bool = False) -> tuple[ObservedBackup, ...]:
    """같은 DB 조회의 등록 목록을 읽고 그 내부의 명시된 사본만 대조한다.

    목록의 부모를 백업 내부 상대경로의 기준으로 삼는다. 원래 code/wiki 경로는
    열지 않고, 목록에 들어 있는 다른 목록/DB의 내부를 재귀 탐색하지 않는다.
    DB 사본의 복원 가능성, 목록의 명시 부재와 현재 정리 허용은 별도 판정이다.
    전체 파일의 한 시점 snapshot은 아니므로 최종 인계 전 다시 대조해야 한다.
    복구 진단의 report_missing은 사본 부재만 별도 반환한다. 목록 유실/변경,
    접근 오류와 내용 불일치를 무시하지 않으며 missing이 있으면 인계에 사용할 수 없다.
    """
    if (not isinstance(state_root, Path) or not isinstance(references, HandoffReferences)
            or type(report_missing) is not bool):
        raise Problem("invalid_handoff_request", "상태 루트와 같은 인계에서 조회한 DB 참조가 필요합니다.", 2)
    registrations = references.records["backups"]
    for row in registrations:
        _handoff_file_path(row["manifest_path"])
        if (not all(is_identifier(row[key]) for key in ("id", "attempt_id"))
                or not isinstance(row["manifest_sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", row["manifest_sha256"]) is None):
            raise Problem("invalid_handoff_reference", "백업 등록의 식별자와 목록 해시를 확인해 주세요.", 3)

    result = []
    by_identity = {}
    with protected_directory(state_root):
        root_identity = directory_identity(state_root)
        for row in registrations:
            relative = _handoff_file_path(row["manifest_path"])
            observation, body = read_observed_file(state_root.joinpath(*relative.parts))
            previous = by_identity.setdefault(observation.identity, observation)
            if previous != observation:
                raise Problem("state_identity_changed", "같은 백업 파일의 관측 내용이 달라졌습니다.", 3)
            if observation.sha256 != row["manifest_sha256"]:
                raise Problem("handoff_content_mismatch", "백업 목록 원문이 DB 등록과 다릅니다. 원문을 보존해 주세요.", 3)
            manifest = parse_backup_manifest(body)
            if manifest.id != row["id"] or manifest.attempt_id != row["attempt_id"]:
                raise Problem("handoff_reference_conflict", "백업 목록과 DB의 백업/시도 식별자가 다릅니다.", 3)
            manifest_file = HandoffFileObservation(row["manifest_path"], root_identity, observation)
            observed_paths = {}
            files = []
            missing = []
            for member in (manifest.database, *manifest.files):
                if member.presence is not BackupPresence.PRESENT:
                    continue
                # 원래 위치가 아니라 백업 안의 상대경로만 사용한다. 원문 표기는 manifest에 남는다.
                path = relative.parent.joinpath(member.path).as_posix()
                parts = _handoff_file_path(path).parts
                observed = observed_paths.get(parts)
                if observed is None:
                    try:
                        observed = observe_handoff_file(state_root, path)
                    except Problem as error:
                        if report_missing and error.reason == "file_not_found":
                            missing.append(MissingBackupFile(path, member))
                            continue
                        raise
                    observed_paths[parts] = observed
                if observed.root_identity != root_identity:
                    raise Problem("state_identity_changed", "백업 사본을 확인하는 동안 상태 폴더가 달라졌습니다.", 3)
                if observed.file.identity == observation.identity:
                    raise Problem("invalid_backup_manifest", "백업 목록이 자신을 사본으로 가리킵니다. 인계하지 않습니다.", 3)
                previous = by_identity.setdefault(observed.file.identity, observed.file)
                if previous != observed.file:
                    raise Problem("state_identity_changed", "같은 백업 사본의 관측 내용이 달라졌습니다.", 3)
                if (observed.file.sha256, observed.file.size) != (member.sha256, member.size):
                    raise Problem("handoff_content_mismatch", f"백업 사본이 목록의 내용과 다릅니다: {path}", 3)
                files.append(observed)
            result.append(ObservedBackup(manifest, manifest_file, tuple(files), tuple(missing)))
        if directory_identity(state_root) != root_identity:
            raise Problem("state_identity_changed", "백업을 확인하는 동안 상태 폴더가 달라졌습니다.", 3)
    return tuple(result)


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
        "backup_repairs": "SELECT r.*,a.state AS repair_state,a.unresolved_reason,a.cancel_requested_at "
                          "FROM main.backup_repairs r JOIN main.attempts a ON a.id=r.attempt_id "
                          "ORDER BY r.attempt_id COLLATE BINARY",
        "repair_candidates": "SELECT * FROM main.repair_candidates ORDER BY attempt_id COLLATE BINARY, sequence",
        "repair_observations": "SELECT * FROM main.repair_observations ORDER BY id COLLATE BINARY",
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
