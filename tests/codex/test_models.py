"""실제 조회 프로세스에 합성 응답을 주고 모델 선택/실패/인증 경계를 확인한다."""

from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.codex.discovery import CodexInstallation, InstallationKind
from oneploom.codex.models import read_model_catalog, select_model
from oneploom.codex.options import RuntimeOptions
from oneploom.errors import Problem


SERVER = '''
import json,sys
from pathlib import Path
scenario=json.loads(Path(sys.argv[1]).read_text())
for line in sys.stdin:
    request=json.loads(line)
    with Path(sys.argv[2]).open('a') as log:log.write(json.dumps(request)+'\\n')
    if 'id' not in request:continue
    method=request['method']
    if method=='initialize':result={}
    elif method=='account/read':result=scenario['account']
    elif method=='config/read':result={'config':scenario['config']}
    elif method=='configRequirements/read':result={'requirements':scenario.get('requirements')}
    elif method=='modelProvider/list':
        if 'provider_error' in scenario:
            print(json.dumps({'id':request['id'],'error':{'code':scenario['provider_error']}}),flush=True)
            continue
        result={'defaultProviderId':'example'}
    elif method=='thread/read':result={'thread':scenario['thread']}
    elif method=='model/list':
        cursor=request['params']['cursor']
        result=scenario['pages'][int(cursor or 0)]
        if result=='error':
            print(json.dumps({'id':request['id'],'error':{'code':-32601,'message':'private host detail'}}),flush=True)
            continue
    else:raise RuntimeError('unexpected method')
    print(json.dumps({'id':request['id'],'result':result}),flush=True)
'''


def model(identifier="model-a", **values):
    return {"id": identifier, "model": identifier + "-backend", "displayName": identifier,
            "hidden": False, "isDefault": True, "defaultReasoningEffort": "future-effort",
            "supportedReasoningEfforts": [{"reasoningEffort": "future-effort", "description": ""}], **values}


