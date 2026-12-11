"""부모 시험이 만든 상태에서 DB 제거 직후만 멈추는 자식 프로세스."""

from pathlib import Path
import sys
import threading
from unittest.mock import patch

from oneploom.state import handoff_cleanup


def main():
    target, marker = map(Path, sys.argv[1:])
    remove = handoff_cleanup._remove
    def stop(source, name, entry):
        remove(source, name, entry)
        if name == "state.db":
            marker.write_text("removed", encoding="utf-8")
            threading.Event().wait()
    with patch.object(handoff_cleanup, "_remove", side_effect=stop):
        handoff_cleanup.cleanup_handoff(target)


if __name__ == "__main__":
    main()
