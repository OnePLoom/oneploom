"""실제 별도 Windows 프로세스의 소유/종료를 조정하는 시험 보조."""

from contextlib import contextmanager
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading


SOURCE = Path(__file__).resolve().parents[3]
CHILD = """
from pathlib import Path
import sys
from oneploom.errors import Problem
from oneploom.platforms.windows.ownership import directory_ownership
try:
    with directory_ownership(Path(sys.argv[1])) as abandoned:
        print(f'acquired:{abandoned}', flush=True)
        if sys.argv[2] == 'hold':
            sys.stdin.readline()
except Problem as error:
    print(error.reason, flush=True)
"""


def probe_directory(path):
    result = subprocess.run([sys.executable, "-B", "-u", "-c", CHILD, str(path), "probe"],
                            cwd=SOURCE, capture_output=True, text=True, encoding="utf8",
                            env=os.environ | {"PYTHONIOENCODING": "utf-8"}, timeout=20, check=True)
    return result.stdout.strip()


@contextmanager
def held_directory(path):
    # 20초는 고장 난 시험 자식을 회수하는 경계이며 제품의 실행 제한이 아니다.
    child = subprocess.Popen([sys.executable, "-B", "-u", "-c", CHILD, str(path), "hold"],
                             cwd=SOURCE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf8",
                             env=os.environ | {"PYTHONIOENCODING": "utf-8"})
    ready = queue.Queue()
    reader = threading.Thread(target=lambda: ready.put(child.stdout.readline()), daemon=True)
    reader.start()
    try:
        line = ready.get(timeout=20).strip()
        if line != "acquired:False":
            raise AssertionError(f"시험 소유 준비 실패: {line}")
        yield child
    finally:
        if child.poll() is None:
            try:
                child.communicate("\n", timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=20)
        else:
            child.communicate(timeout=20)
        reader.join(timeout=20)
