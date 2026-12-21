"""일반 개발에서 선택한 코드 경로의 Git 변경을 읽는다. 파일 본문과 커밋 메시지는 반환하지 않는다."""

from dataclasses import dataclass
from hashlib import sha256
import re

from ..errors import Problem
from ..platforms.windows.files import observe_file
from ..platforms.windows.paths import windows_path
from ..projects.git import GitQuery, pathspec_groups
from ..projects.privacy import private_source_reason


@dataclass(frozen=True)
class WorkingChanges:
    head: str | None
    branch: str
    pending_hash: str
    staged: list[str]
    unstaged: list[str]
    untracked: list[str]


def _invalid():
    return Problem("document_changes_unavailable",
                   "변경 범위를 정확히 읽지 못했습니다. Git 상태와 충돌, 파일 접근을 확인하고 다시 대조하세요.", 3)


def code_paths(root, wiki, values, files):
    paths = set()
    try:
        for group, file_only in ((values, False), (files, True)):
            for value in group:
                relative = windows_path(value, relative=True)
                path = root / relative
                folder = value.endswith(("/", "\\"))
                if (".." in relative.parts or private_source_reason(relative) or path.is_relative_to(wiki)
                        or path.resolve(strict=False) != path or (file_only and folder)):
                    raise ValueError
                # 이름이 같아도 폴더를 검토한 기록과 파일 하나를 검토한 기록은 다르다.
                directory = not file_only and (folder or path.is_dir())
                paths.add(relative.as_posix() + ("/" if directory else ""))
    except (TypeError, ValueError, OSError, RuntimeError) as error:
        raise Problem("invalid_document_scope",
                      "프로젝트 안의 코드 파일이나 폴더를 상대 경로로 지정하세요. WIKI와 비공개 경로는 제외합니다.", 2) from error
    return sorted(paths)


def _read_names(raw):
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise _invalid()
    try:
        return raw[:-1].decode("utf-8").split("\0")
    except UnicodeError as error:
        raise _invalid() from error


class ReviewChanges:
    def __init__(self, root, wiki, paths):
        self.root = root
        self.wiki = wiki
        self.paths = paths
        self.git = GitQuery(root)

    def _visible(self, names, *, check_paths=False):
        # 과거에 추적했어도 지금은 비공개인 파일과 내부 WIKI를 코드 변경에 섞지 않는다.
        visible = set()
        try:
            for name in names:
                relative = windows_path(name, relative=True)
                if ".." in relative.parts:
                    raise ValueError
                if not private_source_reason(relative) and not (self.root / relative).is_relative_to(self.wiki):
                    visible.add(name)
        except ValueError as error:
            raise _invalid() from error
        candidates = visible.union(self.paths) if check_paths else visible
        if candidates:
            data = b"".join(name.encode("utf-8") + b"\0" for name in candidates)
            ignored = self.git.run("check-ignore", "--no-index", "-z", "--stdin", input=data, allowed=(0, 1))
            if ignored.stderr:
                raise _invalid()
            excluded = set(_read_names(ignored.stdout))
            if check_paths and not excluded.isdisjoint(self.paths):
                raise Problem("invalid_document_scope", "Git 제외 규칙에 해당하는 코드 경로는 대조할 수 없습니다.", 2)
            visible.difference_update(excluded)
        return sorted(visible)

    def _selected(self, *arguments):
        for group in pathspec_groups(self.paths):
            result = self.git.run(*arguments, "--", *group)
            if result.stderr:
                raise _invalid()
            yield from _read_names(result.stdout)

    def working(self):
        oid = branch = None
        entries = {}
        for line in self._selected("status", "--porcelain=v2", "-z", "--branch", "--no-ahead-behind",
                                   "--no-renames", "--untracked-files=all"):
            if line.startswith("# branch.oid "):
                value = line.removeprefix("# branch.oid ")
                if oid is not None and oid != value:
                    raise _invalid()
                oid = value
            elif line.startswith("# branch.head "):
                value = line.removeprefix("# branch.head ")
                if branch is not None and branch != value:
                    raise _invalid()
                branch = value
            elif line.startswith("# "):
                continue
            elif line.startswith("? "):
                entries[line[2:]] = ("??", "?")
            elif line.startswith("1 "):
                # v2 일반 항목의 마지막 필드만 공백을 포함할 수 있다.
                fields = line.split(" ", 8)
                if len(fields) != 9 or len(fields[1]) != 2 or fields[2] != "N...":
                    raise _invalid()
                entries[fields[-1]] = (fields[1], " ".join(fields[:-1]))
            else:
                # 충돌이나 지원하지 않는 형식으로 확인 범위를 축소하지 않는다.
                raise _invalid()
        if not branch or not oid or oid != "(initial)" and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid):
            raise _invalid()

        staged, unstaged, untracked = [], [], []
        pending = sha256()
        for name in self._visible(entries, check_paths=True):
            (index, work), metadata = entries[name]
            if index == "?":
                untracked.append(name)
            else:
                if index != ".":
                    staged.append(name)
                if work != ".":
                    unstaged.append(name)
            pending.update(f"{metadata}\0{name}\0".encode())
            # Git의 상태 문자만으로는 이미 수정한 파일을 다시 편집했는지 알 수 없다.
            if work not in (".", "D"):
                pending.update(observe_file(self.root / name).sha256.encode())
        return WorkingChanges(None if oid == "(initial)" else oid, branch, pending.hexdigest(),
                              staged, unstaged, untracked)

    def committed(self, before, after):
        """두 기준 사이에 남은 차이만 찾는다. 이력이 갈라졌다면 비교할 수 없음을 반환한다."""
        if before == after:
            return []
        if not before or not after or self.git.run(
                "merge-base", "--is-ancestor", before, after, allowed=(0, 1, 128)).returncode:
            return None
        return self._visible(self._selected("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                                            "--name-only", "-z", before, after))
