"""지원 Python의 최종 위치에 로컬 wheel을 설치하고 실행 및 표준 설치 목록을 확인한다."""

import base64
import configparser
import csv
from email.parser import BytesParser
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import venv
import zipfile

from ..errors import Problem
from ..platforms.windows.files import (directory_identity, observe_file, observe_stream, protected_directory,
                                       protected_file, read_observed_file)


def inspect_wheel(path: Path, *, sha256: str, version: str, notice_sha256: str | None = None):
    """배포 명세와 실제 wheel의 해시/패키지를 비교한다. 해시는 배포자 서명이 아니다."""
    observation = observe_file(path, read_shared=True)
    if observation.sha256 != sha256:
        raise Problem("release_changed", "배포 파일이 명세와 다릅니다. 실행하지 말고 공식 릴리스에서 다시 받아 주세요.", 3)
    try:
        with protected_file(path, read_shared=True) as stream, zipfile.ZipFile(stream) as archive:
            names = archive.namelist()
            folded = set()
            for entry in archive.infolist():
                relative = PurePosixPath(entry.filename)
                if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                        or "\\" in entry.filename or ":" in entry.filename
                        or entry.filename.casefold() in folded
                        or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise ValueError("unsupported archive entry")
                folded.add(entry.filename.casefold())
            metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
            if len(metadata) != 1:
                raise ValueError("metadata count")
            info = BytesParser().parsebytes(archive.read(metadata[0]))
            if (info["Name"] != "oneploom" or info["Version"] != version
                    or info.get_all("Requires-Dist")):
                raise ValueError("package identity or dependencies")
            if "oneploom/cli.py" not in names:
                raise ValueError("missing entry")
            notice = archive.read(f"oneploom-{version}.dist-info/licenses/LICENSE")
            if not notice.decode("utf-8").strip() or (notice_sha256 and hashlib.sha256(notice).hexdigest() != notice_sha256):
                raise ValueError("invalid license")
            entry = configparser.ConfigParser(interpolation=None)
            entry.read_string(archive.read(metadata[0].removesuffix("METADATA") + "entry_points.txt").decode("utf-8"))
            if entry.sections() != ["console_scripts"] or dict(entry["console_scripts"]) != {"oneploom": "oneploom.cli:main"}:
                raise ValueError("unexpected command entry")
    except (OSError, ValueError, KeyError, configparser.Error, zipfile.BadZipFile) as error:
        raise Problem("invalid_release", "명령 패키지의 형식이나 버전을 확인하지 못했습니다. 공식 배포 자료를 다시 확인해 주세요.", 3) from error
    if observe_file(path, read_shared=True) != observation:
        raise Problem("release_changed", "검사 도중 배포 파일이 바뀌었습니다. 설치를 시작하지 않습니다.", 3)
    return observation


def prepare_environment(path: Path, wheel: Path, *, expected, version: str, progress=None):
    """호출자가 소유/의도를 기록한 비어 있는 최종 환경에 설치한다. 실패 자료는 보존한다."""
    if sys.version_info < (3, 13) or os.name != "nt":
        raise Problem("unsupported_python", "Windows의 sqlite3를 포함한 Python 3.13 이상으로 관리 도구를 실행해 주세요.", 5)
    # 승인한 패키지를 확인한 때부터 pip가 읽을 때까지 교체와 쓰기를 막는다.
    with protected_directory(path), protected_file(wheel, read_shared=True) as package:
        if any(path.iterdir()):
            raise Problem("environment_not_empty", "새 실행 환경 위치에 자료가 있습니다. 덮어쓰지 않고 보존합니다.", 3)
        observed, _ = observe_stream(package, wheel)
        if observed != expected:
            raise Problem("release_changed", "준비한 배포 파일이 바뀌었습니다. 설치를 시작하지 않습니다.", 3)
        step = "Python 실행 환경 생성"
        try:
            # 지연 로딩한 모듈의 첫 사용이 정리 시 사용자 파일 추가로 보이지 않도록 설치 중 캐시도 준비한다.
            if progress is not None:
                progress.update(step)
            venv.EnvBuilder(with_pip=True, symlinks=False).create(path)
            if progress is not None:
                progress.complete()
            python = path / "Scripts" / "python.exe"
            step = "OnepLoom 패키지 설치"
            if progress is not None:
                progress.update(step)
            subprocess.run(
                [str(python), "-I", "-B", "-X", "utf8", "-m", "pip", "--isolated",
                 "--disable-pip-version-check", "install", "--no-index", "--no-deps", "--compile", str(wheel)],
                cwd=path, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, timeout=300, check=True,
            )
            if progress is not None:
                progress.complete()
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            raise Problem("environment_install_failed",
                          f"{step} 단계에서 중단했습니다. 설치 폴더의 Windows 경로 길이 제한과 쓰기 권한, "
                          "디스크 여유 공간을 확인해 주세요. venv와 pip를 사용할 수 있는 지원 버전의 Python으로 "
                          "같은 관리 명령을 다시 실행해 주세요.", 3) from error
    return inspect_environment(path, version=version, prepare_cache=True, progress=progress)


def _check_record(observed, encoded, size):
    expected = "sha256=" + base64.urlsafe_b64encode(bytes.fromhex(observed.sha256)).rstrip(b"=").decode("ascii")
    if encoded != expected or size != str(observed.size):
        raise Problem("environment_damaged", "설치된 명령 파일이 원래 목록과 다릅니다. command repair로 새 환경을 준비해 주세요.", 3)


