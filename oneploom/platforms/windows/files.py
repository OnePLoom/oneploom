"""Windows 파일의 보호 읽기, 신규 후보 생성과 이름 변경. 기록과 복구는 호출자가 맡는다."""

from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat

from . import constants as win32
from ...errors import Problem
from .paths import check_local_path, windows_path


READ_BUFFER_SIZE = 128 * 1024  # 내부 읽기 버퍼이며 파일 크기 제한이 아니다.
_OPERATION_ROOTS = ContextVar("oneploom_file_roots", default=())


class UnstableFileLink(Problem):
    """저장 중 파일 연결이 바뀌었거나 확인되지 않아 추가 쓰기를 중단해야 한다."""


class FileInformation(ctypes.Structure):
    """Windows BY_HANDLE_FILE_INFORMATION의 배치. 식별은 열린 파일의 fstat로 조회한다."""

    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation_time", wintypes.FILETIME),
        ("access_time", wintypes.FILETIME),
        ("write_time", wintypes.FILETIME),
        ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]


class FileIdInformation(ctypes.Structure):
    """FILE_ID_INFO: 같은 기기의 볼륨 식별값과 128비트 파일 식별값."""

    _fields_ = [("volume", ctypes.c_ulonglong), ("file_id", ctypes.c_ubyte * 16)]


class RenameInformation(ctypes.Structure):
    """FILE_RENAME_INFORMATION의 앞부분. 이름은 UTF-16 길이에 맞게 별도로 할당한다."""

    _fields_ = [("flags", wintypes.DWORD), ("root", wintypes.HANDLE),
                ("length", wintypes.DWORD), ("name", wintypes.WCHAR * 1)]


class IoStatus(ctypes.Structure):
    """IO_STATUS_BLOCK의 포인터 크기 union과 결과 정보."""

    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


class UnicodeString(ctypes.Structure):
    """Native API가 받는 UTF-16 바이트 길이와 문자열 주소."""

    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT),
                ("buffer", ctypes.c_void_p)]


class ObjectAttributes(ctypes.Structure):
    """새 파일 이름을 보호한 부모 핸들 안에서 해석하도록 지정한다."""

    _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE),
                ("name", ctypes.POINTER(UnicodeString)), ("attributes", wintypes.ULONG),
                ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]


@dataclass(frozen=True)
class FileState:
    """계획한 실제 파일과 본문을 대조할 값. 프로젝트 소유나 승인의 증명은 아니다."""

    device: int
    inode: int
    sha256: str


@dataclass(frozen=True)
class FileObservation:
    """보호하며 읽은 본문의 관측. 경로 소유나 보안 속성/추가 스트림 보존의 증명은 아니다."""

    identity: str
    sha256: str
    size: int
    file_id: str

    def matches_after_rename(self, other) -> bool:
        """기록된 이름 변경의 파일/본문 대조. 생성 시각을 포함한 일반 재조회와 구별한다.

        삭제된 이름의 재사용은 같은 파일의 생성 시각을 바꿀 수 있다.
        실행 소유, 원래/새 경로와 기록 단계의 확인은 호출자의 책임이다.
        파일 ID는 삭제 후 영구 고유성을 보장하는 값이 아니다.
        """
        return (isinstance(other, FileObservation) and self.file_id == other.file_id
                and self.sha256 == other.sha256 and self.size == other.size)


