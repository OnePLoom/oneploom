"""새로 만든 전용 환경의 목록을 보존하고, 제거 시 바뀌지 않은 자료만 정리한다."""

from dataclasses import asdict
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
import stat

from ..errors import Problem
from ..platforms.windows.files import (FileObservation, directory_identity, observe_file,
                                       protected_directory, remove_empty_directory, prepared_file_removal)
from ..platforms.windows.metadata import check_data_streams


def environment_inventory(root):
    """설치 직후의 전용 환경을 관측한다. 이후 임의로 추가한 파일을 소유 목록에 합치지 않는다."""
    result = {"directories": {}, "files": {}}

    def visit(path):
        relative = path.relative_to(root).as_posix()
        with protected_directory(path):
            check_data_streams(path)
            result["directories"][relative] = directory_identity(path)
            for child in sorted(path.iterdir()):
                info = child.lstat()
                if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise Problem("unsupported_environment_file", "실행 환경 안의 연결 파일은 정리 대상으로 삼지 않습니다.", 5)
                if stat.S_ISDIR(info.st_mode):
                    visit(child)
                else:
                    check_data_streams(child)
                    result["files"][child.relative_to(root).as_posix()] = asdict(observe_file(child))

    visit(root)
    return result


def _validate_inventory(inventory):
    if not isinstance(inventory, dict) or set(inventory) != {"directories", "files"}:
        raise Problem("invalid_environment_inventory", "환경의 소유 목록을 확인하지 못했습니다. 자료를 보존합니다.", 3)
    for group, entries in inventory.items():
        if not isinstance(entries, dict):
            raise Problem("invalid_environment_inventory", "환경 목록의 형식이 올바르지 않습니다.", 3)
        for name in entries:
            relative = PurePosixPath(name)
            if (not name or relative.is_absolute() or ".." in relative.parts or "\\" in name or ":" in name
                    or (name == "." and group != "directories")):
                raise Problem("invalid_environment_inventory", "환경 밖을 가리키는 정리 목록은 실행하지 않습니다.", 3)
    if "." not in inventory["directories"]:
        raise Problem("invalid_environment_inventory", "환경 루트의 식별 기록이 없습니다.", 3)


def remove_environment(root, inventory):
    """다른 파일/수정/사용 중인 환경은 남긴다. 중단 후에는 원래 목록 중 남은 것만 대조한다."""
    _validate_inventory(inventory)
    try:
        root.lstat()
    except FileNotFoundError:
        return {"removed": True}
    try:
        actual = environment_inventory(root)
        if any(inventory[group].get(name) != value
               for group in actual for name, value in actual[group].items()):
            return {"removed": False, "reason": "environment_changed"}
        # 모두 보호할 수 있을 때만 삭제한다. 하나라도 사용 중이면 아직 아무것도 지우지 않았다.
        with ExitStack() as protection:
            removals = [protection.enter_context(prepared_file_removal(root / name, expected=FileObservation(**value)))
                        for name, value in actual["files"].items()]
            for remove in removals:
                remove()
        for name, identity in sorted(actual["directories"].items(),
                                      key=lambda pair: len(PurePosixPath(pair[0]).parts), reverse=True):
            remove_empty_directory(root / name, expected_identity=identity)
    except (Problem, OSError) as error:
        return {"removed": False, "reason": error.reason if isinstance(error, Problem) else "environment_remove_failed"}
    return {"removed": True}
