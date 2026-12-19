"""구조화된 원문을 읽는 범위와 복원으로 쓸 수 있는 문서의 경계를 구분한다."""

from pathlib import PureWindowsPath

from ..errors import Problem
from ..harness import FOLLOWUP_HANDLER
from ..platforms.windows.paths import windows_path
from .mapping import Role


MARKDOWN_SUFFIXES = (".md", ".markdown")
_INSTRUCTIONS = {"agents.md", "agents.override.md", "skill.md", "pull_request_template.md",
                 "claude.md", "gemini.md", "copilot-instructions.md"}
_TOOL_FOLDERS = {".agents", ".codex", ".claude", ".cursor", ".git", ".oneploom",
                 "issue_template", "pull_request_template"}


def is_guidance(path):
    location = PureWindowsPath(path)
    parts = location.parts
    name = parts[-1].casefold()
    folders = {part.casefold() for part in parts[:-1]}
    return (location == PureWindowsPath(FOLLOWUP_HANDLER) or name in _INSTRUCTIONS or bool(folders & _TOOL_FOLDERS)
            or ("templates" in folders and name.endswith((*MARKDOWN_SUFFIXES, ".mdx"))))


def check_document_target(project, wiki, relative, role):
    """코드의 참조 원본이나 도구의 지침은 문서 변경 계획으로도 수정하지 않는다."""
    try:
        Role(role)
        path = windows_path(str(relative), relative=True)
        target = wiki / path
        location = target.relative_to(project) if wiki.is_relative_to(project) else path
        if (path.suffix.casefold() not in MARKDOWN_SUFFIXES or ".." in path.parts
                or is_guidance(location) or any(part.startswith(".") for part in path.parts)
                or any(part.casefold() in _TOOL_FOLDERS for part in wiki.parts)
                or target.is_relative_to(project) and not wiki.is_relative_to(project)):
            raise ValueError("not a wiki document")
    except (ValueError, TypeError) as error:
        raise Problem("invalid_wiki_document", "연결된 WIKI에서 문서 역할과 Markdown 경로를 확인하세요. "
                      "코드·설정·지침·서식은 복원으로 수정하지 않습니다.", 3) from error
