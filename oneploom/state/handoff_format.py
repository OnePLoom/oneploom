"""인계 목록과 수신/확인의 직렬화 형식. DB나 작업 실행을 불러오지 않는다."""

from enum import StrEnum, unique
import hashlib
import json
import re

from ..platforms.windows.paths import windows_path


def _identifier(value):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        return False
    value.encode("utf-8")
    return True


def _json(value):
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    text.encode("utf-8")
    return text


@unique
class HandoffPresence(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"


@unique
class HandoffCleanupState(StrEnum):
    REMOVED = "removed"
    RETAINED = "retained"


@unique
class ReferenceKind(StrEnum):
    ARTIFACT = "artifact"
    BACKUP = "backup"
    BACKUP_MEMBER = "backup_member"
    REPAIR_CANDIDATE = "repair_candidate"
    ACTIVE = "active"


@unique
class CopyPhase(StrEnum):
    CREATED = "created"
    VERIFIED = "verified"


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
        if not isinstance(refs, list) or not refs or refs != sorted(refs, key=_json):
            raise ValueError("sorted references required")
        for ref in refs:
            if not isinstance(ref, dict):
                raise ValueError("reference object required")
            kind = ReferenceKind(ref["kind"])
            fields = {"kind", "id"} | ({"index"} if kind is ReferenceKind.BACKUP_MEMBER else set())
            if ref.keys() != fields or not _identifier(ref["id"]):
                raise ValueError("invalid reference")
            if kind is ReferenceKind.BACKUP_MEMBER and (type(ref["index"]) is not int or ref["index"] < 0):
                raise ValueError("invalid backup member")
            if kind is ReferenceKind.ACTIVE and (ref["id"] != "active.md" or key != ("active.md",)):
                raise ValueError("active reference changed")
            reference = _json(ref)
            if reference in references:
                raise ValueError("reference assigned more than once")
            references.add(reference)
        basis = item["basis"]
        if presence is HandoffPresence.PRESENT:
            if (not isinstance(basis, dict) or basis.keys() != {"kind", "identity", "file_id"}
                    or basis["kind"] != "observed" or not _identifier(basis["identity"])
                    or not _identifier(basis["file_id"])
                    or not isinstance(item["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is None
                    or type(item["size"]) is not int or item["size"] < 0):
                raise ValueError("invalid file observation")
        elif (basis != {"kind": "not_created"}
              or refs != [{"kind": ReferenceKind.ACTIVE.value, "id": "active.md"}]):
            # 정리 이력만 보고 유실된 등록 자료를 부재로 승격하지 않는다.
            raise ValueError("absence is not verified")
    if value != sorted(value, key=lambda item: item["path"]):
        raise ValueError("sorted files required")
    if _json({"kind": ReferenceKind.ACTIVE.value, "id": "active.md"}) not in references:
        raise ValueError("active presence is not recorded")


def validate_receipt(manifest, text):
    """수신 당시 대상 파일을 고정 목록에 대응시킨다. 파일을 실제로 읽었다는 증명은 별도다."""
    validate_file_manifest(manifest)
    receipt = json.loads(text)
    if (not isinstance(receipt, dict) or receipt.keys() != {"files"}
            or not isinstance(receipt["files"], list) or len(receipt["files"]) != len(manifest)
            or _json(receipt) != text):
        raise ValueError("canonical complete receipt required")
    identities, file_ids = set(), set()
    for entry, received in zip(manifest, receipt["files"]):
        if (not isinstance(received, dict) or received.keys() != {"path", "file"}
                or received["path"] != entry["path"]):
            raise ValueError("receipt path mismatch")
        observed = received["file"]
        if entry["presence"] == HandoffPresence.ABSENT:
            if observed is not None:
                raise ValueError("absent file unexpectedly received")
        elif (not isinstance(observed, dict) or observed.keys() != {"identity", "sha256", "size", "file_id"}
              or not _identifier(observed["identity"]) or observed["identity"] in identities
              or not _identifier(observed["file_id"]) or observed["file_id"] in file_ids
              or observed["sha256"] != entry["sha256"] or type(observed["size"]) is not int
              or observed["size"] != entry["size"]):
            raise ValueError("receipt observation mismatch")
        else:
            identities.add(observed["identity"])
            file_ids.add(observed["file_id"])
    return receipt


def validate_copy_progress(payload, text, *, receipt_json=None):
    """복사 중인 대상의 소유 근거. 완료 수신이나 파일시스템 관측을 대신하지 않는다."""
    progress = json.loads(text)
    if (not isinstance(progress, dict) or progress.keys() != {"directories", "files"}
            or _json(progress) != text):
        raise ValueError("canonical copy progress required")
    known_files = {item["path"] for item in payload["files"] if item["presence"] == HandoffPresence.PRESENT}
    known_directories = set(payload["directories"])
    identities, recorded = set(), {}
    for kind, known in (("directories", known_directories), ("files", known_files)):
        entries = progress[kind]
        if not isinstance(entries, list):
            raise ValueError("copy entries required")
        paths = set()
        for entry in entries:
            keys = {"path", "identity"} | ({"phase"} if kind == "files" else set())
            if (not isinstance(entry, dict) or entry.keys() != keys or entry["path"] not in known
                    or entry["path"] in paths or not _identifier(entry["identity"])
                    or entry["identity"] in identities):
                raise ValueError("copy entry conflicts with fixed inventory")
            if kind == "files":
                CopyPhase(entry["phase"])
            paths.add(entry["path"])
            identities.add(entry["identity"])
        if entries != sorted(entries, key=lambda entry: entry["path"]):
            raise ValueError("sorted copy progress required")
        recorded[kind] = paths
    for path in recorded["files"] | recorded["directories"]:
        parts = relative_file(path).parts
        if any("/".join(parts[:length]) not in recorded["directories"] for length in range(1, len(parts))):
            raise ValueError("created parent is not recorded")
    if receipt_json is not None:
        receipt = validate_receipt(payload["files"], receipt_json)
        received = {item["path"]: item["file"] for item in receipt["files"] if item["file"] is not None}
        if recorded["files"] != known_files or recorded["directories"] != known_directories:
            raise ValueError("copy progress is incomplete")
        if any(entry["phase"] != CopyPhase.VERIFIED or entry["identity"] != received[entry["path"]]["identity"]
               for entry in progress["files"]):
            raise ValueError("receipt differs from verified copy")
    return progress


def confirmation_json(*, payload_json, payload_sha256, receipt_id, receipt_json, target):
    """원래 파일과 받은 파일의 대응을 같은 형식으로 만든다. 실제 재대조 뒤에만 저장한다."""
    if (not _identifier(receipt_id)
            or hashlib.sha256(payload_json.encode("utf-8")).hexdigest() != payload_sha256):
        raise ValueError("receipt or payload mismatch")
    payload = json.loads(payload_json)
    if _json(payload) != payload_json:
        raise ValueError("canonical payload required")
    receipt = validate_receipt(payload["files"], receipt_json)
    comparisons = []
    for entry, received in zip(payload["files"], receipt["files"]):
        source = ({"identity": entry["basis"]["identity"], "file_id": entry["basis"]["file_id"],
                   "sha256": entry["sha256"], "size": entry["size"]}
                  if entry["presence"] == HandoffPresence.PRESENT else None)
        comparisons.append({"path": entry["path"], "source": source, "target": received["file"]})
    return _json({"receipt_id": receipt_id, "payload_sha256": payload_sha256,
                  "target": target, "files": comparisons})
