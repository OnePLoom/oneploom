"""인계 파일의 내용, 등록 참조와 허용된 부재를 같은 고정 목록에 연결한다."""

from pathlib import PureWindowsPath

from ..errors import Problem
from ..plans.validation import json_object
from .handoff_format import HandoffPresence, ReferenceKind, relative_file, validate_file_manifest
from .handoff import HandoffFileObservation
from .inventory import HandoffInventory
from .manifest import BackupPresence
from .repair_records import RepairPhase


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
                "presence": HandoffPresence.PRESENT.value,
                "basis": {"kind": "observed", "identity": observed.file.identity, "file_id": observed.file.file_id},
                "sha256": observed.file.sha256, "size": observed.file.size}

        def attach(observed, ref):
            entry = entries.get(observed.file.identity)
            if (entry is None or observed.root_identity != root
                    or entry["basis"]["file_id"] != observed.file.file_id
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
