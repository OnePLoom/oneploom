"""WIKI 복원 전에 선택한 범위와 제외 자료의 목록을 만든다. 본문을 AI에 전달하지 않는다."""

from dataclasses import dataclass, replace
from enum import StrEnum
import hashlib
import os
import re
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from ..errors import Problem
from ..platforms.windows.files import directory_identity, protected_directory
from ..platforms.windows.paths import windows_path
from ..projects.git import GitQuery


class SourceStatus(StrEnum):
    AVAILABLE = "available"
    EXCLUDED = "excluded"
    MISSING = "missing"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class SourceEntry:
    root: str
    path: str
    status: SourceStatus
    reason: str | None
    size: int | None
    explicit: bool = False
    tracked: bool | None = None
    uncommitted: bool = False


@dataclass(frozen=True)
class SourceInventory:
    project_identity: str
    wiki_identity: str
    includes: tuple[str, ...]
    excludes: tuple[str, ...]
    head: str | None
    git_status_sha256: str
    entries: tuple[SourceEntry, ...]
    wiki_excludes: tuple[str, ...] = ()


_PRIVATE_NAMES = frozenset({".git", ".oneploom", ".aws", ".ssh", ".gnupg", "secrets", ".secrets"})
_SECRET_NAMES = frozenset({"credentials", "credentials.json", "auth.json", "id_rsa", "id_ed25519",
                           ".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials", "id_ecdsa", "id_dsa"})
_SECRET_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")


# 프로필 이름의 순서와 무관하게 비밀 설정 원본은 본문을 열기 전에 제외한다.
_SECRET_CONFIG = re.compile(r"(?:^|[-_.])(?:secrets?|credentials?)(?:[-_.]|$)")
_CONFIG_SUFFIXES = frozenset({".yml", ".yaml", ".properties", ".toml", ".json", ".jsonc", ".ini",
                              ".cfg", ".conf", ".config", ".xml", ".env"})


def _path(value, root, cwd, *, existing, wiki=None):
    try:
        windows_path(value)
        # 먼저 입력한 이름을 검사한다. resolve로 시작하면 제외한 정션을 대상 폴더로 바꿔 버린다.
        path = Path(os.path.abspath(cwd / value))
        if not path.is_relative_to(root) and not (wiki and path.is_relative_to(wiki)):
            raise ValueError("outside project")
        if path not in (root, wiki):
            try:
                with protected_directory(path.parent):
                    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        raise ValueError("linked path")
                    if path.resolve(strict=True) != path:
                        raise ValueError("ambiguous path")
            except (FileNotFoundError, Problem) as error:
                # lstat은 파일 부재를, 부모를 보호하는 Windows 계층은 폴더 부재를 알린다.
                if existing or (isinstance(error, Problem) and error.reason != "file_not_found"):
                    raise
        return path
    except (ValueError, OSError, RuntimeError, Problem) as error:
        raise Problem("invalid_source_scope", "현재 프로젝트 안의 실제 파일이나 폴더를 선택하세요. "
                      "링크와 정션은 사용할 수 없습니다. 제외 경로는 프로젝트나 연결된 WIKI 안에 지정하세요.", 3) from error


def _minimal(paths):
    result = []
    for path in sorted(set(paths), key=lambda value: (len(value.parts), str(value).casefold())):
        if not any(path.is_relative_to(parent) for parent in result):
            result.append(path)
    return tuple(result)


def _names(raw):
    try:
        if raw and not raw.endswith(b"\0"):
            raise ValueError("incomplete Git list")
        return {value.decode("utf-8") for value in raw.split(b"\0") if value}
    except (UnicodeError, ValueError) as error:
        raise Problem("source_list_invalid", "파일 목록을 정확하게 해석하지 못했습니다. 일부 파일만 분석 대상으로 사용하지 않습니다.", 3) from error