def _package_record(stream, info):
    """명령을 재사용할 때와 프로젝트에 고지를 전달할 때 같은 원본 기록을 요구한다."""
    try:
        rows = list(csv.reader(io.StringIO(stream.read().decode("utf-8")), strict=True))
        if any(len(row) != 3 for row in rows):
            raise ValueError("invalid RECORD")
        notice, = ((digest, size) for name, digest, size in rows if name == f"{info.name}/licenses/LICENSE")
        return rows, notice
    except (csv.Error, ValueError) as error:
        raise Problem("environment_damaged", "설치 파일 목록이나 고지 기록을 확인할 수 없습니다. "
                      "공식 관리 도구로 복구해 주세요.", 3) from error


def installed_notice(info: Path):
    """프로젝트에 복사할 한 파일만 설치 당시의 RECORD와 대조한다."""
    with protected_file(info / "RECORD", read_shared=True) as stream:
        _, notice = _package_record(stream, info)
        observed, body = read_observed_file(info / "licenses/LICENSE", read_shared=True)
        _check_record(observed, *notice)
    return body


def reusable_environment(path: Path, *, version: str, identity=None):
    """부재나 손상이 확인된 경우에만 새 환경을 준비한다. 확인할 수 없으면 재개 지점을 지킨다."""
    try:
        if identity is not None and directory_identity(path) != identity:
            return None
        return inspect_environment(path, version=version)
    except Problem as error:
        if error.reason in ("file_not_found", "environment_damaged", "command_verification_failed"):
            return None
        raise


def _check_installed_files(path, info, version, progress):
    site = info.parent
    # 파일을 모두 대조할 때까지 같은 설치 기록을 읽는다. 다른 프로젝트도 고지를 확인할 수 있다.
    with (protected_directory(info),
          protected_file(info / "METADATA", read_shared=True) as metadata,
          protected_file(info / "RECORD", read_shared=True) as record):
        fields = BytesParser().parsebytes(metadata.read())
        if not fields["Name"] or not fields["Version"]:
            raise Problem("environment_damaged", "설치한 패키지의 이름이나 버전 기록이 비어 있습니다.", 3)
        if fields["Name"] != "oneploom" or fields["Version"] != version:
            raise Problem("environment_version_changed", "설치된 명령의 버전이 확인할 배포와 다릅니다. 자동으로 바꾸지 않습니다.", 3)
        rows, _ = _package_record(record, info)
        known = set()
        if progress is not None:
            progress.update("설치 파일 확인", 0, len(rows))
        for name, encoded, size in rows:
            target = Path(os.path.abspath(site / name))
            if not target.is_relative_to(path) or target in known:
                raise Problem("environment_damaged", "설치 파일 목록에 중복되거나 환경 밖인 위치가 있습니다. 기존 파일을 보존해 주세요.", 3)
            known.add(target)
            observed = observe_file(target, read_shared=target.is_relative_to(site))
            if encoded:
                _check_record(observed, encoded, size)
            elif target != info / "RECORD" and target.suffix != ".pyc":
                raise Problem("environment_damaged", "내용을 대조할 수 없는 설치 항목이 있습니다. 기존 환경을 보존해 주세요.", 3)
            if progress is not None:
                progress.update("설치 파일 확인", len(known), len(rows))


def inspect_environment(path: Path, *, version: str, prepare_cache=False, progress=None):
    """설치된 패키지/파일과 해당 exe의 실제 버전/인자 처리를 함께 확인한다."""
    with protected_directory(path):
        site = path / "Lib" / "site-packages"
        with protected_directory(site):
            metadata = list(site.glob("oneploom-*.dist-info"))
            if len(metadata) != 1:
                raise Problem("environment_damaged", "실행 환경의 명령 패키지를 확인하지 못했습니다. 공식 설치기의 command repair로 복구해 주세요.", 3)
            _check_installed_files(path, metadata[0], version, progress)
        if progress is not None:
            progress.complete()
        command = path / "Scripts" / "oneploom.exe"
        observed = observe_file(command)
        environment = dict(os.environ)
        # 미리보기/재조회에서 Python 캐시를 만들지 않는다. 최초 환경 준비만 캐시 생성도 포함한다.
        if not prepare_cache:
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            checks = ((["--version"], 0, version), (["--help"], 0, "usage:"),
                      (["--oneploom-invalid-option"], 2, None))
            if progress is not None:
                progress.update("명령 실행 확인", 0, len(checks))
            for completed, (arguments, expected_code, expected_text) in enumerate(checks, 1):
                result = subprocess.run([str(command), *arguments], cwd=path, env=environment, capture_output=True, encoding="utf-8", errors="strict", timeout=30)
                if result.returncode != expected_code or (expected_text and expected_text not in result.stdout):
                    raise Problem("command_verification_failed", "준비한 명령의 실행 결과가 예상과 다릅니다. 기존 명령을 유지하고 배포/Python을 확인해 주세요.", 3)
                if progress is not None:
                    progress.update("명령 실행 확인", completed, len(checks))
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
            raise Problem("command_verification_failed", "준비한 명령을 실행하지 못했습니다. Python 경로와 보안 프로그램의 차단 여부를 확인해 주세요.", 3) from error
        if observe_file(command) != observed:
            raise Problem("environment_changed", "검사 도중 명령 파일이 바뀌었습니다. 현재 환경을 사용하지 않습니다.", 3)
        if progress is not None:
            progress.complete()
        return observed
