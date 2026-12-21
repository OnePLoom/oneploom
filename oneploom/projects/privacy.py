"""Git 제출과 하네스 갱신·해제에서 제외할 개인 경로와 자격증명을 확인한다."""

import base64
from pathlib import Path
import re
import unicodedata


_PRIVATE_NAMES = frozenset({".git", ".oneploom", ".aws", ".ssh", ".gnupg", "secrets", ".secrets"})
_SECRET_NAMES = frozenset({"credentials", "credentials.json", "auth.json", "id_rsa", "id_ed25519",
                           ".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials", "id_ecdsa", "id_dsa"})
_SECRET_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")


# 프로필 이름의 순서와 무관하게 비밀 설정 원본은 본문을 열기 전에 제외한다.
_SECRET_CONFIG = re.compile(r"(?:^|[-_.])(?:secrets?|credentials?)(?:[-_.]|$)")
_CONFIG_SUFFIXES = frozenset({".yml", ".yaml", ".properties", ".toml", ".json", ".jsonc", ".ini",
                              ".cfg", ".conf", ".config", ".xml", ".env"})

# 헤더와 설정은 키를 직접 쓰거나 따옴표로 감싸고 대괄호로 접근할 수 있다.
_FIELD_END = r"""(?:["'](?:[ \t]*\])?)?(?:[*_`~]|</[\w:-]+>)*+\s*+"""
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
    r"(?:password|passwd|pwd|secret|token|auth(?:orization)?|client[ ._-]?secret|secret[ ._-]?access[ ._-]?key"
    r"|(?:api|private|secret|access)[ ._-]?key|access[ ._-]?key[ ._-]?id|session[ ._-]?cookie"
    r"|비밀[ \t]?번호|암호|(?:인증|접근|API)[ ._-]?(?:키|토큰))"
)
# 같은 필드가 표, 속성, 설정 이름에 나타날 때 구분자와 대소문자 경계를 똑같이 쓴다.
_KEY_START = r"(?-i:(?<=[a-z0-9])(?=[A-Z]))"
_QUALIFIED = rf"(?:[a-z0-9]++[._-])*(?:[a-z0-9]+{_KEY_START})?{_KEY}"
# 비밀 전용 리소스와 구분자로 나눈 표는 키와 값이 다른 줄에 있을 수 있다.
_SECRET_RESOURCE = re.compile(r"""\bkind["']?\s*:\s*["']?Secret\b""", re.IGNORECASE)
_LABEL = r"""[\w ."'<>\[\]*`~-]"""
_HEADER = re.compile(
    rf"""(?:^|(?<=[:#|]))[ \ufeff>/]*+({_LABEL}*+[,;\t](?:{_LABEL}|[,;\t])*+)\r?$""", re.MULTILINE,
)
_PRIVATE_COLUMN = re.compile(
    rf"""(?:^|[,;\t|])[ \ufeff"`'*_~\[]*+{_QUALIFIED}["`'*_~ \]]*+(?=[,;\t|]|\r?$)""",
    re.IGNORECASE,
)
# 표 앞의 인용·주석 기호와 설명을 제외한다. 인접한 행만 같은 표로 본다.
_PIPE_ROW = re.compile(r"^(?:[^\n|:]++:)?[ \t\ufeff>#/]*+(.*\|.*)$", re.MULTILINE)
_DIVIDER = re.compile(r"\|?[ \t]*+:?-++:?[ \t]*+(?:\|[ \t]*+:?-++:?[ \t]*+)*+\|?")
# 구분자와 camelCase 경계에서만 이름을 찾는다. 따옴표 안의 첫 기호도 값의 일부다.
_ASSIGNMENT = re.compile(
    rf"""(?:--(?:[a-z0-9]+[._-])*{_KEY}[ \t]+|(?-i:-D){_KEY}=|<{_KEY}>\s*+(?!<)|"""
    rf"""(?:^|[^a-z0-9]|{_KEY_START})(?P<key>{_KEY}){_FIELD_END}[:=]\s*+)"""
    r"""(?P<quoted>(?:["]{3}|'{3})\s*+|["'][ \t]*)?(?=[^\s"'])""",
    re.IGNORECASE,
)
_NAME = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_CALL = re.compile(rf"token[ \t]*=[ \t]*[A-Za-z_]\w*\.{_NAME}\((?:[ \t]*{_NAME}(?:,[ \t]*{_NAME})*)?[ \t]*\)"
                   r"[ \t]*(?=;|\r?$)", re.MULTILINE)
