"""현재 콘솔을 자식에게 연결하고 종료까지 기다리는 Windows 실행 경계."""

import signal
import subprocess


def run_console(command, cwd, *, input_text=None, stdout=None, stderr=None):
    """입출력, 환경과 종료 코드를 보존한다. 시간 제한이나 자동 재시도는 없다."""
    previous = {}
    try:
        # 자식도 같은 콘솔의 중단 신호를 받는다. 부모만 먼저 종료하지 않는다.
        # SIG_IGN은 자식의 Ctrl+C까지 끌 수 있으므로 Python 콜백으로 처리한다.
        for event in (signal.SIGINT, signal.SIGBREAK):
            previous[event] = signal.signal(event, lambda *_: None)
        child = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE if input_text is not None else None,
                                 stdout=stdout, stderr=stderr,
                                 text=input_text is not None, encoding="utf-8" if input_text is not None else None)
        if input_text is not None:
            child.communicate(input_text)
            return child.returncode
        return child.wait()
    finally:
        for event, handler in previous.items():
            signal.signal(event, handler)
