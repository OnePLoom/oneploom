"""SQLite 연결 전에 검사할 파일 머리말. 제품 DB 형식 번호와 별개의 SQLite 규격이다.

https://www.sqlite.org/fileformat2.html#the_database_header
정의만 참고하며 SQLite 코드를 복제하지 않는다. 전체 DB 무결성 검사는 아니다.
"""

from enum import IntEnum
from struct import Struct

from ..errors import Problem


class _JournalFormat(IntEnum):
    ROLLBACK = 1
    WAL = 2


# SQLite 서명 16바이트, 페이지 크기 2바이트, 쓰기/읽기 형식 각 1바이트.
_PREFIX = Struct(">16sHBB")
_SIGNATURE = b"SQLite format 3\0"


def _check_header(stream):
    """WAL 등의 미지원 형식을 실제 SQLite 열기 전에 거부해 보조 파일 생성을 막는다."""
    try:
        content = stream.read(_PREFIX.size)
    except OSError as error:
        raise Problem("state_access_failed", "상태 DB의 머리말을 읽지 못했습니다. 원본을 보존해 주세요.") from error
    if len(content) != _PREFIX.size:
        raise Problem("state_database_failed", "상태 DB의 머리말이 없거나 불완전합니다. 기존 파일을 보존해 주세요.")
    signature, _, write_format, read_format = _PREFIX.unpack(content)
    if signature != _SIGNATURE:
        raise Problem("state_database_failed", "SQLite 상태 DB의 파일 형식을 확인할 수 없습니다. 원본을 보존해 주세요.")
    if write_format != _JournalFormat.ROLLBACK or read_format != _JournalFormat.ROLLBACK:
        raise Problem("unsupported_state_settings", "지원하는 rollback journal 파일 형식이 아닙니다. 자동 변환하거나 보조 파일을 만들지 않습니다.", 5)
