"""Windows 파일의 보호 읽기와 덮어쓰기 없는 이름 변경. 작업 기록과 복구는 호출자가 맡는다."""

from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat

from .project import Problem, check_local_path, windows_path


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


class RenameInformation(ctypes.Structure):
    """FILE_RENAME_INFORMATION의 앞부분. 이름은 UTF-16 길이에 맞게 별도로 할당한다."""

    _fields_ = [("flags", wintypes.DWORD), ("root", wintypes.HANDLE),
                ("length", wintypes.DWORD), ("name", wintypes.WCHAR * 1)]


class IoStatus(ctypes.Structure):
    """IO_STATUS_BLOCK의 포인터 크기 union과 결과 정보."""

    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


@dataclass(frozen=True)
class FileState:
    """계획한 실제 파일과 본문을 대조할 값. 프로젝트 소유나 승인의 증명은 아니다."""

    device: int
    inode: int
    sha256: str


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
    api.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                           wintypes.DWORD, wintypes.DWORD]
    api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    api.GetFileType.argtypes = [wintypes.HANDLE]
    api.GetFileType.restype = wintypes.DWORD
    return api


def close_handle(api, handle):
    if not api.CloseHandle(handle):
        raise Problem("file_close_failed", "파일 보호 핸들을 반환하지 못했습니다. 실제 파일 상태를 확인해 주세요.")


def open_existing(api, path, *, directory, rename=False):
    """재분석 지점을 따라가지 않고 기존 대상만 연다. 부모의 삭제 공유는 허용하지 않는다."""
    # 접근 0이나 READ_ATTRIBUTES만으로는 빈 폴더의 이름 변경이 막히지 않았다.
    access = 0x20 if directory else 0x80000000  # FILE_TRAVERSE / GENERIC_READ
    if rename and not directory:
        access |= 0x00010000  # DELETE: 이름 변경 권한. 본문 쓰기 권한은 추가하지 않는다.
    # 자식 이름 변경에도 부모의 쓰기 공유가 필요하다. 부모 자체의 이름 변경은 DELETE 공유로 제한한다.
    share = 3 if directory else 0  # FILE_SHARE_READ | FILE_SHARE_WRITE / 배타적 파일 접근
    # BACKUP_SEMANTICS로 실제 디렉토리도 열어 종류를 구분한다. 별도 권한 활성화는 하지 않는다.
    flags = 0x00200000 | 0x02000000  # OPEN_REPARSE_POINT / BACKUP_SEMANTICS
    handle = api.CreateFileW(str(path), access, share, None, 3, flags, None)  # OPEN_EXISTING
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error in (2, 3):
            raise Problem("file_not_found", "보호할 기존 파일 또는 부모 폴더가 없습니다. 새로 생성하지 않습니다.", 3)
        if error in (32, 33):
            raise Problem("file_busy", "다른 접근과 충돌해 파일을 보호할 수 없습니다. 사용 중인 작업을 확인해 주세요.")
        if error == 5:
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
            or api.GetFileType(handle) != 1):  # FILE_TYPE_DISK
        raise Problem("unsupported_file", "재분석 지점, 하드 링크 또는 지원하지 않는 파일 종류입니다.", 5)
    if handle_path(api, handle) != path:
        raise Problem("file_path_changed", "열린 파일의 실제 경로가 요청한 경로와 다릅니다. 별칭이나 교체 여부를 확인해 주세요.")


def handle_path(api, handle) -> Path:
    """열린 핸들이 가리키는 현재 경로를 누락 없이 읽는다."""
    length = api.GetFinalPathNameByHandleW(handle, None, 0, 0)
    if not length:
        raise Problem("file_information_failed", "열린 파일의 실제 경로를 확인하지 못했습니다.")
    buffer = ctypes.create_unicode_buffer(length)
    received = api.GetFinalPathNameByHandleW(handle, buffer, length, 0)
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
def protected_parents(api, path):
    """대상의 부모를 루트부터 보호하고 실패한 경우에도 확보한 핸들을 반환한다."""
    with ExitStack() as parents:
        # 루트부터 각 부모를 잡는다. 최종 파일만 잡으면 상위 폴더 교체가 남을 수 있다.
        for parent in reversed(path.parents):
            handle = open_existing(api, parent, directory=True)
            parents.callback(close_handle, api, handle)
            check_handle(api, handle, parent, directory=True)
        yield handle


@contextmanager
def protected_file(path: Path, *, rename=False):
    """기존 파일을 보호하며 읽는다. rename=True일 때만 같은 핸들의 이름 변경을 허용한다.

    본문 쓰기 권한은 어느 경우에도 없다. 보호 중에도 하드 링크 등 메타데이터는
    바뀔 수 있으므로 승인, 실행 소유와 반영 기록은 호출자가 확인해야 한다.
    본문에서 AI/사용자 응답을 기다리거나 DB/사본을 자동 생성하지 않는다.
    """
    check_file_path(path)
    if type(rename) is not bool:
        raise Problem("invalid_file_request", "파일 이름 변경 허용 여부가 올바르지 않습니다.", 2)
    import msvcrt

    api = file_api()
    with protected_parents(api, path):

        handle = open_existing(api, path, directory=False, rename=rename)
        descriptor = None
        stream = None
        try:
            check_handle(api, handle, path, directory=False)
            flags = os.O_BINARY | os.O_NOINHERIT | os.O_RDONLY
            descriptor = msvcrt.open_osfhandle(handle, flags)
            handle = None  # 이제 descriptor가 핸들의 수명을 소유한다.
            stream = os.fdopen(descriptor, "rb", buffering=0)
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


def file_state(stream) -> FileState:
    """보호한 스트림에서 실제 파일 식별과 전체 본문 해시를 읽고 원래 읽기 위치로 돌아온다."""
    position = stream.tell()
    try:
        info = os.fstat(stream.fileno())
        stream.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(131072), b""):
            digest.update(block)
        return FileState(info.st_dev, info.st_ino, digest.hexdigest())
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
    result = api.NtSetInformationFile(handle, ctypes.byref(status), buffer, len(buffer), 10)
    if result != 0:
        return api.RtlNtStatusToDosError(result)
    return 0 if not status.status else api.RtlNtStatusToDosError(ctypes.c_long(status.status).value)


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
            if error in (80, 183):
                raise Problem("file_destination_exists", "보존/배치할 위치에 이미 파일이 있습니다. 기존 파일을 덮어쓰지 않습니다.")
            if error in (32, 33):
                raise Problem("file_busy", "다른 파일 접근과 충돌했습니다. 실제 저장 상태를 확인해 주세요.")
            if error == 5:
                raise Problem("file_access_denied", "이름 변경이 거부됐습니다. 권한이나 읽기 전용 속성을 임의로 바꾸지 않습니다.")
            if error == 17:
                raise Problem("unsupported_file_location", "파일 이름 변경에는 같은 볼륨의 위치가 필요합니다. 복사로 대체하지 않습니다.", 5)
            raise Problem("file_rename_failed", f"파일 이름 변경을 확인하지 못했습니다. Windows 오류: {error}.")
        # 보호 도중 추가된 하드 링크는 옛 파일을 가리킨다. 이름 변경은 그 본문을 쓰지 않는다.
        check_handle(api, handle, destination, directory=False, single_link=False)
        if file_state(stream) != expected:
            raise Problem("file_changed", "이름 변경 후 파일 내용/식별을 확인하지 못했습니다. 실제 저장 상태를 대조해 주세요.")
