"""작업 관측을 터미널 한 줄 또는 일반 텍스트로 표시한다. 파일/DB 상태는 소유하지 않는다."""

import os
import threading
import time
import unicodedata

from ..errors import Problem


REFRESH_SECONDS = 0.2
BAR_WIDTH = 20
BLOCKS = " ▏▎▍▌▋▊"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _supports_unicode(output):
    try:
        (BLOCKS + SPINNER + "░").encode(getattr(output, "encoding", None) or "ascii")
    except (UnicodeError, LookupError):
        return False
    return True


def fit_line(text, width):
    """화면 제어 문자를 제거하고 한글의 표시 폭을 포함해 한 줄로 제한한다."""
    result, used = [], 0
    for char in text:
        if unicodedata.category(char).startswith("C"):
            char = " "
        size = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + size > width:
            break
        result.append(char)
        used += size
    return "".join(result), used


class Progress:
    """최대 초당 5회 갱신하며, 질문이나 자식 TUI 전에 with 범위를 끝낸다."""

    def __init__(self, output, *, enabled=True):
        self.output = output
        self.enabled = enabled
        self.interactive = output.isatty() and os.environ.get("TERM") != "dumb" and not os.environ.get("CI")
        self._unicode = self.interactive and _supports_unicode(output)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._error = None
        self._label = None
        self._counts = None
        self._finished = False
        self._started = None
        self._frame = 0
        self._width = 0

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        with self._lock:
            try:
                if self._label is not None and self._error is None:
                    self._write("중단" if kind else "미완료")
            except (OSError, ValueError, UnicodeError) as failure:
                self._error = failure
        # 작업 자체가 실패했으면 원래 오류를 출력 오류로 덮지 않는다.
        if kind is None:
            self._check_output()

    def update(self, label, completed=None, total=None, *, finished=False):
        if not self.enabled:
            return
        if (completed is None) != (total is None) or (total is not None and not 0 <= completed <= total):
            raise ValueError("Invalid observed progress.")
        if finished and total is not None and completed != total:
            raise ValueError("Unconfirmed installation step.")
        self._check_output()
        label = fit_line(label, len(label) * 2)[0]
        with self._lock:
            try:
                if label != self._label:
                    if self._label is not None:
                        self._write("미완료")
                    self._label = label
                    self._started = time.monotonic()
                    self._counts = None if total is None else (completed, total)
                    self._finished = finished
                    self._frame = 0
                    # 비대화형에서는 시작과 결과만 남긴다. 짧은 대화형 단계는 결과만 남긴다.
                    if not self.interactive and not finished:
                        self._write()
                else:
                    self._counts = None if total is None else (completed, total)
                    self._finished = finished
                if finished:
                    self._write("완료")
                    self._label = None
                elif self.interactive and self._thread is None:
                    self._thread = threading.Thread(target=self._refresh, name="oneploom-progress", daemon=True)
                    self._thread.start()
            except (OSError, ValueError, UnicodeError) as failure:
                self._error = failure
        self._check_output()

    def _check_output(self):
        if self._error is not None:
            raise Problem("progress_output_failed", "진행 상태를 출력하지 못했습니다. 반영된 작업과 복구 기록은 보존합니다. "
                          "터미널 출력을 확인한 뒤 같은 명령으로 현재 상태를 확인해 주세요.", 3) from self._error

    def _refresh(self):
        while not self._stop.wait(REFRESH_SECONDS):
            with self._lock:
                if self._label is None:
                    continue
                try:
                    self._write()
                except (OSError, ValueError, UnicodeError) as failure:
                    self._error = failure
                    return

    def _percentage(self):
        if self._finished:
            return 100
        if self._counts is not None and self._counts[1]:
            # 마지막 항목 뒤의 검사까지 끝났다는 완료 통지를 기다린다.
            return min(self._counts[0] * 100 // self._counts[1], 99)
        return None

    def _bar(self, width):
        # 정수 퍼센트 대신 실제 수량으로 부분 칸을 채우되 완료 통지 전에는 99%까지만 표시한다.
        steps = len(BLOCKS) - 1 if self._unicode else 1
        capacity = width * steps
        if self._finished:
            units = capacity
        else:
            completed, total = self._counts
            units = min(completed * capacity // total, capacity * 99 // 100)
        full, partial = divmod(units, steps)
        filled = (BLOCKS[-1] if self._unicode else "=") * full
        if partial:
            filled += BLOCKS[partial]
        return filled + ("░" if self._unicode else " ") * (width - len(filled))

    def _write(self, status=None):
        elapsed = int(time.monotonic() - self._started)
        counts = ""
        if self._counts is not None:
            completed, total = self._counts
            counts = f" {completed}/{total}개"
            if status == "완료" and completed != total:
                status = "미완료"
        minutes, seconds = divmod(elapsed, 60)
        duration = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
        timing = f" ({duration})" if elapsed else ""
        percentage = self._percentage()
        prefix = f"{percentage:3d}% " if percentage is not None else ""
        if self.interactive and percentage is None and not status:
            frames = SPINNER if self._unicode else "|/-\\"
            prefix = f"{frames[self._frame % len(frames)]}    "
        text = f"  {prefix}{self._label}:{counts} {status or '진행 중'}{timing}"
        if self.interactive:
            try:
                width = max(1, os.get_terminal_size(self.output.fileno()).columns - 1)
            except (OSError, ValueError):
                width = 79
            bar_size = max(0, min(BAR_WIDTH, width - fit_line(text, width * 2)[1] - 3))
            if bar_size and percentage is not None:
                text += f" [{self._bar(bar_size)}]"
            self._frame += 1
            if status:
                # 진행 줄을 지운 뒤 최종 결과를 줄바꿈한다. 긴 결과와 오류는 생략하지 않는다.
                self.output.write("\r" + " " * min(self._width, width) + "\r" + text + "\n")
                self._width = 0
            else:
                line, size = fit_line(text, width)
                self.output.write("\r" + line + " " * max(0, min(self._width, width) - size))
                self._width = size
        else:
            self.output.write(text + "\n")
        self.output.flush()
