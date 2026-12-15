"""검증한 배포 ZIP의 허용된 파일만 새 임시 위치에 풀어 관리 도구를 실행한다."""

from contextlib import contextmanager
import hashlib
import io
import json
import ntpath
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile
import zlib

from ..errors import Problem
from .catalog import download


MAX_FILES = 4096
MAX_EXPANDED = 128 * 1024 * 1024


def _invalid():
    return Problem("invalid_release", "공식 배포 파일의 크기, 내용 또는 구조가 다릅니다. 실행하지 않았습니다. "
                   "공식 릴리스에서 같은 버전의 배포 자료를 다시 확인하세요.", 3)


def _entries(archive, version):
    wheel = f"oneploom-{version}-py3-none-any.whl"
    required = {"oneploom.py", "LICENSE", "release.json", wheel, "lib/oneploom/_version.py"}
    names = set()
    expanded = 0
    for item in archive.infolist():
        name = item.filename
        parts = name.split("/")
        expanded += item.file_size
        if (len(names) >= MAX_FILES or expanded > MAX_EXPANDED or item.orig_filename != name
                or item.external_attr >> 16 != 0o100644 or item.flag_bits & 1
                or item.compress_type != zipfile.ZIP_DEFLATED or name.casefold() in names
                or any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*", part)
                       or part.endswith(".") or ntpath.isreserved(part) for part in parts)
                or name not in required and not (name.startswith("lib/oneploom/")
                                                and name.endswith((".py", ".sql", ".md", ".json")))):
            raise _invalid()
        names.add(name.casefold())
    if not required.issubset(archive.namelist()):
        raise _invalid()
    manifest = json.loads(archive.read("release.json"))
    if (not isinstance(manifest, dict) or set(manifest) != {"format", "version", "wheel", "files"}
            or type(manifest["format"]) is not int or manifest["format"] != 1
            or manifest["version"] != version or manifest["wheel"] != wheel or not isinstance(manifest["files"], dict)
            or set(manifest["files"]) != set(archive.namelist()) - {"release.json"}):
        raise _invalid()
    return manifest["files"]


def unpack(asset, data, root):
    if len(data) != asset.size or hashlib.sha256(data).hexdigest() != asset.sha256:
        raise _invalid()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = _entries(archive, asset.version)
            for name in archive.namelist():
                body = archive.read(name)
                if name != "release.json" and hashlib.sha256(body).hexdigest() != files[name]:
                    raise _invalid()
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(body)
    except (ValueError, KeyError, RuntimeError, RecursionError, zipfile.BadZipFile, EOFError, zlib.error) as error:
        raise _invalid() from error


@contextmanager
def open_manager(asset):
    """한 번 받은 배포본을 계정과 현재 프로젝트의 독립된 관리 요청에서 함께 사용한다."""
    try:
        data = download(asset)
        with tempfile.TemporaryDirectory(prefix="oneploom-") as directory:
            root = Path(directory)
            unpack(asset, data, root)
            python = getattr(sys, "_base_executable", sys.executable)
            def run(*arguments):
                return subprocess.run([python, "-I", "-B", "-X", "utf8", str(root / "oneploom.py"), *arguments],
                                      cwd=root).returncode

            yield run
    except OSError as error:
        raise Problem("release_access", "임시 배포 위치와 Python 실행 권한을 확인하세요. 적용 여부는 같은 명령으로 다시 확인하세요.", 3) from error
