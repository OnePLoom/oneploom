"""등록 목록에서만 정리 대상을 만들고 미리 본 파일과 폴더를 다시 대조한다."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import (FileObservation, directory_identity, observe_file, prepared_file_removal,
                                      protected_directory, remove_empty_directory, verified_file)
from ..platforms.windows.metadata import check_data_streams
from ..platforms.windows.paths import windows_path
from . import archive, restore


def changed():
    return Problem("cleanup_changed", "정리할 자료나 남는 복원본이 달라졌습니다. 변경된 파일을 보존했습니다. "
                   "oneploom backup list에서 상태를 확인한 뒤 정리 범위를 다시 확인하세요.", 3)


@dataclass(frozen=True)
class Inventory:
    files: dict[str, FileObservation]
    directories: dict[str, str]

    @property
    def size(self):
        return sum(value.size for value in self.files.values())


def _parents(names):
    parents = set()
    for name in names:
        path = windows_path(name, relative=True)
        if (not path.parts or path.as_posix() != name or ".." in path.parts
                or (name not in ("state.db", "manifest.json") and path.parts[0] != "files")):
            raise changed()
        parents.update(parent.as_posix() for parent in path.parents)
    return sorted(parents, key=lambda name: (len(Path(name).parts), name))


def _directory(path):
    identity = directory_identity(path)
    check_data_streams(path)
    return identity


def inspect(state, registration, db_id, project_id):
    """별도 위치에서 실제로 복원된 목록과 같은 사본인지 확인한다."""
    request, digest = registration
    manifest, _ = restore.verify(state, registration, db_id, project_id)
    folder = state / "backups" / request.id
    with archive.open_archive(folder, request):
        files = {"manifest.json": observe_file(folder / "manifest.json")}
        if files["manifest.json"].sha256 != digest:
            raise changed()
        for item in (manifest.database, *manifest.files):
            if item.path is None:
                continue
            observed = observe_file(folder / item.path)
            if (observed.sha256, observed.size) != (item.sha256, item.size):
                raise changed()
            files[item.path] = observed
        for name in files:
            check_data_streams(folder / name)
        directories = {name: _directory(folder / name) for name in _parents(files)}
        return Inventory(files, directories)


def check_tree(folder, inventory, completed, *, resuming):
    """알려진 부모만 연다. 중단 후 실제로 없는 항목과 같은 자리에 생긴 새 파일을 구별한다."""
    parents = _parents(inventory.files)
    if set(parents) != inventory.directories.keys():
        raise changed()
    found = set()
    missing = set()
    expected = set(inventory.files) | set(parents)
    for name in parents:
        path = folder / name
        if name != "." and name not in found:
            missing.add(name)
            continue
        with protected_directory(path):
            if _directory(path) != inventory.directories[name]:
                raise changed()
            children = {entry.relative_to(folder).as_posix() for entry in path.iterdir()}
        if not children <= expected or children & completed:
            raise changed()
        found.update(children)
    # 하위 폴더는 모든 파일 처리가 끝난 뒤에만 제거한다.
    absent = set(inventory.files) - found
    if (missing and completed != inventory.files.keys()) or (not resuming and absent):
        raise changed()
    return absent


@contextmanager
def retained(folder, request, inventory):
    """정리 중 남길 사본의 교체와 쓰기를 막는다."""
    with archive.open_archive(folder, request), ExitStack() as stack:
        for name, expected in inventory.directories.items():
            stack.enter_context(protected_directory(folder / name))
            if _directory(folder / name) != expected:
                raise changed()
        for name, expected in inventory.files.items():
            stack.enter_context(verified_file(folder / name, expected=expected))
            check_data_streams(folder / name)
        yield


@contextmanager
def removals(folder, request, inventory, completed, *, resuming):
    """등록된 전체 묶음을 먼저 열어 본 뒤 각 항목을 같은 핸들로 제거한다."""
    with archive.open_archive(folder, request), ExitStack() as stack:
        absent = check_tree(folder, inventory, completed, resuming=resuming)
        handles = {}
        for name, expected in inventory.files.items():
            if name in absent:
                continue
            handle = stack.enter_context(ExitStack())
            remove = handle.enter_context(prepared_file_removal(folder / name, expected=expected))
            handles[name] = (remove, handle)
        yield handles


def remove_directories(folder, inventory):
    for name in reversed(_parents(inventory.files)):
        try:
            remove_empty_directory(folder / name, expected_identity=inventory.directories[name])
        except Problem as error:
            if error.reason != "file_not_found":
                raise
