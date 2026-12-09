"""Windows 자식 프로세스를 실제 종료해 저장과 DB 기록 사이의 중단을 재현한다."""

import os
from pathlib import Path
import sys
from unittest.mock import patch

from oneploom.harness import installation
from oneploom.installation import editing


def main():
    root, target, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    plan = installation.read_installation(root)
    write = editing._write_body

    def interrupted(stream, path, content):
        if path.name == target:
            if phase == "partial":
                stream.write(content[:8])
                stream.truncate(8)
                stream.flush()
                os.fsync(stream.fileno())
            else:
                write(stream, path, content)
            os._exit(83)
        return write(stream, path, content)

    with patch.object(editing, "_write_body", interrupted):
        installation.apply(root, plan.reference(), evidence={"channel": "terminal", "response": "y"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
