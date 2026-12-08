"""사용자 PATH의 원래 형식/다른 항목을 보존하며 조회, 변경과 재조회를 수행한다."""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import ntpath
import os
import winreg

from ...errors import Problem
from . import constants as win32
from .paths import windows_path


@dataclass(frozen=True)
class UserPath:
    """부재와 빈 문자열, REG_SZ와 REG_EXPAND_SZ를 구분하는 실제 관측."""

    value: str | None
    kind: int | None

    def __post_init__(self):
        if self.value is None and self.kind is None:
            return
        if (not isinstance(self.value, str) or "\x00" in self.value
                or type(self.kind) is not int or self.kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)):
            raise Problem("unsupported_user_path", "사용자 PATH의 문자열 형식을 확인해 주세요. 기존 값은 변경하지 않습니다.", 5)


def read_user_path() -> UserPath:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", access=winreg.KEY_QUERY_VALUE) as key:
            value, kind = winreg.QueryValueEx(key, "Path")
        return UserPath(value, kind)
    except FileNotFoundError:
        return UserPath(None, None)
    except OSError as error:
        raise Problem("path_read_failed", "사용자 PATH를 읽지 못했습니다. 계정의 환경변수 접근 권한을 확인해 주세요.", 3) from error


def _entry(value):
    # 비교에만 확장/정규화를 사용한다. 저장할 다른 항목의 표기는 바꾸지 않는다.
    return ntpath.normcase(ntpath.normpath(winreg.ExpandEnvironmentStrings(value.strip().strip('"'))))


def with_command_path(before: UserPath, entry: str, *, remove=False, added=False):
    """추가/해제할 값과 이 등록 계보의 소유를 반환한다. 실제 쓰기는 하지 않는다."""
    windows_path(entry, absolute=True)
    if ";" in entry or "%" in entry:
        raise Problem("unsupported_command_location", "사용자 프로그램 경로의 세미콜론/퍼센트 문자는 PATH에 안전하게 등록할 수 없습니다. 명시 경로 실행을 사용해 주세요.", 5)
    parts = before.value.split(";") if before.value is not None else []
    matches = [i for i, part in enumerate(parts) if part and _entry(part) == _entry(entry)]
    if not remove:
        if matches:
            return before, added
        value = (before.value + ("" if before.value.endswith(";") else ";")) if before.value else ""
        return UserPath(value + entry, before.kind if before.kind is not None else winreg.REG_EXPAND_SZ), True
    if not added or not matches:
        return before, added
    if len(matches) != 1 or parts[matches[0]] != entry:
        raise Problem("path_changed", "등록한 PATH 항목이 편집되거나 중복됐습니다. 현재 환경변수에서 해당 항목을 확인한 뒤 다시 제거해 주세요.", 3)
    del parts[matches[0]]
    # 과거 PATH 전체를 복원하지 않는다. 지금 남아 있는 다른 항목/순서를 보존한다.
    return UserPath(";".join(parts), before.kind), added


def write_user_path(before: UserPath, after: UserPath):
    """직전 값이 같을 때만 쓰고 즉시 재조회한다. 외부 쓰기와의 원자적 CAS는 아니다."""
    if read_user_path() != before:
        raise Problem("path_changed", "준비 뒤 사용자 PATH가 바뀌었습니다. 기존 값을 보존하고 계획을 다시 확인해 주세요.", 3)
    if before == after:
        return
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", access=winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            # 키를 여는 동안 달라진 값도 덮지 않는다.
            try:
                current = UserPath(*winreg.QueryValueEx(key, "Path"))
            except FileNotFoundError:
                current = UserPath(None, None)
            if current != before:
                raise Problem("path_changed", "저장 직전 사용자 PATH가 바뀌었습니다. 다시 확인해 주세요.", 3)
            if after.value is None:
                winreg.DeleteValue(key, "Path")
            else:
                winreg.SetValueEx(key, "Path", 0, after.kind, after.value)
            winreg.FlushKey(key)
    except OSError as error:
        raise Problem("path_write_failed", "사용자 PATH 저장을 확인하지 못했습니다. 같은 관리 명령으로 실제 값을 대조해 주세요.", 3) from error
    if read_user_path() != after:
        raise Problem("path_changed", "저장 뒤 PATH가 준비한 값과 다릅니다. 이전 전체 값으로 덮지 않고 현재 값을 보존합니다.", 3)


def notify_environment() -> bool:
    """저장 뒤 새 환경을 알린다. 응답 없는 창 때문에 설치가 무기한 기다리지 않는다."""
    user = ctypes.WinDLL("user32", use_last_error=True)
    send = user.SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR,
                     wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = wintypes.LPARAM
    result = ctypes.c_size_t()
    # 제품 실행 제한이 아니라 설정 알림의 대기 상한이다. 실패해도 이미 저장한 PATH를 되돌리지 않는다.
    return bool(send(win32.HWND_BROADCAST, win32.WM_SETTINGCHANGE, 0, "Environment",
                     win32.SMTO_ABORTIFHUNG, 5000, ctypes.byref(result)))


def check_command_conflicts(command, user_path):
    """현재 사용자/시스템 PATH의 다른 명령을 가리지 않는다. 셸 별칭은 해당 셸에서 확인한다."""
    from pathlib import Path

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment") as key:
            machine, kind = winreg.QueryValueEx(key, "Path")
            machine = UserPath(machine, kind).value
    except FileNotFoundError:
        machine = ""
    except OSError as error:
        raise Problem("path_read_failed", "시스템 PATH의 명령 충돌을 확인하지 못했습니다. 환경변수 읽기 권한을 확인해 주세요.", 3) from error
    for part in ((machine or "") + ";" + (user_path.value or "")).split(";"):
        if not part.strip():
            continue
        directory = Path(winreg.ExpandEnvironmentStrings(part.strip().strip('"')))
        if not directory.is_absolute():
            continue  # 현재 작업 위치에 따른 검색은 새 셸에서 별도로 안내한다.
        suffixes = {".exe", ".com", ".cmd", ".bat", ".ps1"}
        suffixes.update(s.lower() for s in os.environ.get("PATHEXT", "").split(";")
                        if s.startswith(".") and s[1:].isalnum())
        for suffix in suffixes:
            candidate = directory / ("oneploom" + suffix)
            if candidate != command and candidate.exists():
                raise Problem("command_conflict", "PATH에 다른 oneploom 명령이 있습니다. 해당 셸에서 명령 위치를 확인해 충돌을 해소한 뒤 다시 설치해 주세요. 기존 명령은 변경하지 않습니다.", 3)
