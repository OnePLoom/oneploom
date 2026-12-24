"""사용자 설치용 wheel과 외부 관리 도구를 묶는다. 소비 프로젝트 실행본은 만들지 않는다."""

import ast
from email.parser import BytesParser
import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import zipfile


def build_release(source: Path, wheel: Path, output: Path) -> Path:
    """같은 제품 소스의 패키지와 관리 코드를 사용한다. 기존 출력은 덮지 않는다."""
    source = source.absolute()
    files = {"oneploom.py": source / "assets/manager/oneploom.py", "LICENSE": source / "LICENSE"}
    runtime = {}
    for path in sorted((source / "oneploom").rglob("*")):
        relative = path.relative_to(source)
        if (any(part.startswith(".") or part == "__pycache__" for part in relative.parts)
                or not (path.suffix in (".py", ".sql")
                        or path.suffix == ".md" and path.is_relative_to(source / "oneploom/harness/templates")
                        or relative.as_posix() == "oneploom/harness/templates/integration.schema.json")):
            continue
        runtime[relative.as_posix()] = path
    files.update({f"lib/{name}": path for name, path in runtime.items()})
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
    version = next(ast.literal_eval(node.value) for node in ast.parse(bodies["lib/oneploom/_version.py"]).body
                   if isinstance(node, ast.Assign) and any(isinstance(name, ast.Name) and name.id == "__version__" for name in node.targets))
    if (not isinstance(version, str) or not version or any(c not in "0123456789.abdevrc+-" for c in version)
            or wheel.name != f"oneploom-{version}-py3-none-any.whl" or wheel.is_symlink()):
        raise ValueError("현재 버전의 순수 Python 패키지가 필요합니다.")
    wheel_body = wheel.read_bytes()
    # 관리 코드와 실제 설치할 패키지가 다른 실행본으로 갈라지지 않게 대조한다.
    with zipfile.ZipFile(io.BytesIO(wheel_body)) as archive:
        names = archive.namelist()
        info = f"oneploom-{version}.dist-info"
        allowed_metadata = {f"{info}/{name}" for name in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE")}
        if (len(names) != len(set(names)) or set(names) - set(runtime) - allowed_metadata
                or not set(runtime) <= set(names)):
            raise ValueError("패키지의 제품 파일 목록이 소스와 다릅니다.")
        notice = f"{info}/licenses/LICENSE"
        if not bodies["LICENSE"].decode("utf-8").strip() or notice not in names or archive.read(notice) != bodies["LICENSE"]:
            raise ValueError("패키지의 저작권 고지와 허가문이 원본과 다릅니다.")
        metadata = BytesParser().parsebytes(archive.read(f"{info}/METADATA"))
        if metadata["Name"] != "oneploom" or metadata["Version"] != version:
            raise ValueError("패키지 식별이 다릅니다.")
        for name in runtime:
            if archive.read(name) != bodies[f"lib/{name}"]:
                raise ValueError("패키지와 관리 코드의 내용이 다릅니다.")
    bodies[wheel.name] = wheel_body
    bodies["release.json"] = (json.dumps({"format": 1, "version": version, "wheel": wheel.name,
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in sorted(bodies.items())}},
        ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=True)
    result = output / f"oneploom-{version}.zip"
    _write_zip(result, bodies)
    return result


def _write_zip(result, bodies):
    with zipfile.ZipFile(result, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, body in sorted(bodies.items()):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, body)


def build_installer(release):
    """첫 실행 도구도 동일하게 검사한 ZIP에서 가져온다. 설치 명령은 해당 도구의 해시를 고정한다."""
    installer = release.with_name("oneploom-install.pyz")
    block = release.with_name("install.txt")
    modules = ("__init__", "errors", "releases/__init__", "releases/archive",
               "releases/bootstrap", "releases/catalog")
    with zipfile.ZipFile(release) as archive:
        files = {f"oneploom/{name}.py": archive.read(f"lib/oneploom/{name}.py") for name in modules}
        files["LICENSE"] = archive.read("LICENSE")
        version = json.loads(archive.read("release.json"))["version"]
    files["__main__.py"] = b"from oneploom.releases.bootstrap import main\nraise SystemExit(main())\n"
    _write_zip(installer, files)
    digest = hashlib.sha256(installer.read_bytes()).hexdigest()
    url = f"https://github.com/OnePLoom/oneploom/releases/download/v{version}/{installer.name}"
    with block.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(f"""& {{
    $ErrorActionPreference = 'Stop'
    $file = New-TemporaryFile
    try {{
        Invoke-WebRequest -UseBasicParsing -Uri '{url}' -OutFile $file.FullName
        $lock = [IO.File]::OpenRead($file.FullName)
        try {{
            if ((Get-FileHash -InputStream $lock -Algorithm SHA256).Hash -ne '{digest}') {{
                throw 'OnepLoom installer hash mismatch. Check the official release.'
            }}
            py -3 -I -B -X utf8 $file.FullName
        }} finally {{ $lock.Dispose() }}
    }} finally {{ Remove-Item -LiteralPath $file.FullName }}
}}
""")
    return installer, block


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("사용법: python tools/build_release.py WHEEL OUTPUT_DIRECTORY")
    try:
        result = build_release(Path(__file__).resolve().parents[1], Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
        installer, block = build_installer(result)
    except (ValueError, OSError, KeyError, StopIteration, SyntaxError, zipfile.BadZipFile):
        raise SystemExit("배포 묶음을 만들지 못했습니다. 현재 wheel과 새 출력 위치를 확인해 주세요.") from None
    print(result.name, installer.name, block.name, sep="\n")
