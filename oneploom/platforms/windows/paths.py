"""Windows 경로 형식과 로컬 드라이브, 사용자 데이터 위치를 확인한다."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path, PureWindowsPath
import uuid

from ...errors import Problem
from . import constants as win32


def windows_path(value, *, absolute=False, relative=False):
    """모호한 드라이브 상대 경로와 미지원 네트워크/장치 경로를 거부한다."""
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError("비어 있거나 잘못된 경로입니다.")
    path = PureWindowsPath(value)
    if value.startswith(("\\\\", "//")) or "://" in value:
        raise ValueError("네트워크, 장치 경로 또는 URI는 지원하지 않습니다.")
    if bool(path.drive) != bool(path.root):
        raise ValueError("드라이브 상대 경로와 루트 상대 경로는 허용하지 않습니다.")
    if absolute and not path.is_absolute():
        raise ValueError("Windows 절대 경로가 필요합니다.")
    if relative:
        depth = 0
        if path.drive or path.root:
            raise ValueError("기준 폴더 안의 상대 경로가 필요합니다.")
        for part in path.parts:
            depth += -1 if part == ".." else 1
            if depth < 0:
                raise ValueError("기준 폴더를 벗어나는 상대 경로입니다.")
        if depth == 0:
            raise ValueError("기준 폴더 자체를 대상으로 사용할 수 없습니다.")
    for part in path.parts[1:] if path.anchor else path.parts:
        if part in (".", ".."):
            continue
        name = part.split(".", 1)[0].rstrip(" ").upper()
        device = name in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or (
            len(name) == 4 and name[:3] in {"COM", "LPT"} and name[3] in "123456789¹²³"
        )
        if any(c in part for c in '<>:"|?*') or part.endswith((" ", ".")) or device:
            raise ValueError("Windows에서 사용할 수 없거나 모호한 경로입니다.")
    return path


def check_local_path(path):
    """해결된 실제 경로와 드라이브 종류를 확인한다. 네트워크 매핑도 거부한다."""
    windows_path(str(path), absolute=True)
    drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    drive_type.argtypes = [ctypes.c_wchar_p]
    drive_type.restype = ctypes.c_uint
    if drive_type(path.anchor) not in (win32.DRIVE_REMOVABLE, win32.DRIVE_FIXED,
                                      win32.DRIVE_CDROM, win32.DRIVE_RAMDISK):
        raise ValueError("네트워크 또는 종류를 확인할 수 없는 드라이브는 지원하지 않습니다.")


def catalog_path():
    try:
        return local_app_data() / "OnepLoom" / "projects.json"
    except Problem as error:
        if error.reason == "user_data_unavailable":
            raise Problem("invalid_project_catalog", "Windows 사용자 앱 데이터 위치를 조회하지 못했습니다.") from error
        raise


def local_app_data():
    """현재 사용자의 실제 LocalAppData를 조회한다. 폴더와 환경 설정을 만들지 않는다."""
    return _known_folder(win32.FOLDERID_LocalAppData)


def profile_mismatch():
    """상속한 사용자 폴더와 실행 계정의 실제 폴더가 다른지 확인한다."""
    inherited = os.environ.get("USERPROFILE")
    if not inherited:
        return False
    actual = _known_folder(win32.FOLDERID_Profile)
    expected = Path(inherited)
    if actual == expected:
        return False
    try:
        # 드라이브 별칭 등 같은 폴더를 가리키는 다른 표기는 허용한다.
        return not actual.samefile(expected)
    except OSError:
        return True


def user_program_files():
    """아직 없는 사용자 Programs 위치도 생성 없이 조회한다. 실제 접근은 설치 때 확인한다."""
    return _known_folder(win32.FOLDERID_UserProgramFiles, flags=win32.KF_FLAG_DONT_VERIFY)


def _known_folder(identifier, *, flags=0):
    if os.name != "nt":
        raise Problem("unsupported_platform", "현재 제품 구현의 지원 대상은 Windows입니다.", 5)
    folder_id = (ctypes.c_byte * 16).from_buffer_copy(
        uuid.UUID(identifier).bytes_le
    )
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)
    query = shell.SHGetKnownFolderPath
    query.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    query.restype = ctypes.c_long
    free = ole.CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    pointer = ctypes.c_void_p()
    try:
        # KF_FLAG_CREATE는 사용하지 않는다. 없거나 링크인 폴더의 준비는 호출자가 판단한다.
        result = query(ctypes.byref(folder_id), flags, None, ctypes.byref(pointer))
        if result < 0 or not pointer.value:
            raise Problem("user_data_unavailable", "Windows 사용자 앱 데이터 위치를 조회하지 못했습니다.")
        return Path(ctypes.wstring_at(pointer.value))
    finally:
        if pointer.value:
            free(pointer)
