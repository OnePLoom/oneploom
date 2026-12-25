"""외부 배포 묶음의 선언과 실제 파일을 비교한다. 배포자 인증을 대신하지 않는다."""

from dataclasses import dataclass
from pathlib import Path
import re

from .._version import __version__
from ..errors import Problem
from ..projects.config import parse_json
from ..platforms.windows.files import observe_file, read_observed_file
from ..platforms.windows.paths import windows_path
from .environment import inspect_wheel, installed_notice


@dataclass(frozen=True)
class Release:
    root: Path
    wheel: Path
    wheel_sha256: str
    version: str

    @property
    def options(self):
        return {"wheel_sha256": self.wheel_sha256, "version": self.version}


def read_notice():
    """여러 프로젝트에서 같은 배포본을 읽을 수 있다. 대상 프로젝트에서는 원문을 찾지 않는다."""
    root = Path(__file__).resolve().parents[2]
    info = root / f"oneploom-{__version__}.dist-info"
    try:
        if root.name.casefold() == "lib" and (root.parent / "release.json").is_file():
            _, manifest = read_observed_file(root.parent / "release.json", read_shared=True)
            expected = parse_json(manifest.decode("utf-8"))["files"]["LICENSE"]
            observed, body = read_observed_file(root.parent / "LICENSE", read_shared=True)
            if observed.sha256 != expected:
                raise ValueError("license mismatch")
        elif root.name.casefold() == "site-packages" or info.is_dir():
            body = installed_notice(info)
        elif (root / "pyproject.toml").is_file():
            _, body = read_observed_file(root / "LICENSE", read_shared=True)
        else:
            raise ValueError("missing distribution")
        if not body.decode("utf-8").strip():
            raise ValueError("empty license")
        return body.replace(b"\r\n", b"\n")
    except (Problem, OSError, KeyError, TypeError, ValueError) as error:
        if isinstance(error, Problem) and error.reason == "file_busy":
            raise
        raise Problem("harness_notice_missing", "OnepLoom 배포본의 LICENSE를 확인할 수 없습니다. "
                      "같은 버전의 공식 ZIP을 다시 확인하거나 command repair로 명령을 복구해 주세요.", 3) from error


def load_release(root):
    root = Path(root).absolute()
    try:
        observed, body = read_observed_file(root / "release.json", read_shared=True)
        value = parse_json(body.decode("utf-8"))
        if (not isinstance(value, dict) or set(value) != {"format", "version", "wheel", "files"}
                or type(value["format"]) is not int or value["format"] != 1 or value["version"] != __version__
                or not isinstance(value["wheel"], str)
                or not isinstance(value["files"], dict)):
            raise ValueError("release format")
        required = {"oneploom.py", "LICENSE", "lib/oneploom/_version.py", value["wheel"]}
        if not required <= set(value["files"]):
            raise ValueError("missing release entry")
        if (not value["wheel"].endswith(".whl")
                or len(windows_path(value["wheel"], relative=True).parts) != 1):
            raise ValueError("asset name")
        for name, digest in value["files"].items():
            relative = windows_path(name, relative=True)
            if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                    or observe_file(root / relative, read_shared=True).sha256 != digest):
                raise ValueError("asset mismatch")
        if observe_file(root / "release.json", read_shared=True) != observed:
            raise ValueError("manifest changed")
        wheel = root / value["wheel"]
        inspect_wheel(wheel, sha256=value["files"][value["wheel"]], version=value["version"],
                      notice_sha256=value["files"]["LICENSE"])
    except (ValueError, TypeError, KeyError, UnicodeError, OSError) as error:
        raise Problem("invalid_release", "배포 자료가 누락됐거나 명세와 다릅니다. 공식 릴리스 ZIP을 새 폴더에 다시 풀고 oneploom.py를 실행해 주세요.", 3) from error
    return Release(root, wheel, value["files"][value["wheel"]], value["version"])