@unittest.skipUnless(os.name == "nt", "Windows Codex 모델 조회")
class ModelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-models-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve(strict=True)
        self.script = self.root / "server.py"
        self.script.write_text(SERVER, encoding="utf-8")
        self.scenario, self.log = self.root / "scenario.json", self.root / "requests.jsonl"
        self.installation = CodexInstallation(InstallationKind.NATIVE, Path(sys.executable),
                                             (sys.executable, "-B", "-u", str(self.script), str(self.scenario), str(self.log)))
        self.options = RuntimeOptions((), (), None)
        self.data = {"account": {"requiresOpenaiAuth": True, "account": {"type": "chatgpt", "email": "private-value"}},
                     "pages": [{"data": [model()], "nextCursor": None}]}

    def read(self, **options):
        self.scenario.write_text(json.dumps(self.data), encoding="utf-8")
        return read_model_catalog(self.installation, self.root, self.options, **options)

    def requests(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def fails(self, reason):
        with self.assertRaises(Problem) as caught:
            self.read()
        self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn("private", str(caught.exception))

    def test_inherited_profile_mismatch_stops_before_starting_a_second_host(self):
        with patch.dict(os.environ, USERPROFILE=str(self.root), CODEX_HOME=""), \
                patch("oneploom.platforms.windows.paths._known_folder", return_value=self.root.parent):
            self.fails("codex_user_context_required")
        self.assertFalse(self.log.exists())

    def test_explicit_home_is_preserved_and_matching_profiles_still_query(self):
        with patch.dict(os.environ, USERPROFILE=str(self.root), CODEX_HOME=str(self.root)), \
                patch("oneploom.codex.models.profile_mismatch") as compare:
            self.assertTrue(self.read().models)
            compare.assert_not_called()
            self.assertEqual(os.environ["CODEX_HOME"], str(self.root))
        with patch.dict(os.environ, USERPROFILE=str(self.root), CODEX_HOME=""), \
                patch("oneploom.platforms.windows.paths._known_folder", return_value=self.root):
            self.assertTrue(self.read().models)

    def test_current_list_and_efforts_without_ai_or_account_details(self):
        result = self.read()
        self.assertEqual(result.authentication, "chatgpt")
        selected = select_model(result, "model-a", "future-effort")
        self.assertEqual(selected.model, "model-a-backend")
        self.assertNotIn("private-value", json.dumps(asdict(result)))
        requests = self.requests()
        self.assertEqual([item["method"] for item in requests], ["initialize", "initialized", "account/read", "model/list"])
        self.assertEqual(requests[2]["params"], {"refreshToken": False})

    def test_chat_uses_only_matching_thread_metadata_and_keeps_identity_private(self):
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        thread_id = "00000000-0000-7000-8000-000000000001"
        self.data["config"] = {"model": "other", "model_provider": None}
        self.data["thread"] = {"id": thread_id, "modelProvider": "example", "cwd": str(self.root),
                               "model": "model-a-backend", "reasoningEffort": "future-effort",
                               "status": {"type": "notLoaded"}}
        with patch.dict(os.environ, CODEX_THREAD_ID=thread_id):
            catalog = self.read(chat=True)
            terminal = self.read(defaults=True).context
            self.assertEqual(terminal.account_key, catalog.context.account_key)
            self.assertIsNone(terminal.thread_key)
            self.assertEqual(catalog.context.model, "model-a-backend")
            self.assertIn("저장", catalog.context.source)
            self.assertNotIn("private-value", str(catalog))
            self.assertNotIn(thread_id, str(catalog))
            self.assertNotIn("context", catalog.public())
            self.assertEqual(next(r["params"] for r in self.requests() if r["method"] == "thread/read"),
                             {"threadId": thread_id, "includeTurns": False})
            self.data["thread"]["status"]["type"] = "active"
            self.assertIn("현재 대화", self.read(chat=True).context.source)
            self.data["account"]["account"]["email"] = "different"
            self.assertNotEqual(catalog.context.thread_key, self.read(chat=True).context.thread_key)
            self.data["thread"]["modelProvider"] = "other"
            with self.assertRaises(Problem) as caught:
                self.read(chat=True)
            self.assertEqual(caught.exception.reason, "chat_mismatch")

    def test_only_an_older_terminal_can_continue_without_provider_discovery(self):
        self.data.update(config={}, provider_error=-32601)
        self.assertIsNone(self.read(defaults=True).context.thread_key)
        for chat, result in ((True, -32601), (False, -32603)):
            self.data["provider_error"] = result
            with self.subTest(chat=chat), self.assertRaises(Problem):
                self.read(defaults=True, chat=chat)
        self.data["config"]["model_provider"] = "configured"
        self.assertTrue(self.read(defaults=True).context.account_key)

    def test_terminal_ignores_thread_and_respects_managed_and_explicit_defaults(self):
        self.data["config"] = {"model": "other", "model_reasoning_effort": "low"}
        self.data["requirements"] = {"models": {"newThread": {"model": "managed", "modelReasoningEffort": "high"}}}
        context = self.read(defaults=True).context
        self.assertEqual((context.model, context.effort), ("managed", "high"))
        self.options = RuntimeOptions((), ('--config=model="other"',), None)
        context = self.read(defaults=True).context
        self.assertEqual((context.model, context.effort), ("other", "low"))
        self.assertNotIn("thread/read", [r["method"] for r in self.requests()])

    def test_all_pages_and_hidden_filter_with_extra_fields(self):
        self.data["pages"] = [
            {"data": [model(extra="new-field"), {"hidden": True}], "nextCursor": "1"},
            {"data": [model("model-b", isDefault=False)], "nextCursor": None, "futureField": True},
        ]
        result = self.read()
        self.assertEqual([item.id for item in result.models], ["model-a", "model-b"])
        queries = [item for item in self.requests() if item["method"] == "model/list"]
        self.assertEqual([item["params"] for item in queries],
                         [{"includeHidden": False, "cursor": None}, {"includeHidden": False, "cursor": "1"}])

    def test_no_login_does_not_list_or_change_authentication(self):
        self.data["account"]["account"] = None
        self.fails("codex_login_required")
        self.assertEqual(self.requests()[-1]["method"], "account/read")

    def test_provider_without_openai_auth_is_not_forced_to_login(self):
        self.data["account"] = {"requiresOpenaiAuth": False, "account": None}
        self.assertIsNone(self.read().authentication)

    def test_api_auth_is_not_reported_as_subscription(self):
        self.data["account"]["account"] = {"type": "apiKey"}
        self.assertEqual(self.read().authentication, "apiKey")

    def test_invalid_account_does_not_continue(self):
        for account in ({}, {"requiresOpenaiAuth": "false", "account": None},
                        {"requiresOpenaiAuth": True, "account": []}):
            with self.subTest(account=account):
                self.data["account"] = account
                self.fails("codex_auth_invalid")

    def test_failed_later_page_does_not_return_partial_list(self):
        self.data["pages"] = [{"data": [model()], "nextCursor": "1"}, "error"]
        self.fails("codex_query_unsupported")

    def test_cursor_cycle_and_missing_completion_are_rejected(self):
        for pages in ([{"data": [model()]}], [{"data": [], "nextCursor": "1"}, {"data": [], "nextCursor": "1"}],
                      [{"data": [model()], "nextCursor": 1}]):
            with self.subTest(pages=pages):
                self.data["pages"] = pages
                self.fails("codex_models_invalid")

    def test_empty_list_and_changed_duplicate_are_not_selected(self):
        self.data["pages"][0]["data"] = []
        self.fails("codex_models_empty")
        self.data["pages"][0]["data"] = [model(), model(displayName="different")]
        self.fails("codex_models_changed")

    def test_malformed_entries_fail_without_using_remaining_models(self):
        for item in ({"hidden": "false"}, model(displayName="\x1b[2J"),
                     model(supportedReasoningEfforts=[{}]), model(defaultReasoningEffort="unavailable")):
            with self.subTest(item=item):
                self.data["pages"][0]["data"] = [model(), item]
                self.fails("codex_models_invalid")

    def test_saved_model_and_effort_require_current_selection(self):
        result = self.read()
        for identifier, effort, reason in (("removed", "future-effort", "codex_model_selection_required"),
                                           ("model-a", "removed", "codex_effort_selection_required")):
            with self.assertRaises(Problem) as caught:
                select_model(result, identifier, effort)
            self.assertEqual(caught.exception.reason, reason)

    def test_models_without_reasoning_controls_are_supported(self):
        self.data["pages"][0]["data"] = [model(supportedReasoningEfforts=[], defaultReasoningEffort=None)]
        result = self.read()
        self.assertEqual(select_model(result, "model-a", None).efforts, ())

    def test_profile_and_query_settings_are_kept(self):
        self.options = RuntimeOptions((), ("--config", "model_provider=\"existing\""), "chosen")
        self.read()
        # 별도 프로세스의 인자를 기록하도록 실행 경로를 감싼다. 설정을 빼는 재시도는 없다.
        from unittest.mock import patch
        from oneploom.codex.models import MetadataSession
        with patch("oneploom.codex.models.MetadataSession", wraps=MetadataSession) as session:
            self.read()
        self.assertEqual(session.call_args.kwargs["arguments"],
                         ("--config", "model_provider=\"existing\"", "--profile", "chosen"))
