"""작업 폴더별 반영과 복원 입력별 분석을 서로 독립적으로 조정한다."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
from pathlib import Path

from . import constants as win32
from .files import (check_file_path, check_handle, close_handle, file_api, file_identity,
                    open_existing, protected_parents)
from ...errors import Problem


def _ownership_api():
    api = file_api()
    api.CreateMutexExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CreateMutexExW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.ReleaseMutex.argtypes = [wintypes.HANDLE]
    api.ReleaseMutex.restype = wintypes.BOOL
    return api


def _mutex_name(api, directory):
    # 실행 소유는 같은 열린 객체를 조정한다. 변경 가능한 생성 시각을 이름에 넣지 않는다.
    return "Global\\OnepLoom.Workspace." + hashlib.sha256(file_identity(api, directory)).hexdigest()


@contextmanager
def _mutex(api, name, busy):
    # 기본 접근권을 유지하고 자식 상속/초기 소유를 요청하지 않는다.
    mutex = api.CreateMutexExW(None, name, 0, win32.SYNCHRONIZE | win32.MUTEX_MODIFY_STATE)
    if not mutex:
        error = ctypes.get_last_error()
        if error == win32.ERROR_ACCESS_DENIED:
            raise Problem("state_owner_access_denied", "실행 소유에 접근하지 못했습니다. 다른 이름이나 권한 변경으로 우회하지 않습니다.", 3)
        if error == win32.ERROR_INVALID_HANDLE:
            raise Problem("state_owner_conflict", "실행 소유 이름에 다른 종류의 객체가 있습니다. 임의로 제거하지 않습니다.", 3)
        raise Problem("state_owner_failed", f"실행 소유를 준비하지 못했습니다. Windows 오류: {error}.")
    try:
        result = api.WaitForSingleObject(mutex, 0)
        if result == win32.WAIT_TIMEOUT:
            raise busy
        if result not in (win32.WAIT_OBJECT_0, win32.WAIT_ABANDONED):
            raise Problem("state_owner_failed", "실행 소유의 획득 여부를 확인하지 못했습니다. 반영하지 않습니다.")
        try:
            yield result == win32.WAIT_ABANDONED
        finally:
            if not api.ReleaseMutex(mutex):
                raise Problem("state_owner_release_failed", "실행 소유의 반환을 확인하지 못했습니다. 실제 작업 상태를 확인해 주세요.")
    finally:
        if not api.CloseHandle(mutex):
            raise Problem("state_owner_close_failed", "실행 소유 핸들을 닫지 못했습니다. 실제 작업 상태를 확인해 주세요.")


def analysis_ownership(source_ref: str):
    """같은 분석 원문에 한해 실행을 직렬화한다. 프로젝트 반영과 다른 범위를 막지 않는다."""
    busy = Problem("analysis_busy", "같은 범위를 분석 중입니다. 실행이 끝난 뒤 같은 범위에서 --review로 확인하세요.", 3)
    return _mutex(_ownership_api(), "Global\\OnepLoom.Analysis." + source_ref, busy)


@contextmanager
def harness_activity(identity, *, updating=False):
    """동시에 열린 대화·훅은 같은 이름의 핸들을 유지한다. 마지막 프로세스 종료 때 사라진다.

    진입과 갱신 사이의 경쟁은 호출자의 directory_ownership으로 막는다. 대화 중 파일과
    작업 폴더 쓰기 잠금을 유지하지 않는다. 직접 실행한 외부 호스트의 종료는 별도로 확인한다.
    """
    api = _ownership_api()
    name = "Global\\OnepLoom.Harness." + hashlib.sha256(identity.encode()).hexdigest()
    ctypes.set_last_error(0)
    marker = api.CreateMutexExW(None, name, 0, win32.SYNCHRONIZE)
    error = ctypes.get_last_error()
    if not marker:
        raise Problem("harness_activity_unknown", "프로젝트 실행 여부를 확인하지 못했습니다. 현재 계정의 접근 권한을 확인하세요.", 3)
    try:
        if updating and error == win32.ERROR_ALREADY_EXISTS:
            raise Problem("harness_in_use", "현재 프로젝트의 대화 또는 훅이 실행 중입니다. 해당 작업을 마친 뒤 다시 갱신하세요.", 3)
        yield
    finally:
        close_handle(api, marker)


@contextmanager
def directory_ownership(path: Path):
    """실제 폴더의 소유를 얻고 이전 소유자의 비정상 종료 관측 여부를 반환한다.

    다른 실행이 사용 중이면 즉시 반환하며 기다리거나 종료하지 않는다. 반환값이
    False여도 미완료 기록이 없다는 뜻은 아니다. 호출자는 잠금 안에서 실행 허용과
    기존 기록을 재대조한다. 파일/DB 생성, 상태 복원이나 사용자 대기는 하지 않는다.
    같은 스레드에서 진입/종료하는 동기 코드용이며 다른 폴더의 외부 WIKI는 보호하지 않는다.
    """
    if not isinstance(path, Path):
        raise Problem("invalid_state_request", "실행 소유에는 확인한 작업 폴더 경로가 필요합니다.", 2)
    check_file_path(path)
    api = _ownership_api()
    with protected_parents(api, path):
        directory = open_existing(api, path, directory=True)
        try:
            check_handle(api, directory, path, directory=True)
            name = _mutex_name(api, directory)
            busy = Problem("state_busy", "같은 작업 폴더에서 다른 반영 작업이 진행 중입니다. 기존 작업의 상태를 확인해 주세요.", 3)
            with _mutex(api, name, busy) as abandoned:
                check_handle(api, directory, path, directory=True)
                yield abandoned
        finally:
            close_handle(api, directory)
