"""복원에 쓰는 현재 파일과 Git 본문을 같은 기준으로 점검한다. 값이나 일치 문장은 반환하지 않는다."""

from enum import StrEnum
import re


class Finding(StrEnum):
    SENSITIVE = "sensitive_content"
    BINARY = "binary"
    ENCODING = "unsupported_encoding"
    LARGE = "split_required"
    SPECIAL = "special_file"
    UNAVAILABLE = "unavailable"
    CONFLICT = "git_conflict"
    SECTION_MISSING = "section_missing"
    SECTION_DUPLICATE = "section_duplicate"
    SECTION_FORMAT = "section_format"
    SECTION_EMPTY = "section_empty"


# 한 번에 메모리에 풀어 검사할 파일 또는 Git 객체의 한도다. 초과분을 잘라 통과시키지 않는다.
MAX_INPUT_BYTES = 8 * 1024 * 1024

_CREDENTIALS = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----"
    r"|\b(?:Basic|Bearer)[ \t]+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b[a-z][a-z0-9+.-]{0,31}://[^\s/:@]+:[^\s/@]+@"
    r"|\b(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{16,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(
    r"(?:^|[^a-z0-9])(?:password|passwd|pwd|secret|token|client[._-]?secret|secret[._-]?access[._-]?key"
    r"|(?:api|private|secret|access)[._-]?key|access[._-]?key[._-]?id)"
    r"""["']?\s*[:=]\s*["']?([^\s"',;]+)""",
    re.IGNORECASE,
)


def suspect_text(text):
    """알려진 형태의 의심 자료를 보류한다. 일치하지 않아도 외부 전송 승인은 별도로 받는다."""
    if _CREDENTIALS.search(text):
        return True
    for match in _ASSIGNMENT.finditer(text):
        value = match.group(1)
        if re.fullmatch(r"\$\{[a-zA-Z_][a-zA-Z_0-9]*\}", value):
            continue
        if value.startswith(("os.environ[", "os.getenv(", "process.env.")):
            continue
        return True
    return False


def check_content(content):
    if len(content) > MAX_INPUT_BYTES:
        return Finding.LARGE
    if b"\0" in content:
        return Finding.BINARY
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Finding.ENCODING
    if suspect_text(text):
        return Finding.SENSITIVE
    return None
