"""복원에 쓰는 현재 파일과 Git 본문을 같은 기준으로 점검한다. 값이나 일치 문장은 반환하지 않는다."""

import base64
from enum import StrEnum
import io
from ipaddress import ip_address
import keyword
import re
import tokenize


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

# URL의 마지막 문자와 ://, 이스케이프된 문자 하나를 로컬 경로로 오인하지 않는다.
_PERSONAL = re.compile(
    r"(?<![a-zA-Z0-9])[a-zA-Z]:[\\/]|(?<!\w)~[\\/]"
    r"|/(?:home|Users|mnt|root)/[^\s/]+"
    r"|(?i:\bfile://)[^\s/]+/"
    r"|(?i:\bobsidian://|%USERPROFILE%[\\/])"
    r"""|(?i:\b[\w.-]{0,128}(?:dir|directory|home))["']?[ \t]*[:=][ \t]*["']?/(?!/)[^\s"'<>]+"""
    r"|(?<![\w\\])\\{2,}(?!u[0-9a-fA-F]{4})[\w.$-]+\\+[\w.$-]+"
    # 주소 전체를 추출하지 않고 @ 바로 앞의 일반 문자 또는 닫는 따옴표를 확인한다.
    r"""|[\w!#$%&'*+/=?^`{|}~."-]@[\w.-]{1,253}\.[^\W\d_]{2,}\b"""
)
_ADDRESS = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)"
                      r"|(?<!\w)(?:[\da-fA-F]{0,4}:){2,8}[\da-fA-F]{0,4}(?!\w)")
# 헤더와 설정은 키를 직접 쓰거나 따옴표로 감싸고 대괄호로 접근할 수 있다.
_FIELD_END = r"""(?:["'](?:[ \t]*\])?)?\s*+"""
_CREDENTIALS = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----"
    rf"""|\bauthorization{_FIELD_END},\s*["']?[^\s"']"""
    rf"""|\bcookie{_FIELD_END}[:=,]\s*["']?[^\s;=]+=[^\s"';]"""
    r"|\bBearer[ \t]+[A-Za-z0-9._~+/-]+=*"
    r"|\bBasic[ \t]+(?P<basic>[A-Za-z0-9._~+/-]+=*)"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|\b[a-z][a-z0-9+.-]{0,31}://[^\s/@?#]+@"
    r"""|[?&](?:sig(?:nature)?|x-(?:amz|goog)-signature)=[^\s&#"']"""
    r"""|\b(?:password|passwd|pwd|secret)[ \t]+\w+[ \t]+["'][^\s"']"""
    r"|\b(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{16,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    re.IGNORECASE,
)
_KEY = (
    r"(?:password|passwd|pwd|secret|token|auth(?:orization)?|client[._-]?secret|secret[._-]?access[._-]?key"
    r"|(?:api|private|secret|access)[._-]?key|access[._-]?key[._-]?id|session[._-]?cookie)"
)
# 비밀 전용 리소스와 구분자로 나눈 표는 키와 값이 다른 줄에 있을 수 있다.
_SECRET_RESOURCE = re.compile(r"""\bkind["']?\s*:\s*["']?Secret\b""", re.IGNORECASE)
_LABEL = r"""[\w ."'<>\[\]-]"""
_HEADER = re.compile(
    rf"""(?:^|(?<=[:#|]))[ \ufeff>/]*+({_LABEL}*+[,;\t](?:{_LABEL}|[,;\t])*+)\r?$""", re.MULTILINE,
)
_PRIVATE_COLUMN = re.compile(
    rf"""(?:^|[,;\t|])[ \ufeff"`'*_~\[]*+(?:[a-z0-9]++[._-])*{_KEY}["`'*_~ \]]*+(?=[,;\t|]|\r?$)""",
    re.IGNORECASE,
)
# 표 앞의 인용·주석 기호와 설명을 제외한다. 인접한 행만 같은 표로 본다.
_PIPE_ROW = re.compile(r"^(?:[^\n|:]++:)?[ \t\ufeff>#/]*+(.*\|.*)$", re.MULTILINE)
_DIVIDER = re.compile(r"\|?[ \t]*+:?-++:?[ \t]*+(?:\|[ \t]*+:?-++:?[ \t]*+)*+\|?")
# 구분자와 camelCase 경계에서만 이름을 찾는다. 따옴표 안의 첫 기호도 값의 일부다.
_ASSIGNMENT = re.compile(
    rf"""(?:--(?:[a-z0-9]+[._-])*{_KEY}[ \t]+|(?-i:-D){_KEY}=|<{_KEY}>\s*+(?!<)|"""
    rf"""(?:^|[^a-z0-9]|(?-i:(?<=[a-z0-9])(?=[A-Z])))(?P<key>{_KEY}){_FIELD_END}[:=]\s*+)"""
    r"""(?:(?:["]{3}|'{3})\s*+|["'][ \t]*)?(?=[^\s"'])""",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"""(?:^|\s)(?:\*|//|/\*|#+|"{3}|'{3}|[-+](?=[ \t]))[^:]*$""")
