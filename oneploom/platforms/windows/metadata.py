"""내부 상태 인계가 본문만 복사하며 특수 자료를 조용히 버리지 않도록 확인한다."""

import ctypes
from ctypes import wintypes
from pathlib import Path
import stat

from ...errors import Problem
from . import constants as win32
from .files import (FileInformation, check_file_path, check_handle, close_handle,
                    file_api, open_existing, protected_parents)
from .security import security_api


class FindStreamData(ctypes.Structure):
    """SDK WIN32_FIND_STREAM_DATA. 이름 길이는 Windows 표준 구조를 따른다."""

    _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * win32.MAX_STREAM_NAME)]


class Acl(ctypes.Structure):
    _fields_ = [("revision", wintypes.BYTE), ("reserved", wintypes.BYTE),
                ("size", wintypes.WORD), ("ace_count", wintypes.WORD), ("reserved2", wintypes.WORD)]


def check_data_streams(path, *, api=None):
    """기본 본문 외 데이터를 생략해 복사하거나 삭제하지 않도록 검사한다."""
    api = api or file_api()
    api.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(FindStreamData), wintypes.DWORD]
    api.FindFirstStreamW.restype = wintypes.HANDLE
    api.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.POINTER(FindStreamData)]
    api.FindNextStreamW.restype = wintypes.BOOL
    api.FindClose.argtypes = [wintypes.HANDLE]
    api.FindClose.restype = wintypes.BOOL
    data = FindStreamData()
    handle = api.FindFirstStreamW(str(path), win32.FindStreamInfoStandard, ctypes.byref(data), 0)
    if handle == win32.INVALID_HANDLE_VALUE:
        if ctypes.get_last_error() == win32.ERROR_HANDLE_EOF:
            return  # 일반 폴더는 기본 데이터 스트림이 없다.
        raise Problem("state_metadata_unavailable", "인계 자료의 추가 데이터 여부를 확인하지 못했습니다. 자료를 보존합니다.", 3)
    try:
        while True:
            if data.name != "::$DATA":
                raise Problem("unsupported_state_metadata", "추가 데이터 스트림이 있는 내부 자료는 본문만 인계하지 않습니다.", 5)
            if not api.FindNextStreamW(handle, ctypes.byref(data)):
                if ctypes.get_last_error() != win32.ERROR_HANDLE_EOF:
                    raise Problem("state_metadata_unavailable", "인계 자료의 스트림 목록을 끝까지 확인하지 못했습니다.", 3)
                break
    finally:
        if not api.FindClose(handle):
            raise Problem("state_metadata_unavailable", "추가 데이터 조회 핸들을 반환하지 못했습니다.", 3)


def _check_access_conditions(api, kernel, handle):
    descriptor, sacl = ctypes.c_void_p(), ctypes.c_void_p()
    fields = (win32.LABEL_SECURITY_INFORMATION | win32.ATTRIBUTE_SECURITY_INFORMATION
              | win32.SCOPE_SECURITY_INFORMATION)
    error = api.GetSecurityInfo(handle, win32.SE_FILE_OBJECT, fields, None, None, None,
                                ctypes.byref(sacl), ctypes.byref(descriptor))
    if error != win32.ERROR_SUCCESS:
        raise Problem("state_metadata_unavailable", "내부 자료의 무결성/접근 조건을 확인하지 못했습니다. 특권을 추가하지 않습니다.", 3)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        if sacl.value and ctypes.cast(sacl, ctypes.POINTER(Acl)).contents.ace_count:
            raise Problem("unsupported_state_metadata", "별도 무결성 또는 조직 접근 조건이 있는 내부 자료는 자동 인계하지 않습니다.", 5)
    finally:
        if descriptor.value and kernel.LocalFree(descriptor):
            raise Problem("state_metadata_unavailable", "보안 조회 메모리를 반환하지 못했습니다.", 3)


def check_transfer_metadata(path: Path, *, directory=False):
    """일반 내부 파일/폴더만 허용한다. 사용자 파일의 보안 보존을 대체하지 않는다.

    원본 감사 규칙은 A안에 따라 복제하지 않는다. 암호화/압축/희소 등 별도 저장
    속성, 이름 있는 스트림과 명시적 무결성/조직 접근 조건은 생략하지 않고 거부한다.
    호출자는 실제 위치/목록을 고정하고 복사 전후와 활성화 전에 다시 확인해야 한다.
    """
    check_file_path(path)
    kernel, security = file_api(), security_api()
    with protected_parents(kernel, path):
        handle = open_existing(kernel, path, directory=directory, read_security=True,
                               share=win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE)
        try:
            check_handle(kernel, handle, path, directory=directory)
            info = FileInformation()
            if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise Problem("state_metadata_unavailable", "인계 자료의 저장 속성을 조회하지 못했습니다.", 3)
            ordinary = (stat.FILE_ATTRIBUTE_NORMAL | stat.FILE_ATTRIBUTE_DIRECTORY
                        | stat.FILE_ATTRIBUTE_ARCHIVE | stat.FILE_ATTRIBUTE_NOT_CONTENT_INDEXED)
            if info.attributes & ~ordinary:
                raise Problem("unsupported_state_metadata", "별도 저장 속성이 있는 내부 자료는 자동 인계하지 않습니다. 원본을 보존합니다.", 5)
            _check_access_conditions(security, kernel, handle)
            check_data_streams(path, api=kernel)
            check_handle(kernel, handle, path, directory=directory)
        finally:
            close_handle(kernel, handle)
