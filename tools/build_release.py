"""검증할 관리 도구, 명령 wheel과 프로젝트 ZIP을 기존 출력 덮어쓰기 없이 묶는다."""

import hashlib
import json
from pathlib import Path
import sys
import zipfile

if __package__:
    from .build_project import build_project
else:
    from build_project import build_project


def build_release(source, wheel, output):
    project = build_project(source, output)
    with zipfile.ZipFile(project) as archive:
        metadata = json.loads(archive.read("install.json"))
        files = {name: archive.read(name) for name in archive.namelist()
                 if name.startswith("lib/") or name == "LICENSE"}
    version = metadata["release"]
    if wheel.name != f"oneploom_launcher-{version}-py3-none-any.whl" or wheel.is_symlink():
        raise ValueError("현재 버전의 순수 Python 명령 wheel이 필요합니다.")
    manager = source / "assets/manager/oneploom.py"
    if manager.is_symlink() or manager.parent.is_symlink():
        raise ValueError("연결된 관리 파일은 포함하지 않습니다.")
    files.update({"oneploom.py": manager.read_bytes(), wheel.name: wheel.read_bytes(), project.name: project.read_bytes()})
    files["release.json"] = (json.dumps({"format": 1, "version": version, "wheel": wheel.name,
        "project": project.name, "files": {name: hashlib.sha256(body).hexdigest() for name, body in sorted(files.items())}},
        ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    result = output / f"oneploom-{version}.zip"
    with zipfile.ZipFile(result, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, body in sorted(files.items()):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, body)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("사용법: python tools/build_release.py WHEEL OUTPUT_DIRECTORY")
    try:
        result = build_release(Path(__file__).resolve().parents[1], Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    except (ValueError, OSError, zipfile.BadZipFile):
        raise SystemExit("배포 묶음을 만들지 못했습니다. 현재 wheel과 새 출력 위치를 확인해 주세요.") from None
    print(result.name)