_WORD = re.compile(r"[ \t]+[A-Z]?[a-z]+\b")
_TITLE = re.compile(r"[^:\r\n]*\r?\n {0,3}(?:=+|-+)[ \t]*\r?$", re.MULTILINE)
_NAME = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_CALL = re.compile(rf"token[ \t]*=[ \t]*[A-Za-z_]\w*\.{_NAME}\((?:[ \t]*{_NAME}(?:,[ \t]*{_NAME})*)?[ \t]*\)"
                   r"[ \t]*(?=;|\r?$)", re.MULTILINE)
_ENVIRONMENT = re.compile(r"""\$\{[a-zA-Z_][a-zA-Z_0-9]*\}(?=[\s"',;]|$)"""
                          r"""|(?:os\.getenv\(\s*(['"])\w+\1\s*\)|os\.environ\[(['"])\w+\2\]|process\.env\.\w+)"""
                          r"[ \t]*(?=[,;)}]|\r?$)", re.MULTILINE)
_NULL_CHECK = re.compile(r"token[ \t]*==[ \t]*null\b")
_LOOP = re.compile(rf"token[ \t]*:[ \t]*{_NAME}[ \t]*\)")


def _description(text, match):
    """RFC 7617의 user:password 구분자는 짧은 값과 설명 속에서도 먼저 확인한다."""
    value = match["basic"]
    if value is None:
        return False
    try:
        decoded = base64.b64decode(value + "===")
    except ValueError:
        decoded = b""
    if b":" in decoded:
        return False
    # 인증 필드는 별도 검사한다. 일반 문장에서는 불완전한 긴 값까지 보수적으로 확인한다.
    if len(value) < 8:
        return True
    if not re.fullmatch("[A-Z]?[a-z]+", value):
        return False
    prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()].lstrip()
    if "auth" in prefix.casefold():
        return False
    following = _WORD.match(text, match.end())
    if following:
        if not prefix:
            return bool(_TITLE.match(text, following.end()))
        if re.fullmatch(r"#{1,6}[ \t]+", prefix):
            return True
        if _WORD.match(text, following.end()) and (prefix.strip().isalpha() or _COMMENT.search(prefix)):
            return True
    return bool(_COMMENT.search(prefix) and re.search(r"\b[a-z]+[ \t]+[a-z]+[ \t]+$", prefix))


def _token_expression(text, match):
    if match["key"] != "token" or text[match.start():match.start("key")] in (".", "_", "-"):
        return False
    start = match.start("key")
    if _NULL_CHECK.match(text, start) or _CALL.match(text, start):
        return True
    prefix = text[text.rfind("\n", 0, start) + 1:start]
    return bool(_LOOP.match(text, start) and re.search(r"\bfor\s*\(\s*\w+\s+$", prefix))


def _private_table(text):
    """양끝 파이프가 없는 표는 구분선과 이어진 행만 살핀다. 코드의 | 연산자는 구분자가 아니다."""
    if "|" not in text:
        return False
    previous = None
    in_table = False
    for row in _PIPE_ROW.finditer(text):
        adjacent = previous is not None and previous.end() + 1 == row.start()
        line = row[1].strip()
        if _DIVIDER.fullmatch(line):
            in_table = adjacent
            if adjacent and _PRIVATE_COLUMN.search(previous[1]):
                return True
        else:
            in_table = in_table and adjacent
            if (in_table or line.startswith("|") and line.endswith("|")) and _PRIVATE_COLUMN.search(line):
                return True
        previous = row
    return False


