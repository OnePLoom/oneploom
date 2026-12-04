"""최초 기록 인계의 내용 기준. 전체 수신/활성화는 아직 수행하지 않는다."""

from contextlib import closing
import hashlib

from ..errors import Problem
from ..plans.validation import is_identifier
from .content import iter_database_content


def database_fingerprint(db, *, handoff_id):
    """준비된 인계 행 하나만 제외한 DB 지문을 반환하며 진행 기록에는 쓰지 않는다."""
    if not is_identifier(handoff_id):
        raise Problem("invalid_handoff_request", "내용을 고정할 인계 시도 식별자를 확인해 주세요.", 2)
    digest = hashlib.sha256()
    with closing(iter_database_content(db, handoff_id=handoff_id)) as records:
        for record in records:
            digest.update(record)
    return digest.hexdigest()
