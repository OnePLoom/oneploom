"""공유 설치 기준과 실제 프로젝트 진입 파일의 대응을 확인한다."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import stat

from ..errors import Problem
from .config import read_json
from .discovery import find_module


@dataclass(frozen=True)
class ProjectEntry:
    module: Path
    script: Path
    observed: tuple


def verify_project_entry(root):
    """실행 대상만 대조한다. 사용자 코드 전체나 배포자 신뢰를 인증하지 않는다."""
    module = find_module(root)
    try:
        paths = [module.path / name for name in
                 ("project.json", "install.json", "cli.py", "lib/oneploom/__init__.py", "lib/oneploom/cli.py")]
        observed = []
        for directory in (root, module.path):
            info = directory.stat()
            observed.append((str(directory.resolve(strict=True)), info.st_dev, info.st_ino))
        for path in paths:
            actual = path.resolve(strict=True)
            info = path.lstat()
            if (not actual.is_relative_to(module.path) or not stat.S_ISREG(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise Problem("invalid_project_entry", "프로젝트 진입 파일과 설치 기준은 해당 설치 영역의 일반 파일이어야 합니다.", 3)
            observed.append((str(actual), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        baseline = read_json(paths[1], "invalid_installation")
        if (not isinstance(baseline, dict) or set(baseline) != {"release", "files"}
                or not isinstance(baseline["release"], str) or not baseline["release"].strip()
                or not isinstance(baseline["files"], dict)):
            raise Problem("invalid_installation", "공유 설치 기준 형식을 확인하지 못했습니다. 기존 자료를 보존하고 공식 설치 상태를 확인해 주세요.", 3)
        digest = baseline["files"].get("cli.py")
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
                or hashlib.sha256(paths[2].read_bytes()).hexdigest() != digest):
            raise Problem("project_entry_changed", "프로젝트 진입 파일이 설치 기준과 다릅니다. 변경 내용을 확인한 뒤 공식 관리 도구로 복구해 주세요. 자동으로 덮어쓰지 않습니다.", 3)
        return ProjectEntry(module.path, paths[2], tuple(observed))
    except (OSError, ValueError, RuntimeError) as error:
        raise Problem("invalid_project_entry", "프로젝트 실행 파일 또는 설치 기준이 없거나 접근할 수 없습니다. 공유 설치 자료를 확인해 주세요.", 3) from error
