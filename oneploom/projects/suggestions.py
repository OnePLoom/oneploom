"""첫 연결에서만 프로젝트 안내와 바로 아래 문서 폴더를 확인한다."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from ..errors import Problem
from ..platforms.windows.files import protected_file, protected_root
from ..platforms.windows.paths import catalog_path, windows_path
from .catalog import read_catalog
from .folders import require_new_copy


_GUIDES = ("README.md", "AGENTS.md", "AGENTS.override.md")
_FOLDERS = {"docs", "wiki", "documentation", "문서", "위키"}
_MARKERS = ("REQUIREMENTS.md", "map.json")
_GUIDE_LIMIT = 64 * 1024
_LINK = re.compile(r"\[([^\[\]\n]*)\]\(([^()\n]*)\)")
# 한글 조사가 붙어도 영문 WIKI의 경계는 유지한다.
_WIKI = re.compile(r"\bwiki\b|위키", re.I | re.ASCII)
_EXTERNAL = re.compile(r"외부|별도|external|https?://|\.\.[\\/]|[a-z]:[\\/]", re.I)


@dataclass(frozen=True)
class WikiChoice:
    message: str
    suggested: Path | None = None
    candidates: tuple[Path, ...] = ()
    create: bool = False
    connected: bool = False


def _guide_folders(root):
    """본문을 명령으로 해석하거나 링크의 목적지를 열지 않는다."""
    names = set()
    uncertain = False
    for name in _GUIDES:
        guide = root / name
        try:
            guide.lstat()
        except FileNotFoundError:
            continue
        with protected_file(guide, read_shared=True) as stream:
            content = stream.read(_GUIDE_LIMIT + 1)
        if len(content) > _GUIDE_LIMIT:
            uncertain = True
            continue
        for line in content.decode("utf-8-sig").splitlines():
            linked_folder = False
            for label, link in _LINK.findall(line):
                # 공백과 꺾쇠를 주소와 따로 처리해 닫히지 않은 링크를 반복 탐색하지 않는다.
                link = link.strip()
                if link.startswith("<") and link.endswith(">"):
                    link = link[1:-1]
                target = link.split("#")[0].strip()
                if not (_WIKI.search(label + " " + target) or target.lower().endswith(".md")
                        or label.casefold() in _FOLDERS):
                    continue
                try:
                    path = windows_path(target, relative=True)
                except ValueError:
                    uncertain = True
                    continue
                if ".." in path.parts:
                    uncertain = True
                elif path.parts[0].startswith(".") or (len(path.parts) == 1 and path.suffix):
                    if _WIKI.search(label):
                        uncertain = True
                elif len(path.parts) > 2 and path.parts[0].casefold() not in _FOLDERS:
                    uncertain = True
                else:
                    names.add(path.parts[0].casefold())
                    linked_folder = True
            if _WIKI.search(line):
                # 본문에서 WIKI를 안내하면 어느 링크가 대상인지 단정하지 않는다.
                # WIKI가 링크 안에만 있으면 화면에 보이는 설명을 남기고 다른 주소는 제외한다.
                prose = _LINK.sub(" ", line)
                hints = line if _WIKI.search(prose) else _LINK.sub(r"\1", line)
                if _EXTERNAL.search(hints) or (name == "README.md" and not linked_folder):
                    uncertain = True
    return names, uncertain


def _regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _has_markdown(path):
    with os.scandir(path) as entries:
        return any(item.name.casefold().endswith(".md") and _regular(Path(item.path)) for item in entries)


def _inspect(root):
    names, uncertain = _guide_folders(root)
    candidates = []
    confirmed = set()
    if any(_regular(root / marker) for marker in _MARKERS):
        uncertain = True
    with os.scandir(root) as entries:
        for entry in entries:
            name = entry.name.casefold()
            if name.startswith("."):
                continue
            path = Path(entry.path)
            expected = name in names or name in _FOLDERS
            if not entry.is_dir(follow_symlinks=False) or path.is_junction():
                if expected:
                    uncertain = True
                continue
            # 넓은 소스 트리나 다른 사본으로 내려가지 않고 직계 폴더의 문서 표식만 확인한다.
            with protected_root(path):
                marked = any(_regular(path / marker) for marker in _MARKERS)
                if not (marked or expected):
                    continue
                candidates.append(path)
                if marked or _has_markdown(path):
                    confirmed.add(path)
                names.discard(name)
    if not uncertain and not names:
        if not candidates:
            return WikiChoice("팀 문서 위치를 찾지 못했습니다. ./docs를 선택하면 승인 후 빈 폴더를 만듭니다. "
                              "이곳의 문서는 프로젝트 Git에 포함될 수 있습니다.", root / "docs", create=True)
        if len(candidates) == 1 and confirmed:
            return WikiChoice("기존 문서가 있는 폴더입니다. 이곳의 문서는 프로젝트 Git에 포함될 수 있습니다.",
                              candidates[0])
    return WikiChoice("기존 WIKI 위치를 한 곳으로 정할 수 없습니다. 외부 WIKI를 쓴다면 그 경로를 입력해 주세요.",
                      candidates=tuple(sorted(candidates)))


def first_wiki(root, *, project_only=False):
    try:
        with protected_root(root):
            require_new_copy(root)
            if not project_only and any(Path(value) == root for value in read_catalog(catalog_path())):
                return WikiChoice("이 위치가 등록 목록에 있지만 연결 기록을 찾지 못했습니다. "
                                  "기존 작업 사본인지 확인하고 유실된 기록이 있다면 먼저 복구해 주세요.")
            return _inspect(root)
    except (OSError, Problem, UnicodeError):
        return WikiChoice("기존 문서나 로컬 기록을 모두 확인하지 못했습니다. 기록 유실 여부와 WIKI 위치를 먼저 확인해 주세요.")