def _sensitive_name(name):
    return (name in _SECRET_NAMES or name.endswith(_SECRET_SUFFIXES) or name.startswith(".env.")
            or name in {"secret", "secrets"}
            or bool(_SECRET_CONFIG.search(name) and _CONFIG_SUFFIXES.intersection(Path(name).suffixes)))


def private_source_reason(relative):
    parts = tuple(part.casefold() for part in relative.parts)
    if any(part in _PRIVATE_NAMES for part in parts) or any(_sensitive_name(p) for p in parts[:-1]):
        return "private_directory"
    if parts and _sensitive_name(parts[-1]):
        return "sensitive_filename"
    return None


def _entry(root, kind, relative, *, explicit=False, excluded=None):
    try:
        windows_path(relative.as_posix(), relative=True)
        reason = private_source_reason(relative) or excluded
        if reason:
            return SourceEntry(kind, relative.as_posix(), SourceStatus.EXCLUDED, reason, None, explicit)
        path = root / relative
        # 이름 목록과 실제 파일의 부모 경로가 달라지면 외부 대상을 따라가지 않는다.
        with protected_directory(path.parent):
            info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            reason = "linked_path"
        elif not stat.S_ISREG(info.st_mode):
            reason = "not_regular_file"
        else:
            return SourceEntry(kind, relative.as_posix(), SourceStatus.AVAILABLE, None, info.st_size, explicit)
        return SourceEntry(kind, relative.as_posix(), SourceStatus.EXCLUDED, reason, None, explicit)
    except FileNotFoundError:
        return SourceEntry(kind, relative.as_posix(), SourceStatus.MISSING, "missing_file", None, explicit)
    except (OSError, ValueError, Problem):
        return SourceEntry(kind, relative.as_posix(), SourceStatus.UNREADABLE, "path_unavailable", None, explicit)


def _ignored_paths(query, names, *location):
    """추적 여부와 무관하게 지정한 이름만 Git의 실제 제외 규칙과 대조한다."""
    if not names:
        return set()
    result = query.run(*location, "check-ignore", "--no-index", "--stdin", "-z", allowed=(0, 1),
                       input=("\0".join(sorted(names)) + "\0").encode("utf-8"))
    ignored = _names(result.stdout)
    if result.stderr or not ignored.issubset(names) or bool(ignored) != (result.returncode == 0):
        raise Problem("source_ignore_unavailable", "Git 제외 규칙을 확인하지 못했습니다. 설정과 파일 접근 상태를 확인하세요.", 3)
    return ignored


def _tracked_files(query):
    # Windows에서는 Git 링크가 경로만 적힌 일반 파일일 수 있다. 원문을 열기 전에 인덱스를 본다.
    tracked = {}
    for record in _names(query.run("ls-files", "-t", "--stage", "-z").stdout):
        header, _, name = record.partition("\t")
        try:
            tag, mode, _, stage = header.split()
            if not name or stage not in ("0", "1", "2", "3"):
                raise ValueError
        except ValueError as error:
            raise Problem("source_list_invalid", "Git 추적 파일의 종류를 확인하지 못했습니다.", 3) from error
        if stage != "0":
            reason = "git_conflict"
        elif mode == "160000":
            reason = "nested_repository"
        elif mode == "120000":
            reason = "linked_path"
        elif tag == "S":
            reason = "git_skip_worktree"
        else:
            reason = None if mode in ("100644", "100755") else "not_regular_file"
        tracked[name] = reason
    return tracked


