"""Codex의 의미 검토 후보를 원문과 연결한다. 의미 판단 자체를 문자열 검사로 대체하지 않는다."""

from dataclasses import asdict, dataclass
from pathlib import PurePosixPath

from ..errors import Problem
from ..platforms.windows.files import read_observed_file
from ..platforms.windows.paths import windows_path
from . import bundle


INSTRUCTION_FILES = ("AGENTS.override.md", "AGENTS.md")
REQUIREMENTS = {"routing": "요청에 맞는 작업 선택", "documents": "필요한 문서 연결", "verification": "변경 검증",
                "retry": "실패한 검사 재확인", "runbook": "반복 문제의 해결 절차", "recovery": "중단 작업 재개",
                "preservation": "기존 자료와 설정 보존"}


class _InvalidProposal(ValueError):
    """검사 코드가 정한 안내만 전달한다. 모델 입력이나 하위 예외의 원문을 담지 않는다."""


def read_source(root, name):
    try:
        observed, body = read_observed_file(root / name)
        return asdict(observed), body
    except Problem as error:
        if error.reason == "file_not_found":
            return None, None
        raise


def _relative(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise _InvalidProposal("근거 파일은 프로젝트 상대 경로로 지정해야 합니다.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
        raise _InvalidProposal("근거 파일 경로가 프로젝트 밖을 가리킵니다.")
    if value.casefold().startswith((".git/", ".oneploom/")) or any(ord(c) < 32 for c in value):
        raise _InvalidProposal("근거 파일 경로에 내부 상태 또는 제어 문자가 포함됐습니다.")
    return value


def instruction_files(fallback):
    """분석 결과와 Codex 설정 모두 프로젝트 바로 아래의 파일명만 허용한다."""
    if not isinstance(fallback, list) or any("/" in _relative(name) for name in fallback):
        raise _InvalidProposal("대체 지침 파일명 목록의 형식이 맞지 않습니다.")
    for name in fallback:
        try:
            windows_path(name, relative=True)
        except ValueError as error:
            raise _InvalidProposal("대체 지침 파일명을 확인하세요.") from error
    names = list(dict.fromkeys((*INSTRUCTION_FILES, *fallback)))
    if len({name.casefold() for name in names}) != len(names):
        raise _InvalidProposal("대체 지침 이름이 대소문자만 다르게 중복됐습니다.")
    return names


def _text(value):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise _InvalidProposal("검토 설명이나 원문 인용이 비어 있거나 제어 문자를 포함합니다.")
    return value


@dataclass(frozen=True)
class Integration:
    instructions_path: str
    sources: dict
    candidates: dict
    review: dict | None
    settings_key: str | None = None


def validate(root, proposal, *, observed_sources=None):
    """보고된 지침 후보의 원문/순서와 수정 범위를 검사한다. 호스트의 설정 해석을 대신하지 않는다."""
    try:
        fields = {"fallback_names", "instructions_path", "include_writing", "sources", "findings", "edits", "unresolved"}
        if not isinstance(proposal, dict) or set(proposal) != fields or not isinstance(proposal["include_writing"], bool):
            raise _InvalidProposal("후보의 필수 필드 구성이 맞지 않습니다.")
        unresolved = proposal["unresolved"]
        if not isinstance(unresolved, list):
            raise _InvalidProposal("미해결 항목을 목록으로 반환하지 않았습니다.")
        for item in unresolved:
            _text(item)
        if unresolved:
            raise Problem("harness_analysis_incomplete", "Codex가 기존 규칙의 미확인 또는 충돌을 해결하지 못했습니다. "
                          "아래 항목을 확인한 뒤 같은 init으로 다시 검토해 주세요. 원본은 적용하지 않았습니다.\n- "
                          + "\n- ".join(unresolved), 3)
        names = instruction_files(proposal["fallback_names"])
        sources, bodies, identities = {}, {}, set()
        # 설치 코드가 분석 전에 확인한 파일은 모델의 재입력 없이 소비한다.
        # 본문과 실제 파일 관측은 함께 재확인해 분석 중 변경을 허용하지 않는다.
        for name, expected in (observed_sources or {}).items():
            observed, body = read_source(root, name)
            if observed != expected:
                raise Problem("harness_inputs_changed", "분석 중 기존 지침이나 설정이 달라졌습니다. 해당 파일을 보존하고 현재 내용으로 init을 다시 실행해 주세요.", 3)
            sources[name], bodies[name] = observed, body
        for source in proposal["sources"]:
            if not isinstance(source, dict) or set(source) != {"path", "sha256"}:
                raise _InvalidProposal("근거 파일의 경로와 해시 필드 구성이 맞지 않습니다.")
            name = _relative(source["path"])
            if name.casefold() in identities:
                raise _InvalidProposal("같은 근거 파일을 중복해서 반환했습니다.")
            identities.add(name.casefold())
            observed, body = (sources[name], bodies[name]) if name in sources else read_source(root, name)
            reported_hash = source["sha256"].lower() if isinstance(source["sha256"], str) else source["sha256"]
            if reported_hash != (observed["sha256"] if observed else None):
                raise Problem("harness_inputs_changed", "Codex가 보고한 파일 해시가 현재 원본과 일치하지 않습니다. "
                              "파일은 변경하지 않았습니다. 편집 중인 내용을 확인한 뒤 init으로 다시 검토해 주세요.", 3)
            sources[name], bodies[name] = observed, body
        if not set(names) <= set(sources):
            raise _InvalidProposal("지침 선택에 필요한 후보 파일의 존재 또는 부재 관측이 빠졌습니다.")
        directories = {PurePosixPath(source).parent for source in sources
                       if "/" in source and PurePosixPath(source).name in names}
        nested = set()
        for directory in directories:
            candidates = [str(directory / name) for name in names]
            if not set(candidates) <= set(sources):
                raise _InvalidProposal("하위 지침 선택에 필요한 우선 후보의 관측이 빠졌습니다.")
            selected_nested = next((name for name in candidates if bodies[name] is not None), None)
            if selected_nested is not None:
                nested.add(selected_nested)
        # Codex는 파일을 먼저 선택한 뒤 본문을 읽는다. 빈 override도 AGENTS.md를 가린다.
        selected = next((name for name in names if bodies[name] is not None), "AGENTS.md")
        if proposal["instructions_path"] != selected:
            raise _InvalidProposal("수정 대상이 실제 파일 순서로 선택되는 우선 지침과 다릅니다.")
        editable = {selected, *nested, *bundle.assets()}
        edits, occupied, reviewed = {}, {}, []
        for change in proposal["edits"]:
            if not isinstance(change, dict) or set(change) != {"path", "before", "after", "reason", "impact"}:
                raise _InvalidProposal("변경 구간의 필수 필드 구성이 맞지 않습니다.")
            name = _relative(change["path"])
            if PurePosixPath(name).name.casefold() == "license":
                raise _InvalidProposal("LICENSE에 하네스 지침을 추가할 수 없습니다. 지침은 AGENTS.md에 따로 두세요.")
            if name not in editable or name not in sources:
                raise _InvalidProposal("검토한 유효 지침 또는 기존 자산 밖의 수정을 제안했습니다.")
            if name in bundle.assets() and sources[name] is None:
                raise _InvalidProposal("없는 배포 자산은 설치기가 준비해야 합니다. 모델이 새 본문을 작성할 대상이 아닙니다.")
            old, new = change["before"], change["after"]
            if not isinstance(old, str) or not isinstance(new, str) or old == new:
                raise _InvalidProposal("변경 전후 본문이 문자열이 아니거나 동일합니다.")
            if any(ord(c) < 32 and c not in "\n\r\t" for c in old + new):
                raise _InvalidProposal("변경 전후 본문에 허용하지 않는 제어 문자가 있습니다.")
            _text(change["reason"])
            _text(change["impact"])
            body = bodies[name] or b""
            # 선택한 지침에 처음 추가할 때만 검토 화면과 저장 후보에 같은 문장을 넣는다.
            if (proposal["include_writing"] and name == selected and not old and bundle.BEGIN.encode() not in body
                    and new.count(bundle.BEGIN) == new.count(bundle.END) == 1):
                guide, _ = bundle.split_writing(bundle.instructions())
                if guide and guide.decode() not in new.splitlines():
                    new = new.replace(bundle.END, guide.decode() + "\n" + bundle.END)
                    change = change | {"after": new}
            reviewed.append(change)
            # 기존 BOM과 줄바꿈은 유지하며 원문에서 지정한 구간만 바꾼다.
            body.decode("utf-8-sig")
            newline = "\r\n" if b"\r\n" in body else "\n"
            old = old.replace("\r\n", "\n").replace("\n", newline).encode("utf-8")
            new = new.replace("\r\n", "\n").replace("\n", newline).encode("utf-8")
            if old:
                if body.count(old) != 1:
                    raise _InvalidProposal("변경 전 구간이 원문에서 정확히 한 번 일치하지 않습니다.")
                start = body.index(old)
            else:
                # 빈 before는 하단 추가만 뜻한다. 파일 전체 교체나 임의 위치 삽입이 아니다.
                start = len(body)
            end = start + len(old)
            for left, right in occupied.setdefault(name, []):
                if not (end <= left or start >= right) or (start == end == left == right):
                    raise _InvalidProposal("같은 파일의 변경 구간이 서로 겹칩니다.")
            occupied[name].append((start, end))
            edits.setdefault(name, []).append((start, end, new))
        findings = proposal["findings"]
        if not isinstance(findings, list) or len(findings) != len(REQUIREMENTS):
            raise _InvalidProposal("필수 하네스 동작의 검토 항목이 빠지거나 중복됐습니다.")
        seen = set()
        for finding in findings:
            if not isinstance(finding, dict) or set(finding) != {"requirement", "disposition", "reason", "evidence", "edit_indexes"}:
                raise _InvalidProposal("동작별 검토 결과의 필수 필드 구성이 맞지 않습니다.")
            key = finding["requirement"]
            if key not in REQUIREMENTS or key in seen or finding["disposition"] not in ("reuse", "add", "conflict"):
                raise _InvalidProposal("동작별 분류가 없거나 중복 또는 지원하지 않는 값입니다.")
            seen.add(key)
            _text(finding["reason"])
            refs = finding["edit_indexes"]
            if not isinstance(refs, list) or any(type(i) is not int or not 0 <= i < len(proposal["edits"]) for i in refs):
                raise _InvalidProposal("동작별 검토가 존재하지 않는 변경 번호를 가리킵니다.")
            if finding["disposition"] in ("add", "conflict") and not refs:
                raise _InvalidProposal("추가 또는 충돌로 분류한 동작에 연결된 변경 구간이 없습니다.")
            if not isinstance(finding["evidence"], list) or (finding["disposition"] != "add" and not finding["evidence"]):
                raise _InvalidProposal("재사용 또는 충돌 판단에 필요한 원문 인용이 없습니다.")
            for evidence in finding["evidence"]:
                if not isinstance(evidence, dict) or set(evidence) != {"path", "quote"}:
                    raise _InvalidProposal("원문 인용의 경로와 인용문 필드 구성이 맞지 않습니다.")
                name, quote = evidence["path"], _text(evidence["quote"])
                if name not in bodies or bodies[name] is None or quote.replace("\r\n", "\n") not in bodies[name].decode("utf-8-sig").replace("\r\n", "\n"):
                    raise _InvalidProposal("판단 근거의 원문 인용이 관측한 파일 내용과 일치하지 않습니다.")
        used = {i for finding in findings for i in finding["edit_indexes"]}
        if used != set(range(len(proposal["edits"]))):
            raise _InvalidProposal("어떤 필수 동작의 검토에도 연결되지 않은 변경 구간이 있습니다.")
        conflicts = {i for finding in findings if finding["disposition"] == "conflict" for i in finding["edit_indexes"]}
        for index, change in enumerate(reviewed):
            old = change["before"].replace("\r\n", "\n")
            new = change["after"].replace("\r\n", "\n")
            if old and old not in new and index not in conflicts:
                raise _InvalidProposal("기존 구간의 삭제 또는 대체에 필수 동작 충돌의 검토가 연결되지 않았습니다. "
                                       "재사용 가능한 사용자 규칙은 보존해야 합니다.")
        candidates = {}
        for name, changes in edits.items():
            body = bodies[name] or b""
            for start, end, new in sorted(changes, reverse=True):
                body = body[:start] + new + body[end:]
            text = body.decode("utf-8-sig")
            if bundle.BEGIN in text or bundle.END in text:
                if text.count(bundle.BEGIN) != 1 or text.count(bundle.END) != 1 or text.index(bundle.BEGIN) > text.index(bundle.END):
                    raise _InvalidProposal("OnepLoom 관리 구역이 중복됐거나 시작과 끝 표식이 맞지 않습니다.")
            candidates[name] = body
        guide = candidates.get(selected, bodies[selected])
        if guide is not None and not guide.decode("utf-8-sig").strip():
            raise _InvalidProposal("선택한 프로젝트 지침이 비어 있습니다.")
        review = proposal | {"edits": reviewed, "sources": [
            {"path": name, "sha256": value["sha256"] if value else None} for name, value in sources.items()
        ]}
        return Integration(selected, sources, candidates, review)
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
        detail = str(error) if isinstance(error, _InvalidProposal) else "반환 형식 또는 문자 인코딩이 올바르지 않습니다."
        raise Problem("harness_analysis_invalid", f"Codex 통합 후보 검사: {detail} "
                      "원본은 적용하지 않았습니다. init으로 다시 준비할 수 있지만 추가 AI 사용량이 발생합니다. "
                      "반복되면 이 검사 안내와 오류 코드를 OnepLoom 이슈에 알려 주세요. 원문과 개인 경로는 보내지 마세요.", 3) from error
