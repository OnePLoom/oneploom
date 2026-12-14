"""새 내부 폴더의 접근 경계를 생성 시 적용한다. 기존 권한 변경이나 복구는 하지 않는다."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path

from ...errors import Problem
from . import constants as win32
from .files import (check_file_path, check_handle, close_handle, create_handle,
                    file_api, file_identity, open_existing, protected_parents)


class SidAndAttributes(ctypes.Structure):
    """TOKEN_USER가 담는 SDK SID_AND_ATTRIBUTES 배치."""

    _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]


def security_api():
    """Windows 보안 조회에서 공유하는 DLL 형식. 호출 자체로 권한을 바꾸지 않는다."""
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.POINTER(ctypes.c_void_p)
    api.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    api.OpenProcessToken.restype = wintypes.BOOL
    api.OpenThreadToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
                                    ctypes.POINTER(wintypes.HANDLE)]
    api.OpenThreadToken.restype = wintypes.BOOL
    api.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    api.GetTokenInformation.restype = wintypes.BOOL
    api.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, pointer]
    api.ConvertSidToStringSidW.restype = wintypes.BOOL
    api.IsWellKnownSid.argtypes = [ctypes.c_void_p, ctypes.c_int]
    api.IsWellKnownSid.restype = wintypes.BOOL
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, pointer, ctypes.POINTER(wintypes.DWORD)]
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, pointer, ctypes.POINTER(wintypes.DWORD)]
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    api.GetSecurityInfo.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                    pointer, pointer, pointer, pointer, pointer]
    api.GetSecurityInfo.restype = wintypes.DWORD
    return api


def _require(success):
    if not success:
        raise Problem("state_protection_failed",
                      f"내부 상태의 접근 권한을 확인하지 못했습니다. Windows 오류: {ctypes.get_last_error()}.", 3)


def _free(kernel, pointer):
    if pointer.value and kernel.LocalFree(pointer):
        raise Problem("state_protection_failed", "보안 조회의 임시 메모리를 반환하지 못했습니다.", 3)


def _process_user(api, kernel):
    """실행 계정과 새 객체의 기본 소유자가 내부 상태의 허용 범위인지 확인한다."""
    token = wintypes.HANDLE()
    # 대리 실행 중에는 로그인 사용자와 다른 소유자를 추정해 새 상태를 만들지 않는다.
    if api.OpenThreadToken(kernel.GetCurrentThread(), win32.TOKEN_QUERY, True, ctypes.byref(token)):
        close_handle(kernel, token)
        raise Problem("unsupported_state_identity", "대리 실행 중에는 새 개인 상태를 준비하지 않습니다.", 5)
    if ctypes.get_last_error() != win32.ERROR_NO_TOKEN:
        _require(False)
    _require(api.OpenProcessToken(kernel.GetCurrentProcess(), win32.TOKEN_QUERY, ctypes.byref(token)))
    try:
        user = None
        for kind in (win32.TokenUser, win32.TokenOwner):
            size = wintypes.DWORD()
            success = api.GetTokenInformation(token, kind, None, 0, ctypes.byref(size))
            if success or ctypes.get_last_error() != win32.ERROR_INSUFFICIENT_BUFFER or not size.value:
                raise Problem("state_protection_failed", "현재 실행 계정의 식별 정보 크기를 확인하지 못했습니다.", 3)
            buffer = ctypes.create_string_buffer(size.value)
            _require(api.GetTokenInformation(token, kind, buffer, len(buffer), ctypes.byref(size)))
            # TOKEN_USER는 SID_AND_ATTRIBUTES, TOKEN_OWNER는 PSID 하나를 담는다.
            sid = (SidAndAttributes.from_buffer(buffer).sid if kind == win32.TokenUser
                   else ctypes.c_void_p.from_buffer(buffer).value)
            text = ctypes.c_void_p()
            _require(api.ConvertSidToStringSidW(sid, ctypes.byref(text)))
            try:
                value = ctypes.wstring_at(text)
            finally:
                _free(kernel, text)
            if kind == win32.TokenUser:
                user = value
            elif (value != user and not api.IsWellKnownSid(sid, win32.WinLocalSystemSid)
                  and not api.IsWellKnownSid(sid, win32.WinBuiltinAdministratorsSid)):
                raise Problem("unsupported_state_identity", "새 파일의 기본 소유자가 내부 상태의 허용 범위를 벗어납니다.", 5)
        return user
    finally:
        close_handle(kernel, token)


def _access_text(api, kernel, descriptor):
    text = ctypes.c_void_p()
    _require(api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, win32.SDDL_REVISION_1,
        win32.OWNER_SECURITY_INFORMATION | win32.DACL_SECURITY_INFORMATION, ctypes.byref(text), None))
    try:
        return ctypes.wstring_at(text)
    finally:
        _free(kernel, text)


def _owner_and_dacl(api, kernel, handle):
    descriptor = ctypes.c_void_p()
    error = api.GetSecurityInfo(handle, win32.SE_FILE_OBJECT,
                                win32.OWNER_SECURITY_INFORMATION | win32.DACL_SECURITY_INFORMATION,
                                None, None, None, None, ctypes.byref(descriptor))
    if error != win32.ERROR_SUCCESS:
        raise Problem("state_protection_failed",
                      f"파일 또는 폴더의 소유자와 접근 권한을 조회하지 못했습니다. Windows 오류: {error}.", 3)
    try:
        return _access_text(api, kernel, descriptor)
    finally:
        _free(kernel, descriptor)


def file_access(stream):
    """현재 열린 파일의 소유자와 접근 규칙을 비교하기 위한 값. 저장하거나 출력하지 않는다."""
    import msvcrt

    return _owner_and_dacl(security_api(), file_api(), msvcrt.get_osfhandle(stream.fileno()))


def _check_access(api, kernel, handle, expected, *, inherited=False):
    # 직접 생성한 단순 정책의 정규화 표현을 비교한다. 임의 ACL의 의미 동등성 검사가 아니다.
    actual = _owner_and_dacl(api, kernel, handle)
    if inherited:
        # 명시/자동 상속의 표식은 허용 계정과 접근 mask를 바꾸지 않는다.
        # 새 자식의 단순 ACE 두 표현만 허용하며 보호/거부/조건부 ACE는 완화하지 않는다.
        actual = actual.replace("D:AI(", "D:(").replace(";OICIID;", ";OICI;").replace(";ID;", ";;")
    actual_owner, _, actual_dacl = actual.partition("D:")
    expected_owner, _, expected_dacl = expected.partition("D:")
    # 자식의 기본 소유자는 관리자 실행 등에서 부모와 다를 수 있다.
    # 기존 정책의 SYSTEM/Administrators만 인정하며 DACL은 그대로 비교한다.
    owner_matches = (actual_owner == expected_owner
                     or (inherited and actual_owner in ("O:SY", "O:BA")))
    if not owner_matches or actual_dacl != expected_dacl:
        changed = []
        if not owner_matches:
            changed.append("소유자")
        if actual_dacl != expected_dacl:
            changed.append("접근 규칙")
        raise Problem("state_protection_changed",
                      f"상태 파일 또는 폴더의 {'와 '.join(changed)}가 준비한 내용과 다릅니다. 자료를 보존합니다.", 3)


def check_private_child(path: Path, *, directory=False):
    """새 내부 루트에서 상속받은 자식의 소유자/허용 범위를 조회만 한다.

    최초 인계 중 제품이 생성한 자식에 한정한다. 실제 호스트가 권한을 추가한
    운영 폴더나 임의 사용자 파일에 이 단순 정책을 강제하지 않는다.
    """
    check_file_path(path)
    api, kernel = security_api(), file_api()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    owner = _process_user(api, kernel)
    inheritance = "OICI" if directory else ""
    policy = f"O:{owner}D:(A;{inheritance};FA;;;{owner})(A;{inheritance};FA;;;SY)(A;{inheritance};FA;;;BA)"
    descriptor = ctypes.c_void_p()
    _require(api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        policy, win32.SDDL_REVISION_1, ctypes.byref(descriptor), None))
    try:
        expected = _access_text(api, kernel, descriptor)
        with protected_parents(kernel, path):
            handle = open_existing(kernel, path, directory=directory, read_security=True,
                                   share=win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE)
            try:
                check_handle(kernel, handle, path, directory=directory)
                _check_access(api, kernel, handle, expected, inherited=True)
            finally:
                close_handle(kernel, handle)
    finally:
        _free(kernel, descriptor)


@contextmanager
def private_directory(path: Path, *, create=True):
    """현재 실행 계정, SYSTEM과 관리자만 허용한 새 폴더를 확보하고 확인한다.

    생성 전에 소유자와 보호 DACL을 지정하며 자식에게 같은 허용을 상속한다.
    기본 생성은 기존 이름을 재사용하지 않는다. create=False는 호출자가 같은 인계의
    폴더 식별을 확인한 재개에서 정책을 조회만 하는 경로다. 기존 권한을 바꾸지 않는다.
    실패/중단 뒤 남은 폴더도
    삭제하지 않는다. 전체 감사 정책 복제, 암호화, Codex 접근 승인과 인계 활성화는
    이 함수의 책임이 아니다. 관리자 접근이나 소유자의 의도적인 변경을 차단하지 않는다.
    """
    if os.name != "nt":
        raise Problem("unsupported_platform", "개인 상태 권한의 현재 지원 대상은 Windows입니다.", 5)
    check_file_path(path)
    if type(create) is not bool:
        raise Problem("invalid_file_request", "내부 폴더의 생성 또는 재조회 여부를 확인해 주세요.", 2)
    api = security_api()
    kernel = file_api()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    owner = _process_user(api, kernel)
    # SDDL의 P는 부모 DACL 상속 차단, OI/CI는 자식 상속, FA는 전체 접근이다.
    # SY/BA는 SDK의 SYSTEM/Administrators 별칭이며 번역된 계정명을 사용하지 않는다.
    policy = f"O:{owner}D:P(A;OICI;FA;;;{owner})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    descriptor = ctypes.c_void_p()
    _require(api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        policy, win32.SDDL_REVISION_1, ctypes.byref(descriptor), None))
    try:
        expected = _access_text(api, kernel, descriptor)
        with protected_parents(kernel, path) as parent:
            if create:
                handle = create_handle(parent, path.name, directory=True, security_descriptor=descriptor,
                                       access=win32.FILE_TRAVERSE | win32.FILE_READ_ATTRIBUTES
                                              | win32.READ_CONTROL | win32.SYNCHRONIZE,
                                       share=win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE)
            else:
                handle = open_existing(kernel, path, directory=True, read_security=True)
            try:
                check_handle(kernel, handle, path, directory=True)
                identity = file_identity(kernel, handle)
                _check_access(api, kernel, handle, expected)
                yield path
                check_handle(kernel, handle, path, directory=True)
                if file_identity(kernel, handle) != identity:
                    raise Problem("state_protection_changed", "보호한 상태 폴더의 식별이 달라졌습니다.", 3)
                _check_access(api, kernel, handle, expected)
            finally:
                close_handle(kernel, handle)
    finally:
        _free(kernel, descriptor)
