"""현재 작업의 처리량과 확인된 완료를 전달한다. 서로 다른 작업의 비율은 합산하지 않는다."""


class TaskProgress:
    def __init__(self, callback):
        self._callback = callback
        self._label = None
        self._counts = (None, None)

    def update(self, label, completed=None, total=None):
        self._label = label
        self._counts = (completed, total)
        if self._callback is not None:
            self._callback(label, completed, total)

    def complete(self):
        """실행 또는 재사용 검증이 끝난 현재 작업만 완료한다."""
        if self._label is None:
            raise ValueError("No installation task to complete.")
        if self._counts[0] != self._counts[1]:
            raise ValueError("Installation step has unfinished items.")
        if self._callback is not None:
            self._callback(self._label, *self._counts, finished=True)
        self._label = None
        self._counts = (None, None)
