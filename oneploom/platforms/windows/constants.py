"""경로, 파일과 실행 소유에서 사용하는 Windows SDK 정의.

표준 라이브러리의 stat.FILE_ATTRIBUTE_*와 IO_REPARSE_TAG_*는 사용처에서
직접 가져온다. 이 파일은 공개 표준 라이브러리에 없는 SDK 값만 정의하며
Windows DLL을 불러오거나 파일에 접근하지 않는다.

정의의 출처:
https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getdrivetypew
https://learn.microsoft.com/en-us/windows/win32/fileio/file-access-rights-constants
https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew
https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntcreatefile
https://learn.microsoft.com/en-us/windows/win32/api/ntdef/ns-ntdef-_object_attributes
https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/wdm/ne-wdm-_file_information_class
https://learn.microsoft.com/en-us/windows/win32/debug/system-error-codes--0-499-
https://learn.microsoft.com/en-us/windows/win32/api/synchapi/nf-synchapi-waitforsingleobject
https://learn.microsoft.com/en-us/windows/win32/sync/synchronization-object-security-and-access-rights
https://learn.microsoft.com/en-us/windows/win32/api/minwinbase/ne-minwinbase-file_info_by_handle_class
"""

import ctypes

# Knownfolders.h / Shlobj_core.h. 조회 때 폴더를 생성하지 않는다.
# https://learn.microsoft.com/en-us/windows/win32/shell/knownfolderid
# https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/ne-shlobj_core-known_folder_flag
FOLDERID_LocalAppData = "f1b32785-6fba-4fcf-9d55-7b8e7f157091"
FOLDERID_Profile = "5e6c858f-0e22-4760-9afe-ea3317b67173"
FOLDERID_UserProgramFiles = "5cd7aee2-2219-4a67-b85d-6c9ce15660cb"
KF_FLAG_DONT_VERIFY = 0x00004000

# 환경변수 변경 통지. 레지스트리 쓰기 권한과는 별개다.
# https://learn.microsoft.com/en-us/windows/win32/winmsg/wm-settingchange
HWND_BROADCAST = 0xFFFF
WM_SETTINGCHANGE = 0x001A
SMTO_ABORTIFHUNG = 0x0002


# 접근 권한, 공유 모드와 Win32 열기 옵션.
FILE_TRAVERSE = 0x00000020
FILE_READ_ATTRIBUTES = 0x00000080
FILE_WRITE_ATTRIBUTES = 0x00000100
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
DELETE = 0x00010000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
SYNCHRONIZE = 0x00100000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_TYPE_DISK = 1
FILE_NAME_NORMALIZED = 0x0
VOLUME_NAME_DOS = 0x0
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Native API의 생성 옵션과 결과. Win32의 열기 옵션과 값/의미를 혼용하지 않는다.
OBJ_CASE_INSENSITIVE = 0x00000040
OBJ_DONT_REPARSE = 0x00001000
FILE_CREATE = 2
FILE_CREATED = 2
FILE_OPEN_REPARSE_POINT = 0x00200000
FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
FILE_DIRECTORY_FILE = 0x00000001
FILE_NON_DIRECTORY_FILE = 0x00000040
FileRenameInformation = 10  # FILE_INFORMATION_CLASS의 SDK 열거자 이름을 유지한다.
STATUS_SUCCESS = 0

ERROR_SUCCESS = 0
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6
ERROR_NOT_SAME_DEVICE = 17
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_FILE_EXISTS = 80
ERROR_ALREADY_EXISTS = 183

MAX_UNICODE_NAME_BYTES = 0xFFFF - 2  # USHORT 최대 길이에서 UTF-16 종료 문자 2바이트를 뺀다.

# 파일 상태, 접근 제어와 재분석 지점 검사.
FILE_OPENED = 1
FILE_SHARE_DELETE = 0x00000004
DACL_SECURITY_INFORMATION = 0x00000004
FSCTL_SET_REPARSE_POINT = 0x000900A4
FSCTL_DELETE_REPARSE_POINT = 0x000900AC
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_INVALID_NAME = 123

# NTSTATUS는 Win32 오류 코드와 다른 값이다. RtlNtStatusToDosError로 변환한다.
STATUS_ACCESS_DENIED = 0xC0000022
STATUS_SHARING_VIOLATION = 0xC0000043
STATUS_INVALID_PARAMETER = 0xC000000D

# GetDriveTypeW가 반환하는 로컬 드라이브 종류.
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6

# 이름 있는 뮤텍스와 열린 디렉토리의 식별.
MUTEX_MODIFY_STATE = 0x00000001
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF
FileIdInfo = 18  # FILE_INFO_BY_HANDLE_CLASS의 SDK 열거자 이름.

# 새 내부 폴더의 소유자/DACL 조회. 전체 SACL 특권은 요청하지 않는다.
# https://learn.microsoft.com/en-us/windows/win32/secauthz/security-information
# https://learn.microsoft.com/en-us/windows/win32/secauthz/access-rights-for-access-token-objects
READ_CONTROL = 0x00020000
TOKEN_QUERY = 0x0008
TokenUser = 1  # TOKEN_INFORMATION_CLASS.
TokenOwner = 4
# WELL_KNOWN_SID_TYPE. SID 문자열이나 번역된 계정명을 직접 비교하지 않는다.
# https://learn.microsoft.com/en-us/windows/win32/api/winnt/ne-winnt-well_known_sid_type
WinLocalSystemSid = 22
WinBuiltinAdministratorsSid = 26
OWNER_SECURITY_INFORMATION = 0x00000001
SE_FILE_OBJECT = 1  # SE_OBJECT_TYPE.
SDDL_REVISION_1 = 1
ERROR_NO_TOKEN = 1008

# 일반 내부 자료 인계에서 생략하면 안 되는 데이터 스트림과 접근 조건.
# https://learn.microsoft.com/en-us/windows/win32/api/fileapi/ns-fileapi-win32_find_stream_data
# https://learn.microsoft.com/en-us/windows/win32/secauthz/security-information
ERROR_HANDLE_EOF = 38
FindStreamInfoStandard = 0
MAX_PATH = 260
MAX_STREAM_NAME = MAX_PATH + 36
LABEL_SECURITY_INFORMATION = 0x00000010
ATTRIBUTE_SECURITY_INFORMATION = 0x00000020
SCOPE_SECURITY_INFORMATION = 0x00000040

# FILE_INFO_BY_HANDLE_CLASS: DELETE 권한으로 연 객체의 삭제를 핸들 종료 시 적용.
# https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-setfileinformationbyhandle
FileDispositionInfo = 4
