"""프로젝트에 배치할 실행 코드와 원본 비교 기준을 ZIP으로 묶는다.

프로젝트 설치, 사용자 설정 생성과 공개 릴리스 게시를 수행하지 않는다.
출시 전 작업본도 같은 파일 선택과 압축 검사를 사용한다.
"""

import ast
import hashlib
import json
from pathlib import Path
import stat
import sys
import zipfile


def build_project(source: Path, output: Path) -> Path:
    """제품 소스와 고지만 포함한다. 기존 출력과 연결된 파일은 덮지 않는다."""
    version_file = source / "oneploom/_version.py"
    # 프로젝트 코드를 실행하거나 import해 빌드 메타데이터를 얻지 않는다.
    version = next(ast.literal_eval(node.value) for node in ast.parse(version_file.read_text(encoding="utf-8")).body
                   if isinstance(node, ast.Assign) and any(isinstance(name, ast.Name) and name.id == "__version__" for name in node.targets))
    if not isinstance(version, str) or not version or any(c not in "0123456789.abdevrc+-" for c in version):
        raise ValueError("배포 버전을 확인하지 못했습니다.")
    files = {"cli.py": source / "assets/project/cli.py", "LICENSE": source / "LICENSE"}
    for path in sorted((source / "oneploom").rglob("*")):
        relative = path.relative_to(source / "oneploom")
        if (any(part.startswith(".") or part == "__pycache__" for part in relative.parts)
                or relative.parts[0] == "launcher"):
            continue
        if path.suffix not in (".py", ".sql"):
            continue
        files[f"lib/oneploom/{relative.as_posix()}"] = path
    bodies = {}
    for name, path in files.items():
        for ancestor in (path, *path.parents):
            if ancestor == source:
                break
            info = ancestor.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("배포 입력에 연결된 파일이나 폴더가 있습니다.")
        if not path.is_file():
            raise ValueError("배포 입력은 일반 파일이어야 합니다.")
        bodies[name] = path.read_bytes()
    bodies["install.json"] = (json.dumps({"release": version,
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in sorted(bodies.items())}},
        ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"oneploom-project-{version}.zip"
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as target:
        for name, body in sorted(bodies.items()):
            # ZIP 최소 시각을 사용해 빌드한 기기의 파일 시각을 노출하지 않는다.
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            target.writestr(entry, body)
    return archive


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("사용법: python tools/build_project.py OUTPUT_DIRECTORY")
    try:
        archive = build_project(Path(__file__).resolve().parents[1], Path(sys.argv[1]).resolve())
    except (OSError, ValueError, StopIteration, SyntaxError):
        raise SystemExit("실행 묶음을 만들지 못했습니다. 입력 파일, 출력 위치와 기존 파일 유무를 확인해 주세요.") from None
    print(archive.name)
