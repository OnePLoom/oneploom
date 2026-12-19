"""사용자가 선택한 현재 원문과 선택적 코드 이력을 로컬에서만 검사한다."""

from collections import Counter
from dataclasses import dataclass
import os
from pathlib import PureWindowsPath

from ..errors import Problem
from ..platforms.windows.files import FileObservation, observe_stream, protected_file
from ..projects.git import GitQuery
from . import batches, requirements
from .history import HistoryCheck, check_history
from .screening import Finding, MAX_INPUT_BYTES, check_content, suspect_text
from .sections import Excerpt, SectionCheck, check_sections, selected_excerpts
from .sources import SourceEntry, SourceStatus, collect_sources


@dataclass(frozen=True)
class FileCheck:
    entry: SourceEntry
    observation: FileObservation | None
    finding: Finding | None
    sections: SectionCheck | None = None
    selected_bytes: int = 0
    excerpts: int = 0


@dataclass(frozen=True)
class Inspection:
    files: tuple[FileCheck, ...]
    history: HistoryCheck | None

    @property
    def withheld(self):
        """다른 근거만 쓸 수 있는 경우에도 보류한 현재 파일과 이력은 계속 제외한다."""
        counts = Counter()
        for item in self.files:
            if not item.finding:
                continue
            if item.entry.root != "code" or item.finding not in (
                    Finding.SENSITIVE, Finding.BINARY, Finding.ENCODING, Finding.LARGE):
                # 기존 문서나 읽기 상태를 확인하지 못한 채 덮어쓸 수 없다.
                return {}
            counts[item.finding] += 1
        return dict(counts)

    def publication_sources(self, wiki, materials, choices, history):
        """같은 요청을 반복하면 최초 인용 자료와 승인 뒤 남은 본문을 나눠 복원한다."""
        files = {PureWindowsPath(f.entry.path): f for f in self.files if f.entry.root == "wiki"}
        docs = {PureWindowsPath(d.path): d for d in choices.documents} if choices else {}
        for path, previous in history.items():
            if (path not in files or files[path].observation != previous.latest
                    or not _same_registration(previous, docs.get(path))):
                return None

        result = requirements.Materials(maps=materials.maps)
        pending = dict(history)
        published = []
        created = set()
        for source in materials.sources:
            path = PureWindowsPath(source["path"]) if source["root"] == "wiki" else None
            if path not in history:
                result.sources.append({**source, "source": len(result.sources) + 1})
                result.size += len(source["text"].encode())
                continue
            if path in created:
                continue
            if path not in pending:
                published.append(source)
                continue
            current = files[path]
            document = docs.get(path)
            body = pending.pop(path).original(current.observation)
            if current.sections and _created_page(history[path], body, document):
                # 위치표에는 기능별 절만 있어도 이 기록에서 새로 쓴 파일은 소개문까지 승인했다.
                observation, saved = _read_input(wiki, current.entry)
                if observation != current.observation:
                    raise _changed()
                part = Excerpt(1, document.references, saved.decode("utf-8-sig"))
                published.append(requirements.current_source(current.entry, part, 0))
                created.add(path)
                continue
            published.append(source)
            if body is not None:
                finding, sections = _screen(document, body)
                if finding:
                    return None
                for part in selected_excerpts(body, document, sections):
                    result.add(current.entry, part)
        return None if pending else (result, tuple(published))


def _changed():
    return Problem("source_changed", "점검 도중 자료가 바뀌었습니다. 현재 파일과 Git 상태를 확인한 뒤 같은 범위를 다시 점검하세요.", 3)


def _screen(document, body, *, code_path=""):
    finding = check_content(body, code_path=code_path)
    sections = check_sections(document, body) if not finding and document else None
    return sections.finding if sections else finding, sections


def _same_registration(history, document):
    if not history.registrations:
        return True
    return document is not None and history.registrations == {
        (r.scope, r.role, r.section, r.context) for r in document.references}


def _created_page(history, original, document):
    """최초 저장 전 파일이 없고, 그때 등록한 범위를 전부 다시 열었을 때만 파일 전체를 본다."""
    return original is None and history.registrations and document is not None and not document.excluded_sections


def _read_input(root, entry):
    path = root / entry.path
    try:
        with protected_file(path, read_shared=True) as stream:
            # 목록을 만든 뒤 큰 파일로 바뀐 경우에도 전체를 메모리에 읽지 않는다.
            if os.fstat(stream.fileno()).st_size != entry.size:
                raise _changed()
            return observe_stream(stream, path, read_content=True)
    except OSError as error:
        raise Problem("file_read_failed", "본문을 읽을 수 없습니다. 사용 중인 파일과 읽기 권한을 확인하세요.", 3) from error


