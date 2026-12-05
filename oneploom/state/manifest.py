"""백업 목록의 파일 참조 계약. 실제 존재/내용과 복원 가능성은 별도로 확인한다."""

from dataclasses import dataclass
from enum import StrEnum, unique
import json
from pathlib import PureWindowsPath
import re

from ..errors import Problem
from ..plans.validation import is_identifier
from ..platforms.windows.paths import windows_path


@unique
class BackupPresence(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"


@unique
class BackupRoot(StrEnum):
    STATE = "state"
    CODE = "code"
    WIKI = "wiki"


@dataclass(frozen=True)
class BackupMember:
    """백업 내부의 사본 또는 명시된 부재. original은 현재 접근할 경로가 아니다."""

    role: str
    root: BackupRoot
    original_path: str
    artifact_id: str | None
    presence: BackupPresence
    path: str | None
    sha256: str | None
    size: int | None
    reason: str | None


@dataclass(frozen=True)
class BackupManifest:
    """등록 원문과 해석한 파일 참조. 원문은 변경하지 않고 UTF-8 그대로 보존한다."""

    body: bytes
    id: str
    attempt_id: str
    database: BackupMember
    files: tuple[BackupMember, ...]


def _object(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise ValueError("목록 객체의 필드가 다릅니다.")
    return value


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("중복된 목록 키입니다.")
        value[key] = item
    return value


def _invalid_constant(value):
    raise ValueError("JSON에서 허용하지 않는 수입니다.")


def _relative_file(value) -> PureWindowsPath:
    path = windows_path(value, relative=True)
    value.encode("utf-8")
    if any(part in ("", ".", "..") for part in value.replace("\\", "/").split("/")):
        raise ValueError("축약하지 않은 상대 파일 경로가 필요합니다.")
    return path


def _file_content(value):
    _relative_file(value["path"])
    if (type(value["size"]) is not int or value["size"] < 0
            or not isinstance(value["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is None):
        raise ValueError("파일 크기 또는 SHA-256 형식이 다릅니다.")


def parse_backup_manifest(body: bytes) -> BackupManifest:
    """목록의 UTF-8 JSON과 원문/사본 참조를 검사한다. I/O나 DB 변경은 하지 않는다.

    source/scope/excluded/unresolved는 보존하는 근거 객체이며 현재 복원 의존이나
    완전성을 승인하지 않는다. 그 의미 판정은 백업/복원 계획의 소비자가 맡는다.
    """
    try:
        if not isinstance(body, bytes):
            raise ValueError("바이트 원문이 필요합니다.")
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        _object(value, ("id", "attempt_id", "created_at", "source", "scope", "database",
                        "files", "excluded", "unresolved"))
        if not all(is_identifier(value[key]) for key in ("id", "attempt_id", "created_at")):
            raise ValueError("목록 식별자와 생성 시각이 필요합니다.")
        # 해석하지 않은 근거도 JSON 문자열의 잘못된 Unicode를 숨기지 않는다.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        for key in ("source", "scope"):
            if not isinstance(value[key], dict) or not value[key]:
                raise ValueError("원본과 범위의 근거 객체가 필요합니다.")
        for key in ("excluded", "unresolved"):
            if not isinstance(value[key], list) or any(not isinstance(item, dict) or not item for item in value[key]):
                raise ValueError("범위 설명은 명시된 객체 목록이어야 합니다.")
        database = _object(value["database"], ("path", "sha256", "size"))
        _file_content(database)
        database = BackupMember("database", BackupRoot.STATE, "state.db", None,
                                BackupPresence.PRESENT, database["path"], database["sha256"], database["size"], None)
        if not isinstance(value["files"], list):
            raise ValueError("파일 목록이 필요합니다.")
        members = []
        for item in value["files"]:
            _object(item, ("role", "root", "original_path", "presence"),
                    ("artifact_id", "path", "sha256", "size", "reason"))
            if not is_identifier(item["role"]) or ("artifact_id" in item and not is_identifier(item["artifact_id"])):
                raise ValueError("파일 역할과 자료 식별자를 확인해야 합니다.")
            root, presence = BackupRoot(item["root"]), BackupPresence(item["presence"])
            _relative_file(item["original_path"])
            if presence is BackupPresence.PRESENT:
                if not {"path", "sha256", "size"} <= item.keys() or "reason" in item:
                    raise ValueError("존재하는 사본의 내용 기준이 필요합니다.")
                _file_content(item)
            elif item.keys() & {"path", "sha256", "size"} or not is_identifier(item.get("reason")):
                raise ValueError("부재에는 이유만 남기고 사본 위치/해시를 만들지 않습니다.")
            members.append(BackupMember(item["role"], root, item["original_path"], item.get("artifact_id"),
                                        presence, item.get("path"), item.get("sha256"), item.get("size"), item.get("reason")))
        # 반복 참조는 보존하되 같은 사본 경로에 상충된 내용을 지정하지 않는다.
        contents = {}
        for member in (database, *members):
            if member.presence is BackupPresence.PRESENT:
                key = _relative_file(member.path).parts
                expected = (member.sha256, member.size)
                if key in contents and contents[key] != expected:
                    raise ValueError("같은 사본 경로의 내용 기준이 다릅니다.")
                contents[key] = expected
        return BackupManifest(body, value["id"], value["attempt_id"], database, tuple(members))
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
        raise Problem("invalid_backup_manifest", "백업 목록의 형식과 파일 참조를 확인해 주세요. 원문을 보존하고 인계를 중단합니다.", 3) from error