def _git_entries(query, root, kind, includes, excludes, wiki=None):
    tracked = _tracked_files(query)
    names = tracked.keys() | _names(query.run("ls-files", "-z", "--others", "--exclude-standard").stdout)
    # 무시한 폴더는 이름만 표시한다. 추적 파일의 제외 판정은 범위를 좁힌 뒤 한다.
    rules = query.run("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    if rules.stderr:
        raise Problem("source_ignore_unavailable", "Git 제외 규칙을 확인하지 못했습니다. 설정과 파일 접근 상태를 확인하세요.", 3)
    ignored = _names(rules.stdout)
    if root not in includes:
        # 큰 저장소에서 선택 밖의 모든 이름을 Windows 경로로 만들지 않는다.
        prefixes = tuple(path.relative_to(root).as_posix().lower() + "/" for path in includes)
        names = {name for name in names if (name.lower() + "/").startswith(prefixes)}
    ignored.update(_ignored_paths(query, {name for name in names if name in tracked and not tracked[name]}))
    explicit = {path for path in includes if path.is_file()}
    # Git이 무시한 디렉터리를 한 줄로 줄여도 하위 파일의 직접 지정이 제외를 풀지 않는다.
    if explicit:
        unlisted = explicit.difference(root / name for name in names)
        ignored.update(path.relative_to(root).as_posix() for path in unlisted)
    for name in sorted(names | ignored, key=str.casefold):
        relative = Path(name)
        path = root / relative
        if not any(path.is_relative_to(scope) for scope in includes):
            continue
        if wiki is not None and path.is_relative_to(wiki):
            continue  # 동일 파일은 WIKI 원문으로 한 번만 표시한다.
        reason = "user_excluded" if any(path.is_relative_to(scope) for scope in excludes) else None
        if reason is None:
            reason = tracked.get(name)
        if reason is None and name in ignored:
            reason = "git_ignored"
        yield replace(_entry(root, kind, relative, explicit=path in explicit, excluded=reason), tracked=name in tracked)


def _local_entries(root, excludes):
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            # 대기 중 하위 폴더가 junction으로 바뀌어도 그 대상을 열거하지 않는다.
            with protected_directory(directory), os.scandir(directory) as listing:
                entries = [(entry.name, entry.stat(follow_symlinks=False)) for entry in listing]
                entries.sort(key=lambda item: item[0].casefold())
        except (OSError, Problem):
            yield SourceEntry("wiki", directory.relative_to(root).as_posix(), SourceStatus.UNREADABLE, "directory_unavailable", None)
            continue
        if directory != root and any(name.casefold() == ".git" for name, _ in entries):
            # 중첩 저장소의 별도 로컬 제외 규칙을 상위 WIKI 규칙으로 대체하지 않는다.
            yield SourceEntry("wiki", directory.relative_to(root).as_posix(), SourceStatus.EXCLUDED, "nested_repository", None)
            continue
        for name, info in entries:
            path = directory / name
            relative = path.relative_to(root)
            reason = private_source_reason(relative)
            if any(path.is_relative_to(scope) for scope in excludes):
                reason = reason or "user_excluded"
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                reason = reason or "linked_path"
            if reason:
                yield SourceEntry("wiki", relative.as_posix(), SourceStatus.EXCLUDED, reason, None)
            elif stat.S_ISDIR(info.st_mode):
                pending.append(path)
            else:
                yield _entry(root, "wiki", relative)


def _ignored_local(query, root, names):
    """WIKI에 .git을 만들거나 다른 저장소의 로컬 규칙을 빌리지 않고 Git으로 판정한다."""
    if not names:
        return set()
    try:
        with TemporaryDirectory() as metadata:
            query.run("init", "--quiet", "--bare", "--template=", metadata)
            return _ignored_paths(query, names, "--git-dir", metadata, "--work-tree", str(root))
    except OSError as error:
        raise Problem("wiki_ignore_unavailable", "WIKI 제외 규칙을 확인하지 못했습니다. 임시 폴더 접근 상태를 확인하세요.", 3) from error


def _unversioned_wiki(query, root, excludes):
    entries = list(_local_entries(root, excludes))
    names = [entry.path for entry in entries if entry.status == SourceStatus.AVAILABLE]
    ignored = _ignored_local(query, root, names)
    return [replace(entry, status=SourceStatus.EXCLUDED, size=None, reason="git_ignored")
            if entry.path in ignored else entry for entry in entries]


def check_wiki_destinations(root, wiki, inventory, names):
    """목록에 아직 없는 파일에도 사용자 제외와 Git 제외를 적용한다."""
    omitted = [root / name for name in inventory.excludes] + [wiki / name for name in inventory.wiki_excludes]
    if any(private_source_reason(Path(name)) for name in names) or any(
            (wiki / name).is_relative_to(base) for base in omitted for name in names):
        raise Problem("wiki_target_excluded", "복원 대상이 제외 범위에 있습니다. 경로와 --exclude를 확인하세요.", 3)
    query = GitQuery(wiki)
    status = query.run("rev-parse", "--is-inside-work-tree", allowed=(0, 128))
    if status.returncode == 0 and status.stdout.strip() == b"true":
        ignored = _ignored_paths(query, names)
    elif status.returncode == 128 and not any((p / ".git").exists() for p in (wiki, *wiki.parents)):
        ignored = _ignored_local(query, wiki, names)
    else:
        raise Problem("wiki_git_unavailable", "WIKI 저장소와 제외 설정을 확인하세요.", 3)
    if ignored:
        raise Problem("wiki_target_excluded", "새 문서나 위치표가 Git 제외 대상입니다. WIKI의 제외 규칙을 확인하세요.", 3)


def collect_sources(root, wiki, *, cwd, includes=(), excludes=()):
    """선택 경로/Git 상태/파일 크기를 조사한다. 목록 조회를 원문 분석이나 완료로 표시하지 않는다."""
    project_identity, wiki_identity = directory_identity(root), directory_identity(wiki)
    selected = _minimal(_path(value, root, cwd, existing=True) for value in (includes or (str(cwd),)))
    omitted = _minimal(_path(value, root, cwd, existing=False, wiki=wiki) for value in excludes)
    query = GitQuery(root)
    head = query.run("rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).stdout.decode("ascii").strip() or None
    # 이름 변경을 두 경로로 받아 선택하지 않은 옛 이름을 원문에 붙이지 않는다.
    status = query.run("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                       "--ignore-submodules=all").stdout
    changed = {row[3:] for row in status.split(b"\0") if row}
    entries = [replace(entry, uncommitted=entry.path.encode() in changed)
               for entry in _git_entries(query, root, "code", selected, omitted, wiki)]
    wiki_query = GitQuery(wiki)
    repository = wiki_query.run("rev-parse", "--is-inside-work-tree", allowed=(0, 128))
    if repository.returncode == 0 and repository.stdout.strip() == b"true":
        # 내부 WIKI가 코드 목록에서 빠져도 사용자가 제외한 하위 경로는 다시 허용하지 않는다.
        entries.extend(_git_entries(wiki_query, wiki, "wiki", (wiki,), omitted))
    elif repository.returncode == 128 and not any((parent / ".git").exists() for parent in (wiki, *wiki.parents)):
        entries.extend(_unversioned_wiki(wiki_query, wiki, omitted))
    else:
        raise Problem("wiki_git_unavailable", "WIKI의 Git 상태를 확인하지 못했습니다. 기존 저장소 설정과 접근 상태를 확인해 주세요.", 3)
    if (directory_identity(root), directory_identity(wiki)) != (project_identity, wiki_identity):
        raise Problem("source_scope_changed", "목록을 확인하는 동안 프로젝트 또는 WIKI가 바뀌었습니다. 현재 범위를 다시 확인해 주세요.", 3)
    return SourceInventory(project_identity, wiki_identity, tuple(path.relative_to(root).as_posix() for path in selected),
                           tuple(path.relative_to(root).as_posix() for path in omitted if path.is_relative_to(root)),
                           head, hashlib.sha256(status).hexdigest(), tuple(entries),
                           tuple(path.relative_to(wiki).as_posix() for path in omitted if not path.is_relative_to(root)))