def file_api():
    """64비트 핸들과 문자열이 잘리지 않도록 Windows 함수의 형식을 지정한다."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    api.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
    api.GetFileInformationByHandle.restype = wintypes.BOOL
    api.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD]
    api.GetFileInformationByHandleEx.restype = wintypes.BOOL
    api.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                           wintypes.DWORD, wintypes.DWORD]
    api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    api.GetFileType.argtypes = [wintypes.HANDLE]
    api.GetFileType.restype = wintypes.DWORD
    return api


def file_identity(api, handle):
    """열린 객체의 볼륨/128비트 ID를 읽는다. 삭제 뒤 영구 고유성을 보장하지 않는다."""
    info = FileIdInformation()
    if not api.GetFileInformationByHandleEx(handle, win32.FileIdInfo,
                                           ctypes.byref(info), ctypes.sizeof(info)):
        raise Problem("state_identity_failed", "열린 대상의 식별값을 확인하지 못했습니다. 경로 문자열로 대신하지 않습니다.", 3)
    return info.volume.to_bytes(8, "little") + bytes(info.file_id)


def directory_identity(path: Path, *, operating_root=False) -> str:
    """볼륨/파일 ID와 생성 시각을 대조한다. 운영 루트 자체의 조회에는 상위 폴더를 열지 않는다."""
    protect = protected_root if operating_root else protected_directory
    with protect(path) as handle:
        return _observed_identity(file_api(), handle)


@contextmanager
def protected_parent(path: Path):
    """아직 없는 대상도 부모를 고정한 동안 같은 폴더에만 생성할 수 있도록 식별값을 제공한다."""
    check_file_path(path)
    api = file_api()
    with protected_parents(api, path) as handle:
        if handle is None:
            raise Problem("unsupported_file_location", "운영 루트 자체를 새로 만들 수 없습니다.", 5)
        yield _observed_identity(api, handle)


def _observed_identity(api, handle):
    """열린 파일/폴더의 식별과 생성 시각을 같은 형식으로 묶는다."""
    identity = file_identity(api, handle)
    info = FileInformation()
    if not api.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise Problem("state_identity_failed", "열린 대상의 생성 시각을 확인하지 못했습니다.", 3)
    created = (info.creation_time.dwHighDateTime << 32) | info.creation_time.dwLowDateTime
    if not created:
        raise Problem("state_identity_failed", "생성 시각을 제공하지 않는 대상에는 연결 식별을 기록할 수 없습니다.", 3)
    return hashlib.sha256(identity + created.to_bytes(8, "little")).hexdigest()


def close_handle(api, handle):
    if not api.CloseHandle(handle):
        raise Problem("file_close_failed", "파일 보호 핸들을 반환하지 못했습니다. 실제 파일 상태를 확인해 주세요.")


def open_existing(api, path, *, directory, rename=False, share=None, read_security=False, write=False):
    """재분석 지점을 따라가지 않고 기존 대상만 연다. 부모의 삭제 공유는 허용하지 않는다."""
    # 접근 0이나 READ_ATTRIBUTES만으로는 빈 폴더의 이름 변경이 막히지 않았다.
    access = win32.FILE_TRAVERSE if directory else win32.GENERIC_READ
    if read_security:
        access |= win32.READ_CONTROL
    if rename:
        access |= win32.DELETE  # 이름 변경 권한. 본문 쓰기 권한은 추가하지 않는다.
    if write:
        access |= win32.GENERIC_WRITE
    # 자식 이름 변경에도 부모의 쓰기 공유가 필요하다. 부모 자체의 이름 변경은 DELETE 공유로 제한한다.
    if share is None:
        share = (win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE) if directory else 0
    # BACKUP_SEMANTICS로 실제 디렉토리도 열어 종류를 구분한다. 별도 권한 활성화는 하지 않는다.
    flags = win32.FILE_FLAG_OPEN_REPARSE_POINT | win32.FILE_FLAG_BACKUP_SEMANTICS
    handle = api.CreateFileW(str(path), access, share, None, win32.OPEN_EXISTING, flags, None)
    if handle == win32.INVALID_HANDLE_VALUE:
        error = ctypes.get_last_error()
        if error in (win32.ERROR_FILE_NOT_FOUND, win32.ERROR_PATH_NOT_FOUND):
            raise Problem("file_not_found", "보호할 기존 파일 또는 부모 폴더가 없습니다. 새로 생성하지 않습니다.", 3)
        if error in (win32.ERROR_SHARING_VIOLATION, win32.ERROR_LOCK_VIOLATION):
            raise Problem("file_busy", "다른 접근과 충돌해 파일을 보호할 수 없습니다. 사용 중인 작업을 확인해 주세요.")
        if error == win32.ERROR_ACCESS_DENIED:
            raise Problem("file_access_denied", "파일 접근이 거부됐습니다. 읽기 전용 속성과 접근 권한을 확인해 주세요.")
        raise Problem("file_open_failed", f"기존 파일을 열지 못했습니다. Windows 오류: {error}.")
    return handle


def check_handle(api, handle, path, *, directory, single_link=True):
    """열린 대상의 종류, 링크와 실제 경로를 확인한다. 승인과 프로젝트 소유를 대신하지 않는다."""
    info = FileInformation()
    if not api.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise Problem("file_information_failed", "열린 파일의 속성을 확인하지 못했습니다.")
    if (info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
            or (not directory and (not info.links or (single_link and info.links != 1)))
            or api.GetFileType(handle) != win32.FILE_TYPE_DISK):
        raise Problem("unsupported_file", "재분석 지점, 하드 링크 또는 지원하지 않는 파일 종류입니다.", 5)
    if handle_path(api, handle) != path:
        raise Problem("file_path_changed", "열린 파일의 실제 경로가 요청한 경로와 다릅니다. 별칭이나 교체 여부를 확인해 주세요.")


def handle_path(api, handle) -> Path:
    """열린 핸들이 가리키는 현재 경로를 누락 없이 읽는다."""
    flags = win32.FILE_NAME_NORMALIZED | win32.VOLUME_NAME_DOS
    length = api.GetFinalPathNameByHandleW(handle, None, 0, flags)
    if not length:
        raise Problem("file_information_failed", "열린 파일의 실제 경로를 확인하지 못했습니다.")
    buffer = ctypes.create_unicode_buffer(length)
    received = api.GetFinalPathNameByHandleW(handle, buffer, length, flags)
    if not received or received >= length:
        raise Problem("file_information_failed", "실제 경로가 완전히 반환되지 않았습니다.")
    actual = Path(buffer.value.removeprefix("\\\\?\\"))
    try:
        check_local_path(actual)
    except ValueError as error:
        raise Problem("unsupported_file_location", "실제 파일 위치가 지원하는 Windows 로컬 경로가 아닙니다.", 5) from error
    return actual


def check_file_path(path: Path):
    """열기와 이름 변경이 같은 Windows 로컬 경로 기준을 사용한다."""
    if os.name != "nt":
        raise Problem("unsupported_platform", "현재 파일 보호 구현의 지원 대상은 Windows입니다.", 5)
    try:
        windows_path(str(path), absolute=True)
        if ".." in path.parts or path == Path(path.anchor):
            raise ValueError("정규 절대 파일 경로가 필요합니다.")
        check_local_path(path)
    except ValueError as error:
        raise Problem("unsupported_file_location", "보호 대상에는 별칭이 아닌 Windows 로컬 파일의 절대 경로가 필요합니다.", 5) from error


@contextmanager
def protected_root(path: Path):
    """확인한 운영 루트를 고정한다. 권한을 부여하거나 상위 폴더를 열지 않는다.

    연결과 문서 조회 등 운영 범위가 정해진 호출에서 사용한다. 루트 아래의 기존 파일 보호는
    유지하고 다른 경로와 설치/교체의 기본 부모 보호는 바꾸지 않는다.
    """
    check_file_path(path)
    api = file_api()
    handle = open_existing(api, path, directory=True)
    try:
        check_handle(api, handle, path, directory=True)
        token = _OPERATION_ROOTS.set((*_OPERATION_ROOTS.get(), (path, handle)))
        try:
            yield handle
            check_handle(api, handle, path, directory=True)
        finally:
            _OPERATION_ROOTS.reset(token)
    finally:
        close_handle(api, handle)


@contextmanager
def protected_parents(api, path):
    """명시한 운영 루트 또는 드라이브부터 부모를 보호한다."""
    with ExitStack() as parents:
        roots = [(root, handle) for root, handle in _OPERATION_ROOTS.get() if path.is_relative_to(root)]
        boundary, handle = max(roots, key=lambda item: len(item[0].parts)) if roots else (None, None)
        if boundary is not None:
            check_handle(api, handle, boundary, directory=True)
            if path == boundary:
                handle = None  # 루트 자신의 부모를 연 것으로 취급하지 않는다.
        for parent in reversed(path.parents):
            if boundary is not None and (parent == boundary or not parent.is_relative_to(boundary)):
                continue
            handle = open_existing(api, parent, directory=True)
            parents.callback(close_handle, api, handle)
            check_handle(api, handle, parent, directory=True)
        yield handle


@contextmanager
def checked_stream(api, handle, path, *, writable=False):
    """열린 파일을 확인하고 스트림에 핸들을 넘긴다. 실패 단계와 무관하게 한 번 반환한다."""
    import msvcrt

    descriptor = None
    stream = None
    try:
        check_handle(api, handle, path, directory=False)
        flags = os.O_BINARY | os.O_NOINHERIT | (os.O_RDWR if writable else os.O_RDONLY)
        descriptor = msvcrt.open_osfhandle(handle, flags)
        handle = None  # 이제 descriptor가 핸들의 수명을 소유한다.
        stream = os.fdopen(descriptor, "r+b" if writable else "rb", buffering=0)
        descriptor = None  # 이제 stream.close()가 descriptor와 핸들을 반환한다.
        yield stream
    finally:
        try:
            if stream is not None:
                stream.close()
            elif descriptor is not None:
                os.close(descriptor)
            elif handle is not None:
                close_handle(api, handle)
        except OSError as error:
            raise Problem("file_close_failed", "파일 보호의 종료를 확인하지 못했습니다. 같은 파일의 실제 상태를 확인해 주세요.") from error


@contextmanager
def protected_file(path: Path, *, rename=False, read_shared=False, write=False):
    """기존 파일을 보호하며 읽는다. rename=True일 때만 같은 핸들의 이름 변경을 허용한다.

    read_shared=True이면 다른 읽기 핸들을 허용하되 쓰기/삭제 공유는 허용하지 않는다.
    write=True는 기존 객체의 본문 쓰기를 명시하며 읽기 공유와 함께 쓰지 않는다.
    백업/계획/복구는 호출자가 준비한다. 보호 중에도 하드 링크 등 메타데이터는
    바뀔 수 있으므로 승인, 실행 소유와 반영 기록은 호출자가 확인해야 한다.
    본문에서 AI/사용자 응답을 기다리거나 DB/사본을 자동 생성하지 않는다.
    """
    check_file_path(path)
    if (type(rename) is not bool or type(read_shared) is not bool or type(write) is not bool
            or write and read_shared):
        raise Problem("invalid_file_request", "파일 이름 변경 또는 읽기 공유의 허용 여부가 올바르지 않습니다.", 2)
    api = file_api()
    with protected_parents(api, path):
        handle = open_existing(api, path, directory=False, rename=rename, write=write,
                               share=win32.FILE_SHARE_READ if read_shared else 0)
        with checked_stream(api, handle, path, writable=write) as stream:
            yield stream


def create_handle(parent, name, *, access, share=0, directory=False, security_descriptor=None):
    """보호한 부모의 새 이름만 연다. 접근과 공유는 사용 목적을 아는 내부 호출자가 정한다."""
    api = ctypes.WinDLL("ntdll", use_last_error=True)
    api.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatus),
                                ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
                                wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]
    api.NtCreateFile.restype = wintypes.LONG
    api.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    api.RtlNtStatusToDosError.restype = wintypes.ULONG
    try:
        encoded = name.encode("utf-16-le")
    except UnicodeEncodeError as error:
        raise Problem("invalid_file_request", "후보 파일 이름에 올바르지 않은 Unicode 문자가 있습니다.", 2) from error
    if len(encoded) > win32.MAX_UNICODE_NAME_BYTES:
        raise Problem("invalid_file_request", "후보 파일 이름이 Windows 문자열 길이 범위를 넘습니다.", 2)
    text = ctypes.create_string_buffer(encoded + b"\0\0")
    name_info = UnicodeString(len(encoded), len(encoded) + 2, ctypes.addressof(text))
    # 뒤늦게 바뀐 폴더 연결을 따라가지 않는다.
    attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), parent,
                                  ctypes.pointer(name_info), win32.OBJ_CASE_INSENSITIVE | win32.OBJ_DONT_REPARSE,
                                  security_descriptor, None)
    handle = wintypes.HANDLE()
    status = IoStatus()
    # 동기 입출력에 필요한 SYNCHRONIZE도 호출자의 접근에 포함한다. 특권 활성화는 없다.
    kind = win32.FILE_DIRECTORY_FILE if directory else win32.FILE_NON_DIRECTORY_FILE
    options = win32.FILE_OPEN_REPARSE_POINT | win32.FILE_SYNCHRONOUS_IO_NONALERT | kind
    attributes_value = stat.FILE_ATTRIBUTE_DIRECTORY if directory else stat.FILE_ATTRIBUTE_NORMAL
    result = api.NtCreateFile(ctypes.byref(handle), access, ctypes.byref(attributes),
                              ctypes.byref(status), None, attributes_value, share, win32.FILE_CREATE,
                              options, None, 0)  # 기존 이름은 열지 않으며 확장 속성 입력은 없다.
    if result != win32.STATUS_SUCCESS or status.status or status.information != win32.FILE_CREATED:
        if handle.value is not None:
            close_handle(file_api(), handle)
        native_error = result or ctypes.c_long(status.status or 0).value
        error = api.RtlNtStatusToDosError(native_error) if native_error else 0
        if error in (win32.ERROR_FILE_EXISTS, win32.ERROR_ALREADY_EXISTS):
            raise Problem("file_destination_exists", "후보 위치에 이미 파일이 있습니다. 기존 대상을 보존합니다.")
        if error in (win32.ERROR_SHARING_VIOLATION, win32.ERROR_LOCK_VIOLATION):
            raise Problem("file_busy", "다른 접근과 충돌해 새 후보를 만들지 못했습니다.")
        if error == win32.ERROR_ACCESS_DENIED:
            raise Problem("file_access_denied", "후보 생성이 거부됐습니다. 기존 권한과 속성을 임의로 바꾸지 않습니다.")
        raise Problem("file_create_failed", f"새 후보의 생성을 확인하지 못했습니다. 실제 위치를 확인해 주세요. Windows 오류: {error}.")
    return handle.value


@contextmanager
def protected_directory(path: Path, *, create=False, exclusive=False):
    """실제 폴더와 부모를 보호한다. 새 폴더는 보호한 부모 안에서만 만든다.

    create=True는 없는 폴더의 생성을 명시한다. exclusive=True이면 기존 이름은
    빈 폴더여도 재사용하지 않는다. 오류나 중단 뒤 만든 폴더를 자동 삭제하지 않는다.
    자식 생성/변경은 막지 않으므로 실행 소유와 자식별 검사는 호출자가 수행한다.
    """
    check_file_path(path)
    if type(create) is not bool or type(exclusive) is not bool or (exclusive and not create):
        raise Problem("invalid_file_request", "폴더 생성과 기존 이름 재사용 여부를 확인해 주세요.", 2)
    if create and any(path == root for root, _ in _OPERATION_ROOTS.get()):
        if exclusive:
            raise Problem("file_destination_exists", "운영 루트는 이미 존재합니다. 새 폴더로 만들지 않습니다.")
        create = False
    api = file_api()
    with protected_parents(api, path) as parent:
        if create:
            try:
                handle = create_handle(parent, path.name, directory=True,
                                       access=win32.FILE_TRAVERSE | win32.FILE_READ_ATTRIBUTES | win32.SYNCHRONIZE,
                                       share=win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE)
            except Problem as error:
                if exclusive or error.reason != "file_destination_exists":
                    raise
                handle = open_existing(api, path, directory=True)
        else:
            handle = open_existing(api, path, directory=True)
        try:
            check_handle(api, handle, path, directory=True)
            yield handle
            check_handle(api, handle, path, directory=True)
        finally:
            close_handle(api, handle)


@contextmanager
def candidate_file(path: Path):
    """새 후보만 만들고 열린 동안 읽기/쓰기를 제공한다. 기존 대상은 덮어쓰지 않는다.

    부모 폴더는 이미 존재해야 한다. 호출자는 승인/작업 기록을 먼저 확보해야 하며
    본문, 권한/속성 준비와 검증, DB 기록 및 배치는 별도로 완료해야 한다.
    오류나 중단 뒤에도 후보를 자동 삭제하지 않는다. 이 함수의 종료는 저장 완료가 아니다.
    """
    check_file_path(path)
    if any(path == root for root, _ in _OPERATION_ROOTS.get()):
        raise Problem("file_destination_exists", "운영 루트에 파일을 만들거나 기존 폴더를 바꾸지 않습니다.")
    api = file_api()
    with protected_parents(api, path) as parent:
        access = (win32.GENERIC_READ | win32.GENERIC_WRITE | win32.SYNCHRONIZE
                  | win32.DELETE | win32.WRITE_DAC | win32.WRITE_OWNER)
        handle = create_handle(parent, path.name, access=access)
        with checked_stream(api, handle, path, writable=True) as stream:
            yield stream


@contextmanager
def protected_database(path: Path):
    """기존 DB의 이름과 부모를 보호하되 SQLite 읽기/쓰기는 공유한다.

    새 파일을 생성하거나 본문을 읽지 않는다. 반환한 식별은 보호 수명 안에서 사용한다.
    원시 쓰기를 막는 잠금은 아니며 DB 트랜잭션과 작업 실행 소유는 별도로 필요하다.
    """
    check_file_path(path)
    import msvcrt

    api = file_api()
    with protected_parents(api, path):
        handle = open_existing(api, path, directory=False,
                               share=win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE)
        with checked_stream(api, handle, path) as stream:
            actual = msvcrt.get_osfhandle(stream.fileno())
            identity = _observed_identity(api, actual)
            yield identity
            check_handle(api, actual, path, directory=False)
            if _observed_identity(api, actual) != identity:
                raise Problem("state_identity_changed", "사용 중인 DB의 실제 식별이 바뀌었습니다. 현재 기록을 확인해 주세요.", 3)


class ReservedDatabase:
    """현재 문맥에서 보호한 빈 DB 대상. 초기화/복사에 한 번만 전달한다.

    직접 생성하지 않고 reserve_database 또는 reopen_empty_database의 반환값을 사용한다.
    경로와 식별 관측은 준비 기록에 쓸 수 있지만 사용자 허가나 영구 소유 증명은
    아니다. Python 내부 API의 오용 검사이며 악의적인 Python 호출자를 격리하지 않는다.
    """

    def __init__(self, path, stream):
        import msvcrt

        self._path = path
        self._stream = stream
        self._used = False
        self._identity = _observed_identity(file_api(), msvcrt.get_osfhandle(stream.fileno()))

    @property
    def path(self) -> Path:
        return self._path

    @property
    def identity(self) -> str:
        return self._identity

    def claim_empty(self) -> Path:
        """보호 중인 같은 빈 파일을 한 번 확인하고 초기화/복사 대상으로 소비한다."""
        if self._stream is None or self._stream.closed or self._used:
            raise Problem("invalid_database_reservation", "새 DB 대상의 보호가 끝났거나 이미 사용했습니다. 남은 파일을 확인해 주세요.", 3)
        # 실패한 시도도 재사용하지 않는다. 후보를 지우거나 새로 확보하지 않는다.
        self._used = True
        import msvcrt

        api = file_api()
        try:
            handle = msvcrt.get_osfhandle(self._stream.fileno())
            check_handle(api, handle, self.path, directory=False)
            if (_observed_identity(api, handle) != self.identity
                    or os.fstat(self._stream.fileno()).st_size != 0):
                raise Problem("database_reservation_changed", "확보한 새 DB 대상의 식별이나 빈 상태가 바뀌었습니다. 내용을 덮지 않습니다.", 3)
        except OSError as error:
            raise Problem("invalid_database_reservation", "확보한 새 DB 대상의 상태를 확인하지 못했습니다. 남은 파일을 보존해 주세요.", 3) from error
        return self.path


@contextmanager
def reserve_database(path: Path):
    """SQLite 초기화/백업에 사용할 새 파일만 확보하고 이름과 부모를 보호한다.

    호출자는 최초 생성의 승인, 위치/소유와 제외 효력을 먼저 확인한다. 부모는
    존재해야 하며 기존 파일은 빈 파일이어도 재사용하지 않는다. 반환한 대상의
    path/identity로 준비 기록을 먼저 남길 수 있다. claim_empty로 한 번 소비한
    경로를 SQLite의 mode=rw로 열고, 모든 연결을 이 문맥 안에서 닫아야 한다.
    읽기/쓰기는 SQLite와 공유한다. 임의 원시 쓰기나 늦은 하드 링크까지 차단하지
    않으며 승인/실행 소유와 SQLite 트랜잭션을 대신하지 않는다.
    이 함수는 스키마/초기 기록을 만들지 않고 오류 뒤 파일을 삭제하지 않는다.
    정상 종료도 DB 초기화 완료가 아니다. 호출자가 실제 기록을 검증해야 한다.
    """
    check_file_path(path)

    api = file_api()
    with protected_parents(api, path) as parent:
        access = win32.GENERIC_READ | win32.GENERIC_WRITE | win32.SYNCHRONIZE
        share = win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE
        handle = create_handle(parent, path.name, access=access, share=share)
        with _database_reservation(api, handle, path) as reserved:
            yield reserved


@contextmanager
def reopen_empty_database(path: Path, *, expected_identity: str):
    """준비 기록으로 소유를 확인한 같은 빈 파일만 다시 보호한다. 기존 내용은 쓰지 않는다.

    호출자는 원본의 실제 인계 기록과 대상 루트/실행 소유를 먼저 확인해야 한다.
    빈 파일의 발견만으로 호출하지 않는다. 닫힌 ReservedDatabase 객체는 재사용하지
    않으며 새 보호 문맥에서 한 번의 복사만 허용한다. 비어 있지 않으면 보존 후 거부한다.
    """
    check_file_path(path)
    if not isinstance(expected_identity, str) or not expected_identity.strip():
        raise Problem("invalid_database_reservation", "기존 준비 기록의 실제 대상 식별이 필요합니다.", 2)
    api = file_api()
    with protected_parents(api, path):
        handle = open_existing(api, path, directory=False,
                               share=win32.FILE_SHARE_READ | win32.FILE_SHARE_WRITE)
        with _database_reservation(api, handle, path, expected_identity=expected_identity) as reserved:
            yield reserved


@contextmanager
def _database_reservation(api, handle, path, *, expected_identity=None):
    """새 확보와 기록으로 확인한 빈 후보 재개가 같은 보호 수명/종료 검사를 사용한다."""
    import msvcrt

    with checked_stream(api, handle, path) as stream:
        reserved = ReservedDatabase(path, stream)
        try:
            if expected_identity is not None and (reserved.identity != expected_identity
                    or os.fstat(stream.fileno()).st_size != 0):
                raise Problem("database_reservation_changed", "기록한 후보와 식별 또는 빈 상태가 다릅니다. 기존 내용을 보존합니다.", 3)
            yield reserved
            check_handle(api, msvcrt.get_osfhandle(stream.fileno()), path, directory=False)
            if _observed_identity(api, msvcrt.get_osfhandle(stream.fileno())) != reserved.identity:
                raise Problem("database_reservation_changed", "DB 대상의 식별이 준비 이후 달라졌습니다. 인계를 완료하지 않습니다.", 3)
        finally:
            reserved._stream = None


def _mark_deleted(api, handle):
    disposition = wintypes.BOOLEAN(True)
    api.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    api.SetFileInformationByHandle.restype = wintypes.BOOL
    if not api.SetFileInformationByHandle(handle, win32.FileDispositionInfo,
                                         ctypes.byref(disposition), ctypes.sizeof(disposition)):
        raise Problem("file_remove_failed", "사용 중이거나 보호된 자료를 제거하지 못했습니다. 사용 중인 창을 닫은 뒤 다시 확인해 주세요.", 3)


@contextmanager
def prepared_file_removal(path: Path, *, expected: FileObservation):
    """삭제 전에 쓰기/삭제 접근을 확보하고 같은 핸들의 삭제 함수를 제공한다.

    본문은 쓰지 않는다. 쓰기 접근으로 실행 중인 이미지와 충돌을 확인하고,
    전체 파일의 준비가 끝날 때까지 핸들을 유지해 새 접근도 막는다.
    """
    import msvcrt
    from .metadata import check_data_streams

    check_file_path(path)
    api = file_api()
    with protected_parents(api, path):
        handle = open_existing(api, path, directory=False, rename=True, write=True)
        with checked_stream(api, handle, path) as stream:
            if observe_stream(stream, path)[0] != expected:
                raise Problem("file_changed", "제거 대상이 기록 이후 변경됐습니다. 현재 파일을 보존합니다.", 3)
            check_data_streams(path, api=api)

            def remove():
                # 다른 파일의 준비와 기록이 끝날 때까지 링크 수와 추가 스트림은 고정되지 않는다.
                current = msvcrt.get_osfhandle(stream.fileno())
                with protected_parents(api, path):
                    check_handle(api, current, path, directory=False)
                    if _observed_identity(api, current) != expected.identity:
                        raise Problem("file_changed", "제거 준비 후 파일 식별이 달라졌습니다. 현재 파일을 보존합니다.", 3)
                    check_data_streams(path, api=api)
                    _mark_deleted(api, current)

            yield remove


def remove_empty_directory(path: Path, *, expected_identity: str):
    """현재 식별이 같은 빈 폴더만 삭제한다. 새 자식이 생기면 OS가 삭제를 거부한다."""
    from .metadata import check_data_streams

    api = file_api()
    with protected_parents(api, path):
        handle = open_existing(api, path, directory=True, rename=True)
        try:
            check_handle(api, handle, path, directory=True)
            if _observed_identity(api, handle) != expected_identity:
                raise Problem("file_changed", "제거할 폴더가 교체됐습니다. 현재 폴더를 보존합니다.", 3)
            check_data_streams(path)
            _mark_deleted(api, handle)
        finally:
            close_handle(api, handle)


def file_state(stream) -> FileState:
    """보호한 스트림에서 실제 파일 식별과 전체 본문 해시를 읽고 원래 읽기 위치로 돌아온다."""
    info = os.fstat(stream.fileno())
    digest, _ = _hash_content(stream)
    return FileState(info.st_dev, info.st_ino, digest)


def observe_file(path: Path, *, read_shared=False) -> FileObservation:
    """일반 파일의 전체 본문을 보호하며 읽고 전후 식별/크기/변경 시각을 대조한다."""
    observation, _ = _observe_file(path, read_content=False, read_shared=read_shared)
    return observation


def read_observed_file(path: Path, *, read_shared=False) -> tuple[FileObservation, bytes]:
    """목록처럼 본문 해석이 필요한 파일을 같은 보호 핸들로 읽고 관측과 함께 반환한다.

    전체 본문을 메모리에 보관한다. 큰 사본의 해시만 필요한 호출은 observe_file을
    사용한다. 본문을 다시 읽은 값도 해시/크기와 대조하며 경로를 다시 열지 않는다.
    """
    return _observe_file(path, read_content=True, read_shared=read_shared)


def _observe_file(path, *, read_content, read_shared=False):
    try:
        with protected_file(path, read_shared=read_shared) as stream:
            observation, body = observe_stream(stream, path, read_content=read_content)
        return observation, body
    except OSError as error:
        raise Problem("file_read_failed", "파일 본문을 끝까지 읽지 못했습니다. 기존 자료와 기록을 보존해 주세요.", 3) from error


def observe_stream(stream, path, *, read_content=False):
    """같은 보호 핸들의 식별과 본문을 대조한다. 핸들의 수명은 호출자가 유지한다."""
    import msvcrt

    api = file_api()
    handle = msvcrt.get_osfhandle(stream.fileno())
    identity = _observed_identity(api, handle)
    identifier = hashlib.sha256(file_identity(api, handle)).hexdigest()
    before = os.fstat(stream.fileno())
    digest, size = _hash_content(stream)
    body = None
    if read_content:
        stream.seek(0)
        body = stream.read()
        if len(body) != size or hashlib.sha256(body).hexdigest() != digest:
            raise Problem("file_changed", "파일 관측과 읽은 본문이 다릅니다. 원본을 보존해 주세요.", 3)
    # 이름 변경 보호만으로 부모의 재분석 속성 변경까지 막지는 못한다.
    with protected_parents(api, path):
        check_handle(api, handle, path, directory=False)
    after = os.fstat(stream.fileno())
    if (identity != _observed_identity(api, handle)
            or before.st_size != size or after.st_size != size
            or before.st_mtime_ns != after.st_mtime_ns):
        raise Problem("file_changed", "파일을 읽는 동안 식별이나 내용 관측이 달라졌습니다. 기존 자료를 보존하고 다시 확인해 주세요.", 3)
    return FileObservation(identity, digest, size, identifier), body


def copy_verified_file(source: Path, destination: Path, *, expected: FileObservation,
                       on_created=None, check_source=None) -> FileObservation:
    """확인한 일반 파일의 본문을 새 후보에 저장하고 닫힌 뒤까지 대조한다.

    호출자는 작업/허가와 후보 위치를 먼저 기록한다. 기존 파일을 덮지 않으며
    실패 뒤 후보를 보존한다. 권한/속성 복제, 최종 배치나 DB 기록 완료는 아니다.
    현용 SQLite 파일과 보조 파일에는 전용 Backup API 경로를 사용한다.
    on_created는 본문 저장 전 빈 후보의 식별을 기록하는 내부 동기 함수다.
    실패하면 본문을 쓰지 않고 후보를 보존한다. DB 기록의 COMMIT까지 끝내야 한다.
    check_source는 같은 원본 핸들에서 복사 전후에 추가로 확인할 조건이 있을 때만 사용한다.
    """
    if not isinstance(expected, FileObservation):
        raise Problem("invalid_file_request", "복사에는 확인한 원본의 파일 식별, 해시와 크기가 필요합니다.", 2)
    if on_created is not None and not callable(on_created):
        raise Problem("invalid_file_request", "후보 생성 기록에는 내부 동기 함수가 필요합니다.", 2)
    check_file_path(source)
    check_file_path(destination)
    try:
        with protected_file(source) as original:
            before, _ = observe_stream(original, source)
            if before != expected:
                raise Problem("file_changed", "복사 원본이 확인한 내용이나 파일과 다릅니다. 새 후보를 만들지 않습니다.", 3)
            if check_source is not None:
                check_source(original, before)
            with candidate_file(destination) as candidate:
                if on_created is not None:
                    created, _ = observe_stream(candidate, destination)
                    on_created(created)
                original.seek(0)
                for block in iter(lambda: original.read(READ_BUFFER_SIZE), b""):
                    if candidate.write(block) != len(block):
                        raise Problem("file_copy_failed", "사본에 본문 전체를 쓰지 못했습니다. 원본과 후보를 보존해 주세요.", 3)
                candidate.flush()
                os.fsync(candidate.fileno())
                after, _ = observe_stream(original, source)
                copied, _ = observe_stream(candidate, destination)
                if after != before or (copied.sha256, copied.size) != (expected.sha256, expected.size):
                    raise Problem("file_changed", "원본 또는 사본의 내용이 복사 기준과 다릅니다. 후보를 사용하지 않습니다.", 3)
                if check_source is not None:
                    check_source(original, after)
            # 닫기 실패나 닫힌 뒤 교체된 파일을 저장 완료로 반환하지 않는다.
            if observe_file(destination) != copied:
                raise Problem("file_changed", "저장한 사본의 식별이나 내용이 달라졌습니다. 후보를 사용하지 않습니다.", 3)
        return copied
    except OSError as error:
        raise Problem("file_copy_failed", "파일 복사 또는 저장 확인에 실패했습니다. 원본과 남은 후보를 보존해 주세요.", 3) from error


@contextmanager
def verified_file(path: Path, *, expected: FileObservation):
    """확인한 읽기 핸들을 유지하며 쓰기와 교체를 막고 진입과 종료 시 관측을 대조한다."""
    if not isinstance(expected, FileObservation):
        raise Problem("invalid_file_request", "보호할 파일의 식별과 본문 관측이 필요합니다.", 2)
    try:
        with protected_file(path) as stream:
            observed, _ = observe_stream(stream, path)
            if observed != expected:
                raise Problem("file_changed", "기록할 파일의 식별이나 내용이 달라졌습니다.", 3)
            yield stream
            if observe_stream(stream, path)[0] != observed:
                raise Problem("file_changed", "기록 저장 중 파일 관측이 달라졌습니다. 실제 상태를 재확인해 주세요.", 3)
    except OSError as error:
        raise Problem("file_verification_failed", "기록할 파일의 보호/확인을 마치지 못했습니다. 실제 파일과 저장 기록을 다시 대조해 주세요.", 3) from error


def place_verified_file(source: Path, destination: Path, *, expected: FileObservation) -> FileObservation:
    """기록한 후보 식별/본문을 같은 보호 수명에서 대조하고 없는 대상에만 배치한다.

    이름 변경과 DB 기록은 하나의 트랜잭션이 아니다. 호출자는 앞선 후보와 실제
    대상의 관측으로 중단을 대조해야 하며 이 함수는 실패 뒤 자동 복원/삭제하지 않는다.
    """
    if not isinstance(expected, FileObservation):
        raise Problem("invalid_file_request", "배치할 후보의 실제 식별과 본문 관측이 필요합니다.", 2)
    if source == destination:
        raise Problem("invalid_file_request", "후보와 배치 대상은 다른 경로여야 합니다.", 2)
    try:
        with protected_file(source, rename=True) as candidate:
            before, _ = observe_stream(candidate, source)
            if before != expected:
                raise Problem("file_changed", "배치할 후보가 확인한 식별이나 내용과 다릅니다.", 3)
            rename_file(candidate, destination, expected=file_state(candidate))
            placed, _ = observe_stream(candidate, destination)
            if not expected.matches_after_rename(placed):
                changed = []
                if placed.file_id != expected.file_id:
                    changed.append("파일 식별")
                if placed.sha256 != expected.sha256:
                    changed.append("본문")
                if placed.size != expected.size:
                    changed.append("크기")
                raise Problem("file_changed",
                              f"배치 후 {', '.join(changed)} 항목이 확인한 후보와 다릅니다. 실제 위치를 대조해 주세요.", 3)
        if observe_file(destination) != placed:
            raise Problem("file_changed", "배치 뒤 파일 관측이 달라졌습니다. 기존 기록과 파일을 보존해 주세요.", 3)
        return placed
    except OSError as error:
        raise Problem("file_place_failed", "배치 또는 저장 확인에 실패했습니다. 실제 후보와 대상 위치를 대조해 주세요.", 3) from error


def _write_and_sync(stream, content):
    stream.seek(0)
    view = memoryview(content)
    offset = 0
    while offset < len(view):
        written = stream.write(view[offset:])
        if type(written) is not int or not 0 < written <= len(view) - offset:
            raise OSError("incomplete file write")
        offset += written
    stream.truncate(len(content))
    stream.flush()
    os.fsync(stream.fileno())


def _restore_linked_write(stream, path, identity, previous, content):
    """처음부터 단일 이름으로 열어 둔 배타 핸들에서 이번 쓰기만 되돌린다."""
    import msvcrt

    api = file_api()
    handle = msvcrt.get_osfhandle(stream.fileno())

    def matches(expected):
        check_handle(api, handle, path, directory=False, single_link=False)
        stream.seek(0)
        return _observed_identity(api, handle) == identity and stream.read(len(expected) + 1) == expected

    with protected_parents(api, path):
        if not matches(content):
            return False
        _write_and_sync(stream, previous)
        return matches(previous)


def write_verified(stream, path, content):
    """같은 핸들로 저장하고 재확인한다. 도중에 생긴 링크는 복원해도 성공이 아니다."""
    original, previous = observe_stream(stream, path, read_content=True)
    try:
        _write_and_sync(stream, content)
        actual, body = observe_stream(stream, path, read_content=True)
    except (OSError, Problem) as error:
        unverified = UnstableFileLink("file_link_unverified", "저장 중 파일의 연결 상태나 직전 본문 복원을 확인하지 못했습니다. "
                                      "현재 파일과 사본을 보존하고 하드 링크와 본문을 비교한 뒤 복구 상태를 확인해 주세요.", 3)
        try:
            linked = os.fstat(stream.fileno()).st_nlink > 1
            restored = linked and _restore_linked_write(stream, path, original.identity, previous, content)
        except (OSError, Problem) as recovery_error:
            raise unverified from recovery_error
        if not linked:
            raise
        if not restored:
            raise unverified from error
        raise UnstableFileLink("file_link_restored", "저장 중 하드 링크가 생겨 이 파일의 직전 본문을 복원하고 중단했습니다. "
                               "연결된 경로를 확인하고 단일 이름으로 정리한 뒤 다시 시도해 주세요.", 3) from error
    if (actual.identity, actual.file_id) != (original.identity, original.file_id) or body != content:
        raise Problem("file_edit_verification_failed", "저장한 파일의 식별 또는 본문이 다릅니다. 복구 기록을 보존합니다.", 3)
    return actual


def _hash_content(stream):
    """본문만 순회해 해시와 실제 읽은 바이트 수를 반환하고 원래 읽기 위치를 복원한다."""
    position = stream.tell()
    try:
        stream.seek(0)
        digest = hashlib.sha256()
        size = 0
        for block in iter(lambda: stream.read(READ_BUFFER_SIZE), b""):
            digest.update(block)
            size += len(block)
        return digest.hexdigest(), size
    finally:
        stream.seek(position)


def rename_handle(handle, parent, name: str) -> int:
    """보호한 부모 핸들 안에서 이름을 변경하고 Windows 오류 번호를 반환한다."""
    api = ctypes.WinDLL("ntdll", use_last_error=True)
    api.NtSetInformationFile.argtypes = [wintypes.HANDLE, ctypes.POINTER(IoStatus),
                                        ctypes.c_void_p, wintypes.ULONG, ctypes.c_int]
    api.NtSetInformationFile.restype = wintypes.LONG
    api.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    api.RtlNtStatusToDosError.restype = wintypes.ULONG
    encoded = name.encode("utf-16-le")
    buffer = ctypes.create_string_buffer(ctypes.sizeof(RenameInformation) + len(encoded))
    info = RenameInformation.from_buffer(buffer)
    info.root = parent
    info.length = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInformation.name.offset, encoded, len(encoded))
    status = IoStatus()
    # CreateFileW의 동기 핸들을 사용한다. 완료되지 않은 상태도 성공으로 바꾸지 않는다.
    result = api.NtSetInformationFile(handle, ctypes.byref(status), buffer, len(buffer), win32.FileRenameInformation)
    if result != win32.STATUS_SUCCESS:
        return api.RtlNtStatusToDosError(result)
    return win32.ERROR_SUCCESS if not status.status else api.RtlNtStatusToDosError(ctypes.c_long(status.status).value)


def rename_file(stream, destination: Path, *, expected: FileState) -> None:
    """계획한 파일을 같은 핸들로 옮기며 목적지의 다른 파일을 덮어쓰지 않는다.

    호출자는 protected_file(..., rename=True) 안에서 승인/소유와 반영 전 기록을
    확인해야 한다. 성공 후 기록 저장과 재개도 호출자의 책임이다. 예외가 발생하면
    이미 이동했을 수 있으므로 실제 두 위치를 대조하며 자동 삭제/복귀하지 않는다.
    """
    check_file_path(destination)
    if not isinstance(expected, FileState):
        raise Problem("invalid_file_request", "이름 변경에는 확인한 파일 식별과 본문 기준이 필요합니다.", 2)
    import msvcrt

    api = file_api()
    with protected_parents(api, destination) as parent:
        handle = msvcrt.get_osfhandle(stream.fileno())
        if handle_path(api, handle) == destination:
            raise Problem("invalid_file_request", "이름 변경의 원본과 목적지가 같습니다.", 2)
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise Problem("file_information_failed", "이름 변경 목적지의 현재 상태를 확인하지 못했습니다.") from error
        else:
            raise Problem("file_destination_exists", "보존/배치할 위치에 이미 파일이 있습니다. 기존 파일을 보존합니다.")
        if file_state(stream) != expected:
            raise Problem("file_changed", "계획 이후 실제 파일 또는 내용이 바뀌었습니다. 이름을 변경하지 않습니다.")
        # 사전 조회 뒤 생긴 다른 파일도 OS의 ReplaceIfExists=0으로 보존한다.
        # 같은 원본을 가리키는 하드 링크가 생긴 경우 Windows는 이름을 합칠 수 있다.
        # 그 경우도 다른 파일의 본문을 덮지는 않으며, 아래에서 실제 대상과 본문을 대조한다.
        error = rename_handle(handle, parent, destination.name)
        if error:
            if error in (win32.ERROR_FILE_EXISTS, win32.ERROR_ALREADY_EXISTS):
                raise Problem("file_destination_exists", "보존/배치할 위치에 이미 파일이 있습니다. 기존 파일을 덮어쓰지 않습니다.")
            if error in (win32.ERROR_SHARING_VIOLATION, win32.ERROR_LOCK_VIOLATION):
                raise Problem("file_busy", "다른 파일 접근과 충돌했습니다. 실제 저장 상태를 확인해 주세요.")
            if error == win32.ERROR_ACCESS_DENIED:
                raise Problem("file_access_denied", "이름 변경이 거부됐습니다. 권한이나 읽기 전용 속성을 임의로 바꾸지 않습니다.")
            if error == win32.ERROR_NOT_SAME_DEVICE:
                raise Problem("unsupported_file_location", "파일 이름 변경에는 같은 볼륨의 위치가 필요합니다. 복사로 대체하지 않습니다.", 5)
            raise Problem("file_rename_failed", f"파일 이름 변경을 확인하지 못했습니다. Windows 오류: {error}.")
        # 보호 도중 추가된 하드 링크는 옛 파일을 가리킨다. 이름 변경은 그 본문을 쓰지 않는다.
        check_handle(api, handle, destination, directory=False, single_link=False)
        if file_state(stream) != expected:
            raise Problem("file_changed", "이름 변경 후 파일 내용/식별을 확인하지 못했습니다. 실제 저장 상태를 대조해 주세요.")