_VARIABLE = r"\$\{[a-zA-Z_][a-zA-Z_0-9]*\}"
_ENVIRONMENT = re.compile(_VARIABLE + r"""(?:["'](?=\s*+(?:/?>|[,;)}\]]|$))|"""
                          r"""(?=[ \t]*\r?$|[ \t]+(?:#|//)|</))"""
                          r"""|(?:os\.getenv\(\s*(['"])\w+\1\s*\)|os\.environ\[(['"])\w+\2\]|process\.env\.\w+)"""
                          r"[ \t]*(?=[,;)}]|\r?$)", re.MULTILINE)
_INLINE_VARIABLE = re.compile(_VARIABLE + r"(?=\s|`|$)")
_NULL_CHECK = re.compile(r"token[ \t]*==[ \t]*null\b")
_LOOP = re.compile(rf"token[ \t]*:[ \t]*{_NAME}[ \t]*\)")
# 설정의 필드 이름과 실제 값이 따로 놓인 경우를 속성 순서와 무관하게 읽는다.
_MEMBER = re.compile(
    r"""(?<![\w.-])(name|key|value)["']?[ \t]*[:=]\s*+(?P<quote>["']?)[ \t]*+"""
    r"""|(?P<boundary>[<>]|\}\s*+,?\s*+\{|\n[ \t]*-(?=\s))""", re.IGNORECASE,
)
_CREDENTIAL_NAME = re.compile(rf"""{_QUALIFIED}(?=["',\s/>}}]|$)""", re.IGNORECASE)
_ELEMENT_VALUE = re.compile(r"\s*+(?:<value\b[^<>]*+>\s*+)?(?=[^<\s]|<!\[CDATA\[)", re.IGNORECASE)
_PROPERTY = re.compile(r"^[ \t\f]*+([^\s:=#!]+)[ \t\f]++(?=[^\s:=])", re.MULTILINE)
_PROPERTY_BLOCK = re.compile(
    r"^ {0,3}(`{3,}|~{3,})[ \t]*[\w.-]*properties\b[^\n]*\n(.*?)(?=^ {0,3}\1|\Z)", re.I | re.M | re.S,
)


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


def _named_credential(text):
    """이름과 리터럴 값이 한 레코드에 있을 때만 보류한다. 값 대신 참조만 둘 수도 있다."""
    named = literal = False
    for member in _MEMBER.finditer(text):
        end = member.end()
        if member["boundary"]:
            if named and member[0] == ">" and text[end-2] != "/" and _ELEMENT_VALUE.match(text, end):
                return True
            named = literal = False
        elif member[1].lower() == "value":
            if end < len(text) and text[end] != member["quote"] and not _ENVIRONMENT.match(text, end):
                literal = True
        elif _CREDENTIAL_NAME.match(text, end):
            named = True
        if named and literal:
            return True
    return False


def _properties(text):
    """java.util.Properties에서 이어진 줄과 공백 구분자를 일반 대입 표기로 읽는다."""
    logical = re.sub(r"\\(?:\r\n?|\n)[ \t\f]*", "", text)
    return _PROPERTY.sub(r"\1=", logical)


def _basic_credentials(value):
    """RFC 7617의 user-pass는 디코딩하면 반드시 구분자를 포함한다. 헤더는 별도로 검사한다."""
    try:
        return b":" in base64.b64decode(value + "===")
    except ValueError:
        return False


def _token_expression(text, match):
    if match["key"] != "token":
        return False
    start = match.start("key")
    if _NULL_CHECK.match(text, start):
        return True
    if text[match.start():start] in (".", "_", "-"):
        return False
    if _CALL.match(text, start):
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


def credentials_present(text, *, markdown=False):
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
    if _SECRET_RESOURCE.search(text) or any(_PRIVATE_COLUMN.search(row[1]) for row in _HEADER.finditer(text)):
        return True
    if _private_table(text) or _named_credential(text):
        return True
    # 문서 안에서 공백만으로 키와 값을 구분하는 규칙은 설정 예시 안에만 적용한다.
    for block in _PROPERTY_BLOCK.finditer(text):
        logical = _properties(block[2])
        if any(not _ENVIRONMENT.match(logical, m.end()) for m in _ASSIGNMENT.finditer(logical)):
            return True
    for item in _PROPERTY.finditer(text):
        if ("." in item[1] and _CREDENTIAL_NAME.fullmatch(item[1])
                and not _ENVIRONMENT.match(text, item.end())):
            return True
    for match in _CREDENTIALS.finditer(text):
        if match["basic"] is None or _basic_credentials(match["basic"]):
            return True
    for match in _ASSIGNMENT.finditer(text):
        if _token_expression(text, match):
            continue
        if _ENVIRONMENT.match(text, match.end()):
            continue
        # 로컬 지침의 문장 안에서는 따옴표 없는 변수 참조가 줄 중간에 끝날 수 있다.
        if markdown and not match["quoted"] and _INLINE_VARIABLE.match(text, match.end()):
            continue
        return True
    return False
