"""시험 프로세스만 지정된 반영 경계에서 멈춘다. 부모가 해당 PID를 종료한다."""

from contextlib import ExitStack
import json
from pathlib import Path
import re
import sys
import threading
from unittest.mock import patch
import winreg

from oneploom.installation import execution, maintenance
from oneploom.installation.planning import pending_plan
from oneploom.installation.store import RegistrationJournal
from tests.installation.fixtures import isolated_locations, redirected_registry


def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    registry = config["registry"]
    if re.fullmatch(r"Software\\OnepLoom\\Tests\\[a-f0-9]{32}", registry) is None:
        raise ValueError("only a test registry key is allowed")
    area = Path(config["area"])
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry, access=winreg.KEY_ALL_ACCESS) as key:
        with redirected_registry(key), isolated_locations(area / "Data", area / "Programs"), ExitStack() as stack:
            def stop_after(function):
                def call(*args, **kwargs):
                    result = function(*args, **kwargs)
                    (area / "worker-ready").write_text(config["boundary"], encoding="utf-8")
                    threading.Event().wait()
                    return result
                return call

            if config["boundary"] == "path":
                stack.enter_context(patch.object(execution, "write_user_path", stop_after(execution.write_user_path)))
            elif config["boundary"] == "complete":
                stack.enter_context(patch.object(RegistrationJournal, "complete", stop_after(RegistrationJournal.complete)))
            elif config["boundary"] == "cleanup":
                stack.enter_context(patch.object(maintenance, "_remove_before", stop_after(maintenance._remove_before)))
            else:
                raise ValueError("unknown crash boundary")
            plan = pending_plan(area / "Programs" / "OnepLoom")
            if plan is None:
                raise ValueError("missing prepared test plan")
            execution.execute_registration(plan)


if __name__ == "__main__":
    main()
