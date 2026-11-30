"""명령과 내부 기능이 함께 사용하는 사용자 설명 가능한 오류."""


class Problem(Exception):
    """호출자가 설명과 종료 상태로 바꿀 수 있는 확인 실패."""

    def __init__(self, reason, message, code=1):
        super().__init__(message)
        self.reason = reason
        self.code = code
