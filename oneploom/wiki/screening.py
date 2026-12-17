"""복원에 쓰는 현재 파일과 Git 본문을 같은 기준으로 점검한다. 값이나 일치 문장은 반환하지 않는다."""

import base64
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
    r"|\b(?P<scheme>Basic|Bearer)[ \t]+(?P<credential>[A-Za-z0-9._~+/=-]{8,})"
    r"|\b[a-z][a-z0-9+.-]{0,31}://[^\s/:@]+:[^\s/@]+@"
    r"|\b(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{16,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(
    r"(?:^|[^a-z0-9])(?P<key>password|passwd|pwd|secret|token|client[._-]?secret|secret[._-]?access[._-]?key"
    r"|(?:api|private|secret|access)[._-]?key|access[._-]?key[._-]?id)"
    r"""["']?\s*[:=]\s*["']?(?P<value>[^\s"',;]+)""",
    re.IGNORECASE,
)
_PROSE = re.compile(r"[ \t]+[a-z]+[ \t]+[a-z]+\b")
_NAME = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_CALL = re.compile(rf"token[ \t]*=[ \t]*[A-Za-z_]\w*\.{_NAME}\({_NAME}(?:,[ \t]*{_NAME})*\);")
_NULL_CHECK = re.compile(r"token[ \t]*==[ \t]*null\b")
_LOOP = re.compile(rf"token[ \t]*:[ \t]*{_NAME}[ \t]*\)")


def _description(text, match):
    """설명 주석의 형용사 Basic과 HTTP 인증 값을 구분한다."""
    if match["scheme"] not in ("Basic", "basic") or not re.fullmatch("[a-z]+", match["credential"]):
        return False
    prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()].lstrip()
    if not prefix.startswith(("*", "//", "/*")) or ":" in prefix or "auth" in prefix.casefold():
        return False
    if not _PROSE.match(text, match.end()):
        return False
    # Basic 인증은 사용자와 암호 사이의 구분자까지 인코딩한다.
    try:
        return b":" not in base64.b64decode(match["credential"] + "===")
    except ValueError:
        return True


def _token_expression(text, match):
    if match["key"] != "token" or text[match.start():match.start("key")] in (".", "_", "-"):
        return False
    start = match.start("key")
    if _NULL_CHECK.match(text, start) or _CALL.match(text, start):
        return True
    prefix = text[text.rfind("\n", 0, start) + 1:start]
    return bool(_LOOP.match(text, start) and re.search(r"\bfor\s*\(\s*\w+\s+$", prefix))


def suspect_text(text):
    """알려진 형태의 의심 자료를 보류한다. 일치하지 않아도 외부 전송 승인은 별도로 받는다."""
    for match in _CREDENTIALS.finditer(text):
        if not _description(text, match):
            return True
    for match in _ASSIGNMENT.finditer(text):
        if _token_expression(text, match):
            continue
        value = match["value"]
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