def _check_file(root, entry, document, prepare, collect, history=None):
    if entry.reason == "git_conflict":
        return FileCheck(entry, None, Finding.CONFLICT)
    if entry.status != SourceStatus.AVAILABLE:
        return FileCheck(entry, None, Finding.UNAVAILABLE)
    if suspect_text(entry.path):
        return FileCheck(entry, None, Finding.SENSITIVE)
    if entry.size > MAX_INPUT_BYTES:
        return FileCheck(entry, None, Finding.LARGE)
    try:
        observation, body = _read_input(root, entry)
    except Problem as error:
        if error.reason in ("file_changed", "source_changed"):
            raise _changed() from error
        return FileCheck(entry, None, Finding.UNAVAILABLE)
    finding, sections = _screen(document, body, code_path=entry.path if entry.root == "code" else "")
    if finding or (not prepare and entry.root != "code"):
        return FileCheck(entry, None if finding else observation, finding, sections)
    # 현재 파일의 관측은 그대로 유지한다. 이전 검토의 줄 번호와 인용 대조에만 원문을 쓴다.
    if history is not None:
        if not _same_registration(history, document):
            raise Problem("resume_source_changed", "저장했던 문서의 위치표 연결이 바뀌었습니다. "
                          "--choices로 현재 문서를 확인한 뒤 그 범위에서 다시 복원하세요. "
                          "기존 문서와 연결은 그대로입니다.", 3)
        original = history.original(observation, body)
        # 같은 기록을 다시 열면 인용은 분석 당시 원문, 실제로 남는 링크는 현재 선택 구간을 따른다.
        if collect is not None:
            if _created_page(history, original, document):
                parts = (Excerpt(1, document.references, body.decode("utf-8-sig")),)
            else:
                parts = selected_excerpts(body, document, sections)
            for part in parts:
                if part.text.strip():
                    collect(entry, part, published_part=True)
        body = original
        if body is None:
            return FileCheck(entry, observation, None, sections)
        finding, sections = _screen(document, body)
        if finding:
            return FileCheck(entry, None, finding, sections)
    # 공통 파일을 여러 기능이 가리켜도 같은 줄은 한 번만 준비한다. 원문은 결과에 보관하지 않는다.
    size = count = 0
    for part in selected_excerpts(body, document, sections):
        # 실제 자료 번호는 다른 파일을 점검한 뒤 정해진다. 점검과 복원에 같은 상한을 쓴다.
        if entry.root == "code" and not batches.fits_lines(
                requirements.current_source(entry, part, requirements.MAX_INPUT_BYTES)):
            return FileCheck(entry, None, Finding.LARGE)
        if not prepare:
            continue
        size += len(part.text.encode("utf-8"))
        count += 1
        if collect is not None:
            collect(entry, part)
    return FileCheck(entry, observation, None, sections, size, count)


def inspect_inputs(root, wiki, inventory, *, documents=None, history_limit=None, prepare=False, collect=None,
                   originals=None, include_unregistered=False):
    """None은 WIKI 전체, 빈 집합은 WIKI 본문 없음이다. 파일의 검사와 수정 허용은 별개다."""
    roots = {"code": root, "wiki": wiki}
    allowed = None if documents is None else {PureWindowsPath(doc.path): doc for doc in documents}
    remaining = dict(originals or {})
    checks = []
    for entry in inventory.entries:
        if entry.status == SourceStatus.EXCLUDED and entry.reason != "git_conflict":
            continue
        document = None
        if entry.root == "wiki" and allowed is not None:
            document = allowed.get(PureWindowsPath(entry.path))
            if document is None and not include_unregistered:
                # 중단 시 승인한 새 파일은 이미 생겼지만 아직 위치표에서 찾을 수 없다.
                history = remaining.get(PureWindowsPath(entry.path))
                if not history or not history.awaiting_registration:
                    continue
        original = remaining.pop(PureWindowsPath(entry.path), None) if entry.root == "wiki" else None
        checks.append(_check_file(roots[entry.root], entry, document, prepare, collect, original))
    if remaining:
        raise Problem("resume_source_changed", "복원으로 변경한 문서가 현재 확인 범위에 없습니다. "
                      "원래 선택과 문서 위치를 확인하세요. 의견은 보존했습니다.", 3)
    history = None
    if history_limit is not None:
        paths = {item.entry.path for item in checks if item.entry.root == "code"
                 and item.entry.tracked and item.observation is not None}
        history = check_history(GitQuery(root), inventory.head, paths, history_limit)

    recheck_inputs(root, wiki, inventory, checks)
    return Inspection(tuple(checks), history)


def recheck_inputs(root, wiki, inventory, checks):
    """도중에 이름, HEAD, 선택 범위 등이 바뀌거나 같은 길이로 편집된 파일을 그대로 채택하지 않는다."""
    roots = {"code": root, "wiki": wiki}
    excluded_wiki = tuple(str(wiki / name) for name in inventory.wiki_excludes)
    current = collect_sources(root, wiki, cwd=root, includes=inventory.includes,
                              excludes=inventory.excludes + excluded_wiki)
    if current != inventory:
        raise _changed()
    for item in checks:
        if item.observation is not None:
            try:
                path = roots[item.entry.root] / item.entry.path
                with protected_file(path, read_shared=True) as stream:
                    observed, _ = observe_stream(stream, path)
            except (Problem, OSError) as error:
                raise _changed() from error
            if observed != item.observation:
                raise _changed()
