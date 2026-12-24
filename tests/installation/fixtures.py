"""제품 실행 코드를 바꾸지 않고 시험 프로세스의 HKCU와 알려진 폴더를 격리한다."""

import base64
from contextlib import contextmanager, ExitStack
import csv
import ctypes
from ctypes import wintypes
import hashlib
import io
from pathlib import Path
import tempfile
from unittest.mock import patch
import uuid
import winreg
import zipfile

from oneploom._version import __version__


@contextmanager
def isolated_locations(data, programs):
    with ExitStack() as stack:
        for target, value in (("oneploom.installation.registration.user_program_files", programs),
                              ("oneploom.installation.planning.local_app_data", data),
                              ("oneploom.installation.maintenance.local_app_data", data),
                              ("oneploom.installation.execution.local_app_data", data)):
            stack.enter_context(patch(target, return_value=value))
        yield


@contextmanager
def redirected_registry(key):
    # 이 API는 호출 프로세스에만 적용된다. 자식 검사에서도 명시적으로 설정한다.
    api = ctypes.WinDLL("advapi32", use_last_error=True).RegOverridePredefKey
    api.argtypes = [wintypes.HKEY, wintypes.HKEY]
    api.restype = wintypes.LONG
    result = api(int(winreg.HKEY_CURRENT_USER), int(key))
    if result:
        raise OSError(result, "test registry isolation failed")
    try:
        yield
    finally:
        result = api(int(winreg.HKEY_CURRENT_USER), None)
        if result:
            raise OSError(result, "test registry isolation reset failed")


class RegistrationFixture:
    estimated_test_ms = 22_500

    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory(prefix="oneploom-command-")
        self.addCleanup(temp.cleanup)
        self.area = Path(temp.name).resolve()
        self.data = self.area / "Data"
        self.programs = self.area / "Programs"
        self.data.mkdir()
        self.programs.mkdir()
        self.root = self.programs / "OnepLoom"
        self.wheel = make_wheel(self.area)
        self.options = {"wheel_sha256": hashlib.sha256(self.wheel.read_bytes()).hexdigest(), "version": __version__}
        self.enterContext(isolated_locations(self.data, self.programs))
        self.registry_name = "Software\\OnepLoom\\Tests\\" + uuid.uuid4().hex
        self.original_path = self._actual_path()
        self.key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self.registry_name, access=winreg.KEY_ALL_ACCESS)
        self.addCleanup(self._restore_registry)
        self.enterContext(redirected_registry(self.key))
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", access=winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, r"%SystemRoot%\System32;C:\OtherTools")

    @staticmethod
    def _actual_path():
        from oneploom.platforms.windows.environment import read_user_path
        return read_user_path()

    def _restore_registry(self):
        self.assertEqual(self._actual_path(), self.original_path)
        try:
            winreg.DeleteKey(self.key, "Environment")
        except FileNotFoundError:
            pass
        self.key.Close()
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, self.registry_name)


def make_wheel(directory, *, version=__version__):
    """순수 Python wheel 표준 시험 자료다. 실제 Hatch 빌드는 별도 배포 검사에서 확인한다."""
    source = Path(__file__).resolve().parents[2]
    files = {path.relative_to(source).as_posix(): path.read_bytes()
             for path in (source / "oneploom").rglob("*")
             if path.is_file() and (path.suffix in (".py", ".sql")
                                   or path.suffix == ".md" and path.is_relative_to(source / "oneploom/harness/templates")
                                   or path == source / "oneploom/harness/templates/integration.schema.json")
             and not any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(source).parts)}
    if version != __version__:
        files["oneploom/_version.py"] = f'__version__ = "{version}"\n'.encode()
    info = f"oneploom-{version}.dist-info"
    files[f"{info}/licenses/LICENSE"] = (source / "LICENSE").read_bytes()
    files[f"{info}/METADATA"] = f"Metadata-Version: 2.3\nName: oneploom\nVersion: {version}\nRequires-Python: >=3.13\n\n".encode()
    files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: oneploom-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[f"{info}/entry_points.txt"] = b"[console_scripts]\noneploom = oneploom.cli:main\n"
    rows = io.StringIO(newline="")
    writer = csv.writer(rows)
    for name, body in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode()
        writer.writerow((name, "sha256=" + digest, len(body)))
    writer.writerow((f"{info}/RECORD", "", ""))
    files[f"{info}/RECORD"] = rows.getvalue().encode()
    output = directory / f"oneploom-{version}-py3-none-any.whl"
    with zipfile.ZipFile(output, "x") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return output
