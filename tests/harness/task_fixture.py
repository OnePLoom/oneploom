"""대화 선택과 작업의 판본을 구별하고, 실제 Windows 파일을 연결한 결과까지 확인한다."""

from contextlib import redirect_stdout
import io
import json
import os
import time
from unittest.mock import patch
from uuid import UUID, uuid4

from oneploom.harness import FOLLOWUP_HANDLER, bundle, followup
from tests.projects.fixtures import ConnectedFixture


class TaskFixture(ConnectedFixture):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf-8")
        handler = self.root / FOLLOWUP_HANDLER
        handler.parent.mkdir()
        handler.write_bytes(bundle.assets()[FOLLOWUP_HANDLER])
        self.folder = self.root / ".oneploom/followup"
        self.folder.mkdir()
        self.a, self.b = str(uuid4()), str(uuid4())

    def call(self, mode, *, session=None, **data):
        session = self.a if session is None else session
        with patch.dict(os.environ, CODEX_THREAD_ID=session, CODEX_SESSION_ID=session), \
                patch("sys.stdin", io.StringIO(json.dumps(data))), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(followup.run(self.root, mode), 0)
        return json.loads(out.getvalue())

    def create(self, title, note, *, session=None, **options):
        base = self.call("list", session=session)["base"]
        return self.call("create", session=session, base=base, title=title, note=note, **options)

    def select(self, key, *, session=None):
        base = self.call("list", session=session)["base"]
        return self.call("select", id=key, session=session, base=base)

    def event(self, session=None, turn=None, **options):
        if turn is None:
            turn = UUID(int=(time.time_ns() // 1_000_000 << 80) | (7 << 76) | (2 << 62))
        return dict(hook_event_name="PreCompact", trigger="auto", session_id=session or self.a, turn_id=str(turn),
                    cwd=str(self.root)) | options

    def compact(self, session, *, turn=None, **options):
        return self.call("pre-compact", session=session, **self.event(session, turn, **options))
