"""인계 파일의 내용, 등록 참조와 허용된 부재를 같은 고정 목록에 연결한다."""

from enum import StrEnum, unique
from pathlib import PureWindowsPath
import re

from ..errors import Problem
from ..plans.validation import is_identifier, json_object
from ..platforms.windows.paths import windows_path
from .handoff import HandoffFileObservation
from .inventory import HandoffInventory
from .manifest import BackupPresence
from .repair_records import RepairPhase


@unique
class HandoffPresence(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"


@unique
class ReferenceKind(StrEnum):
    ARTIFACT = "artifact"
    BACKUP = "backup"
    BACKUP_MEMBER = "backup_member"
    REPAIR_CANDIDATE = "repair_candidate"
    ACTIVE = "active"


def relative_file(value):
    path = windows_path(value, relative=True)
    value.encode("utf-8")
    if any(part in ("", ".", "..") for part in value.replace("\\", "/").split("/")):
        raise ValueError("unambiguous relative path required")
    if len(path.parts) == 1 and path.name.casefold() in {"state.db" + end for end in ("", "-journal", "-wal", "-shm")}:
        raise ValueError("live database is not a general file")
    return path


def validate_file_manifest(value):
    """저장 형식을 검사한다. 실제 파일/DB 참조와 부재의 허가는 생성 단계에서 확인한다."""
    if not isinstance(value, list):
        raise ValueError("file inventory required")
    seen, references = set(), set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("file entry required")
        presence = HandoffPresence(item["presence"])
        keys = {"refs", "root", "path", "presence", "basis"}
        if presence is HandoffPresence.PRESENT:
            keys |= {"sha256", "size"}
        if item.keys() != keys or item["root"] != "state":
            raise ValueError("file contract changed")
        path = relative_file(item["path"])
        key = tuple(part.casefold() for part in path.parts)
        if key in seen:
            raise ValueError("duplicate file path")
        seen.add(key)
        refs = item["refs"]
        if not isinstance(refs, list) or not refs or refs != sorted(refs, key=json_object):
            raise ValueError("sorted references required")
        for ref in refs:
            if not isinstance(ref, dict):
                raise ValueError("reference object required")
            kind = ReferenceKind(ref["kind"])
            fields = {"kind", "id"} | ({"index"} if kind is ReferenceKind.BACKUP_MEMBER else set())
            if ref.keys() != fields or not is_identifier(ref["id"]):
                raise ValueError("invalid reference")
            if kind is ReferenceKind.BACKUP_MEMBER and (type(ref["index"]) is not int or ref["index"] < 0):
                raise ValueError("invalid backup member")
            if kind is ReferenceKind.ACTIVE and (ref["id"] != "active.md" or key != ("active.md",)):
                raise ValueError("active reference changed")
            reference = json_object(ref)
            if reference in references:
                raise ValueError("reference assigned more than once")
            references.add(reference)
        basis = item["basis"]
        if presence is HandoffPresence.PRESENT:
            if (not isinstance(basis, dict) or basis.keys() != {"kind", "identity"}
                    or basis["kind"] != "observed" or not is_identifier(basis["identity"])
                    or not isinstance(item["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is None
                    or type(item["size"]) is not int or item["size"] < 0):
                raise ValueError("invalid file observation")
        elif (basis != {"kind": "not_created"}
              or refs != [{"kind": ReferenceKind.ACTIVE.value, "id": "active.md"}]):
            # 정리 이력만 보고 유실된 등록 자료를 부재로 승격하지 않는다.
            raise ValueError("absence is not verified")
    if value != sorted(value, key=lambda item: item["path"]):
        raise ValueError("sorted files required")
    if json_object({"kind": ReferenceKind.ACTIVE.value, "id": "active.md"}) not in references:
        raise ValueError("active presence is not recorded")


def build_file_manifest(inventory):
    """같은 관측의 참조를 묶는다. 원문/과거 DB 값은 바꾸지 않고 파일을 다시 열지 않는다."""
    try:
        if not isinstance(inventory, HandoffInventory):
            raise ValueError("inventory required")
        root = inventory.registered.root_identity
        entries = {}
        for observed in inventory.files:
            if not isinstance(observed, HandoffFileObservation) or observed.root_identity != root:
                raise ValueError("same source root required")
            relative_file(observed.path)
            if observed.file.identity in entries:
                raise ValueError("physical file listed more than once")
            entries[observed.file.identity] = {"refs": [], "root": "state", "path": observed.path,
                "presence": HandoffPresence.PRESENT.value, "basis": {"kind": "observed", "identity": observed.file.identity},
                "sha256": observed.file.sha256, "size": observed.file.size}

        def attach(observed, ref):
            entry = entries.get(observed.file.identity)
            if (entry is None or observed.root_identity != root
                    or (entry["sha256"], entry["size"]) != (observed.file.sha256, observed.file.size)
                    or PureWindowsPath(entry["path"]) != PureWindowsPath(observed.path)):
                raise ValueError("reference observation differs from file inventory")
            if ref not in entry["refs"]:
                entry["refs"].append(ref)

        records = inventory.registered.references.records
        by_path = {PureWindowsPath(item.path): item for item in inventory.files}
        registrations = [(row["path"], row["sha256"], ReferenceKind.ARTIFACT, row["id"])
                         for row in records["artifacts"] if row["root"] == "state"]
        registrations.extend((row["manifest_path"], row["manifest_sha256"], ReferenceKind.BACKUP, row["id"])
                             for row in records["backups"])
        for path, digest, kind, identifier in registrations:
            observed = by_path[PureWindowsPath(path)]
            if observed.file.sha256 != digest:
                raise ValueError("registered content changed")
            attach(observed, {"kind": kind.value, "id": identifier})
        backup_ids = [item.manifest.id for item in inventory.backups]
        if len(set(backup_ids)) != len(backup_ids) or set(backup_ids) != {row["id"] for row in records["backups"]}:
            raise ValueError("complete backup observations required")
        for backup in inventory.backups:
            if backup.missing:
                raise ValueError("missing backup is not allowed absence")
            members = [(index, member) for index, member in enumerate((backup.manifest.database, *backup.manifest.files))
                       if member.presence is BackupPresence.PRESENT]
            if len(members) != len(backup.files):
                raise ValueError("backup observations missing")
            for (index, member), observed in zip(members, backup.files):
                expected = PureWindowsPath(backup.observation.path).parent / member.path
                if (PureWindowsPath(observed.path) != expected
                        or (observed.file.sha256, observed.file.size) != (member.sha256, member.size)):
                    raise ValueError("backup member differs")
                attach(observed, {"kind": ReferenceKind.BACKUP_MEMBER.value, "id": backup.manifest.id, "index": index})

        parents = {row["previous_id"] for row in records["repair_observations"] if row["previous_id"] is not None}
        latest = {row["candidate_id"]: row for row in records["repair_observations"] if row["id"] not in parents}
        for candidate in records["repair_candidates"]:
            observation = latest.get(candidate["id"])
            if observation is not None and observation["phase"] == RepairPhase.RETAINED:
                attach(by_path[PureWindowsPath(candidate["path"])],
                       {"kind": ReferenceKind.REPAIR_CANDIDATE.value, "id": candidate["id"]})

        active_ref = {"kind": ReferenceKind.ACTIVE.value, "id": "active.md"}
        if inventory.active is not None:
            attach(inventory.active, active_ref)
        elif (records["active_observations"] or any(
                row["root"] == "state" and PureWindowsPath(row["path"]) == PureWindowsPath("active.md")
                for row in (*records["artifacts"], *records["attempt_files"]))):
            raise ValueError("recorded active file cannot be considered never created")
        result = list(entries.values())
        if inventory.active is None:
            result.append({"refs": [active_ref], "root": "state", "path": "active.md",
                           "presence": HandoffPresence.ABSENT.value, "basis": {"kind": "not_created"}})
        for item in result:
            item["refs"].sort(key=json_object)
        result.sort(key=lambda item: item["path"])
        validate_file_manifest(result)
        return result
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise Problem("invalid_handoff_payload", "인계 파일의 내용/참조와 부재 근거를 확인하지 못했습니다. 누락을 정상으로 처리하지 않습니다.", 3) from error
