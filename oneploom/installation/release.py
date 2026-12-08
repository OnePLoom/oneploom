"""외부 배포 묶음의 선언과 실제 파일을 비교한다. 배포자 인증을 대신하지 않는다."""

from dataclasses import dataclass
from pathlib import Path
import re

from .._version import __version__
from ..errors import Problem
from ..projects.config import parse_json
from ..platforms.windows.files import observe_file, read_observed_file
from ..platforms.windows.paths import windows_path
from .environment import inspect_wheel


@dataclass(frozen=True)
class Release:
    root: Path
    wheel: Path
    wheel_sha256: str
    version: str

    @property
    def options(self):
        return {"wheel_sha256": self.wheel_sha256, "version": self.version}


def load_release(root):
    root = Path(root).absolute()
    try:
        observed, body = read_observed_file(root / "release.json")
        value = parse_json(body.decode("utf-8"))
        if (not isinstance(value, dict) or set(value) != {"format", "version", "wheel", "project", "files"}
                or type(value["format"]) is not int or value["format"] != 1 or value["version"] != __version__
                or not isinstance(value["wheel"], str) or not isinstance(value["project"], str)
                or not isinstance(value["files"], dict)):
            raise ValueError("release format")
        required = {"oneploom.py", "LICENSE", "lib/oneploom/_version.py", value["wheel"], value["project"]}
        if not required <= set(value["files"]):
            raise ValueError("missing release entry")
        if (not value["wheel"].endswith(".whl") or not value["project"].endswith(".zip")
                or len(windows_path(value["wheel"], relative=True).parts) != 1
                or len(windows_path(value["project"], relative=True).parts) != 1):
            raise ValueError("asset name")
        for name, digest in value["files"].items():
            relative = windows_path(name, relative=True)
            if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                    or observe_file(root / relative).sha256 != digest):
                raise ValueError("asset mismatch")
        if observe_file(root / "release.json") != observed:
            raise ValueError("manifest changed")
        wheel = root / value["wheel"]
        inspect_wheel(wheel, sha256=value["files"][value["wheel"]], version=value["version"])
    except (ValueError, TypeError, KeyError, UnicodeError, OSError) as error:
        raise Problem("invalid_release", "배포 자료가 누락됐거나 명세와 다릅니다. 공식 릴리스 ZIP을 새 폴더에 다시 풀고 oneploom.py를 실행해 주세요.", 3) from error
    return Release(root, wheel, value["files"][value["wheel"]], value["version"])
