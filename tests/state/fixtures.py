"""공통 저장 경계를 사용하는 작은 단위 fixture의 빈 인계 목록.

제품 인계의 구조/관계 검증은 제품 SQL을 생성하는 통합 검사에서 수행한다.
이 테이블은 인계가 없는 상태의 접근 경계만 제공한다.
"""


def empty_handoffs(db):
    db.execute("CREATE TABLE handoffs(attempt_id, state, target_json, payload_json, payload_sha256, "
               "receipt_id, receipt_json, source_confirmation_json, activated_at)")
