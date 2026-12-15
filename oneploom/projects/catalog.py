"""현재 사용자의 프로젝트 루트 목록. 선택 결과나 프로젝트 설정은 저장하지 않는다."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from typing import NamedTuple

from ..errors import Problem
from ..platforms.windows.files import protected_directory, protected_file
from ..platforms.windows.metadata import check_transfer_metadata
from ..platforms.windows.ownership import directory_ownership
from ..platforms.windows.paths import windows_path
from ..platforms.windows.security import file_access
from .config import parse_json


class _Snapshot(NamedTuple):
    device: int
    inode: int
    body: bytes
    access: str | None


def _snapshot(path, *, writing=False):
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        with (protected_file(path, read_shared=True) if os.name == "nt" else path.open("rb")) as stream:
            info = os.fstat(stream.fileno())
            return _Snapshot(info.st_dev, info.st_ino, stream.read(), file_access(stream) if writing else None)
    except (Problem, OSError) as error:
        raise Problem("invalid_project_catalog", "프로젝트 목록을 읽을 수 없습니다. 파일 종류와 접근 권한, 사용 중인 창을 확인해 주세요.") from error


def _entries(snapshot):
    if snapshot is None:
        return []
    try:
        values = parse_json(snapshot.body.decode("utf-8"))
        if not isinstance(values, list):
            raise ValueError
        seen = set()
        for value in values:
            path = windows_path(value, absolute=True)
            if ".." in path.parts or not path.name or path.as_posix() in seen:
                raise ValueError
            seen.add(path.as_posix())
            value.encode("utf-8")
        return values
    except (ValueError, RecursionError) as error:
        raise Problem("invalid_project_catalog", "목록 형식을 확인해 주세요. projects.json에는 중복 없는 절대 경로를 UTF-8 JSON 배열로 저장합니다. 원본을 보존했습니다.") from error


def read_catalog(path):
    """목록 조회만으로 각 프로젝트에 접근하거나 목록을 만들지 않는다."""
    return _entries(_snapshot(path))


def _find(entries, target, *, remove):
    """사라진 경로는 저장 표기로만, 존재하는 별칭은 실제 작업 사본으로 비교한다."""
    exact = next((i for i, value in enumerate(entries) if Path(value).as_posix() == target.as_posix()), None)
    try:
        requested = target.stat()
    except FileNotFoundError:
        if remove:
            return exact
        raise Problem("project_mismatch", "확인한 프로젝트가 사라졌습니다. 작업 사본의 현재 경로를 확인해 주세요.", 3)
    if exact is not None:
        return exact
    for index, saved in enumerate(entries):
        try:
            existing = Path(saved).stat()
        except FileNotFoundError:
            continue
        if os.path.samestat(requested, existing):
            return index
    return None


def _save(path, before, entries):
    if before is not None:
        check_transfer_metadata(path)
    body = (json.dumps(entries, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix="projects-", suffix=".tmp", delete=False)
    candidate = Path(stream.name)
    identity = None
    try:
        with stream:
            identity = os.fstat(stream.fileno())
            access = file_access(stream)
            if before is not None and before.access != access:
                raise Problem("project_catalog_write_failed", "새 파일의 접근 권한이 기존 목록과 달라 저장하지 않았습니다. 목록의 소유자와 권한을 확인해 주세요.")
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        expected = _Snapshot(identity.st_dev, identity.st_ino, body, access)
        if _snapshot(candidate, writing=True) != expected:
            raise Problem("project_catalog_write_failed", "새 목록을 확인하지 못해 기존 목록을 유지했습니다.")
        if _snapshot(path, writing=True) != before:
            raise Problem("project_catalog_write_failed", "저장 중 기존 목록이 바뀌어 덮어쓰지 않았습니다. projects list로 확인해 주세요.")
        if before is None:
            os.rename(candidate, path)  # Windows에서 새로 생긴 파일을 덮어쓰지 않는다.
        else:
            os.replace(candidate, path)
    finally:
        try:
            if identity is not None and os.path.samestat(identity, candidate.lstat()):
                candidate.unlink()
        except FileNotFoundError:
            pass
    if _snapshot(path, writing=True) != expected:
        raise Problem("project_catalog_write_failed", "교체 후 목록을 확인하지 못했습니다. projects list로 반영 결과를 확인해 주세요.")


def update(path, root, *, remove=False):
    """프로젝트 확인을 마친 뒤 호출한다. 잠금 안에서 최신 목록에 요청 하나만 합친다."""
    with _edit(path, create=not remove) as entries:
        index = _find(entries, root, remove=remove)
        if remove:
            if index is None:
                return False
            entries.pop(index)
        elif index is not None:
            return False
        else:
            entries.append(root.as_posix())
        return True


def move(path, previous, root):
    """종전 등록이 남아 있을 때만 이전한다. 옛 경로가 다시 쓰이면 그 항목도 남긴다."""
    with _edit(path, create=False) as entries:
        index = next((i for i, item in enumerate(entries) if Path(item).as_posix() == previous.as_posix()), None)
        if index is None:
            return
        try:
            previous.lstat()
        except FileNotFoundError:
            entries.pop(index)
        if _find(entries, root, remove=False) is None:
            entries.insert(index, root.as_posix())


@contextmanager
def _edit(path, *, create):
    try:
        if not create:
            try:
                path.parent.lstat()
            except FileNotFoundError:
                yield []
                return
        with protected_directory(path.parent, create=create), directory_ownership(path.parent):
            before = _snapshot(path, writing=True)
            entries = _entries(before)
            original = entries.copy()
            yield entries
            if entries != original:
                _save(path, before, entries)
    except Problem as error:
        if error.reason == "state_busy":
            raise Problem("project_catalog_busy", "다른 창에서 목록을 변경 중입니다. 완료 후 같은 명령을 다시 실행해 주세요.") from error
        if error.reason in ("invalid_project_catalog", "project_catalog_write_failed", "project_mismatch"):
            raise
        raise Problem("project_catalog_write_failed", "목록 변경을 확인하지 못했습니다. 파일 속성과 권한, projects list 결과를 확인해 주세요.") from error
    except OSError as error:
        raise Problem("project_catalog_write_failed", "목록 변경을 확인하지 못했습니다. 경로와 권한, 저장 공간을 확인하고 projects list로 결과를 확인해 주세요.") from error