def credentials_present(text):
    if _SECRET_RESOURCE.search(text) or any(_PRIVATE_COLUMN.search(row[1]) for row in _HEADER.finditer(text)):
        return True
    if _private_table(text):
        return True
    for match in _CREDENTIALS.finditer(text):
        if not _description(text, match):
            return True
    for match in _ASSIGNMENT.finditer(text):
        if _token_expression(text, match):
            continue
        if _ENVIRONMENT.match(text, match.end()):
            continue
        return True
    return False


# .NET의 따옴표 안 전체 어셈블리 이름에서만 버전과 공개 키 식별자를 구분한다.
_ASSEMBLY = re.compile(
    r'"([A-Za-z_][\w.-]*), Version=\d{1,5}(?:\.\d{1,5}){3}, '
    r'Culture=[a-zA-Z-]+, PublicKeyToken=[0-9a-fA-F]{16}"'
)


def _sensitive(text):
    if "PublicKeyToken=" in text:
        text = _ASSEMBLY.sub(r'"\1"', text)
    if credentials_present(text) or _PERSONAL.search(text):
        return True
    for match in _ADDRESS.finditer(text):
        value = match[0]
        if value == "::":  # 이름 공간 구분 기호
            continue
        try:
            ip_address(value)
        except ValueError:
            continue
        return True
    return False


_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|(?:\\x|%)([0-9a-fA-F]{2})")
_QUOTED = re.compile(r"""(?<!\\)\\++(?=["'/])""")


def suspect_text(text):
    """전송할 원문과 JSON 등에서 문자를 이스케이프한 표기를 모두 검사한다."""
    if _sensitive(text):
        return True
    if "\\" not in text and "%" not in text:
        return False
    decoded = text
    if "\\u" in decoded or "\\x" in decoded or "%" in decoded:
        decoded = _ESCAPE.sub(lambda m: chr(int(m[1] or m[2], 16)), decoded)
    if "\\" in decoded:
        decoded = _QUOTED.sub("", decoded)
    return decoded != text and _sensitive(decoded)


_LEADING_AT = re.compile(r"""[rRbBuU]{0,2}(?:"{3}|'{3}|["'])(?=@)""")


def _python_syntax(text):
    """주소로 오인하는 첨자 연산자와 문자열 시작 기호만 검사 사본에서 구별한다."""
    if ("::" not in text or "[" not in text) and '"@' not in text and "'@" not in text:
        return text
    subscript, previous = [], None
    colons, openings = set(), set()
    row, offset = 1, 0

    def position(line, column):
        nonlocal row, offset
        while row < line:
            offset = text.index("\n", offset) + 1
            row += 1
        return offset + column

    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.ERRORTOKEN:
                return text
            if token.type in (tokenize.NL, tokenize.COMMENT):
                continue
            if token.type == tokenize.STRING:
                # 괄호 안에서 앞 문자열과 이어지거나 연산자가 붙은 값은 주소 일부일 수 있다.
                independent = (not previous or previous.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)
                               or previous.string in ("(", "[", "{", ",", ":", "="))
                if independent and (start := _LEADING_AT.match(token.string)):
                    openings.add(position(*token.start) + start.end() - 1)
            if token.type == tokenize.OP:
                if token.string in ("[", "(", "{"):
                    target = previous and previous.end == token.start and (
                        previous.type == tokenize.NAME and not keyword.iskeyword(previous.string)
                        or previous.string in ("]", ")"))
                    subscript.append(token.string == "[" and target)
                elif token.string in ("]", ")", "}"):
                    if not subscript:
                        return text
                    subscript.pop()
                elif subscript and subscript[-1] and token.string == previous.string == ":":
                    colons.add(position(*previous.start))
            previous = token
    except (SyntaxError, tokenize.TokenError, ValueError):
        return text
    if subscript:
        return text
    if openings:
        text = re.sub(r"""["'](?=@)""", lambda m: " " if m.start() in openings else m[0], text)
    if not colons:
        return text

    def hide(match):
        value = match[0]
        if value.count(":") == 2 and "::" in value and match.start() + value.index("::") in colons:
            return value.replace("::", "  ")
        return value

    return _ADDRESS.sub(hide, text)


def check_content(content, *, local_only=False, code_path=""):
    if len(content) > MAX_INPUT_BYTES:
        return Finding.LARGE
    if b"\0" in content:
        return Finding.BINARY
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Finding.ENCODING
    if not local_only and code_path.endswith((".py", ".pyi")):
        text = _python_syntax(text)
    screen = credentials_present if local_only else suspect_text
    if screen(text):
        return Finding.SENSITIVE
    return None
