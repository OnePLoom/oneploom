"""복원 검사 중 종료되어도 직접 만든 동일한 검사 사본만 회수한다."""

from contextlib import contextmanager
import json
import os
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import (FileObservation, candidate_file, copy_verified_file,
                                      directory_identity, prepared_file_removal, protected_directory,
                                      read_observed_file, remove_empty_directory)
from ..platforms.windows.security import check_private_child, private_directory


def _record(stream, *row):
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    if stream.write(line) != len(line):
        raise OSError("incomplete ownership record")
    stream.flush()
    os.fsync(stream.fileno())


def _cleanup(work, manifest, digest):
    """경로와 내용은 등록 목록에서, 실제 생성한 객체의 식별만 중단 기록에서 받는다."""
    allowed = {Path("state/state.db"): manifest.database}
    for item in manifest.files:
        if item.path and item.path.startswith("files/"):
            allowed[Path(item.path.removeprefix("files/"))] = item
    parents = {parent for path in allowed for parent in path.parents[:-1]}
    log = work / "created.jsonl"
    with private_directory(work, create=False):
        observed, body = read_observed_file(log)
        first, *entries = [json.loads(line) for line in body.splitlines()]
        identity = directory_identity(work)
        if first != [identity, digest]:
            raise ValueError("workspace")
        for name, *values in reversed(entries):
            relative = Path(name)
            try:
                if relative in parents and len(values) == 1:
                    remove_empty_directory(work / relative, expected_identity=values[0])
                else:
                    item = allowed[relative]
                    created, file_id = values
                    expected = FileObservation(created, item.sha256, item.size, file_id)
                    with prepared_file_removal(work / relative, expected=expected) as remove:
                        remove()
            except Problem as error:
                if error.reason != "file_not_found":
                    raise
        if set(work.iterdir()) != {log}:
            raise ValueError("unowned files")
        with prepared_file_removal(log, expected=observed) as remove:
            remove()
    remove_empty_directory(work, expected_identity=identity)


def _finish(work, manifest, digest):
    try:
        _cleanup(work, manifest, digest)
    except (ValueError, KeyError, OSError, TypeError, RecursionError, Problem) as error:
        raise Problem("backup_cleanup_pending", "검사용 사본이 사용 중이거나 생성 기록과 다릅니다. "
                      f".oneploom/state/{work.name} 안의 변경을 확인한 뒤 같은 백업을 다시 검사하세요.", 3) from error


@contextmanager
def workspace(state, manifest, digest):
    work = state / f"verify-{manifest.id}"
    try:
        work.lstat()
    except FileNotFoundError:
        pass
    else:
        _finish(work, manifest, digest)

    with private_directory(work):
        identity = directory_identity(work)
    try:
        with private_directory(work, create=False), candidate_file(work / "created.jsonl") as log:
            _record(log, identity, digest)
            directories = set()

            def restore(source, relative, expected):
                target = work / relative
                for parent in reversed(target.relative_to(work).parents[:-1]):
                    if parent in directories:
                        continue
                    with protected_directory(work / parent, create=True, exclusive=True):
                        _record(log, parent.as_posix(), directory_identity(work / parent))
                        check_private_child(work / parent, directory=True)
                        directories.add(parent)

                def remember(value):
                    _record(log, relative, value.identity, value.file_id)

                copied = copy_verified_file(source, target, expected=expected, on_created=remember)
                check_private_child(target)
                return copied

            yield work, restore
    finally:
        _finish(work, manifest, digest)
