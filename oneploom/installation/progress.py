"""설치 작업이 확인한 단계 완료를 모은다. 시간이나 함수 호출 수를 추정하지 않는다."""


class StepProgress:
    def __init__(self, callback, total):
        if total <= 0:
            raise ValueError("Installation steps must be positive.")
        self._callback = callback
        self._total = total
        self._completed = 0
        self._label = None
        self._counts = (None, None)

    def update(self, label, completed=None, total=None):
        self._label = label
        self._counts = (completed, total)
        if self._callback is not None:
            self._callback(label, completed, total, steps=(self._completed, self._total))

    def complete(self, count=1):
        """실행 또는 재사용 검증이 끝난 단계만 집계한다."""
        if self._label is None or not 1 <= count <= self._total - self._completed:
            raise ValueError("Invalid completed installation steps.")
        if self._counts[0] != self._counts[1]:
            raise ValueError("Installation step has unfinished items.")
        self._completed += count
        if self._callback is not None:
            self._callback(self._label, *self._counts, steps=(self._completed, self._total), finished=True)
        self._label = None
        self._counts = (None, None)
