import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oneploom.codex.discovery import CodexInstallation, InstallationKind
from oneploom.codex.metadata import MetadataSession, resolve_session
from oneploom.codex.options import RuntimeOptions
from oneploom.errors import Problem
from oneploom.harness import host


SERVER = '''
import json,sys,time
from pathlib import Path
scenario=json.loads(Path(sys.argv[1]).read_text())
for line in sys.stdin:
    request=json.loads(line)
    with Path(sys.argv[2]).open('a') as log:log.write(json.dumps(request)+'\\n')
    if 'id' not in request:continue
    method=request['method']
    if method=='initialize':
        if scenario.get('behavior')=='boolean-id':
            print(json.dumps({'id':True,'result':{}}),flush=True)
            continue
        if scenario.get('stable_only') and request['params'].get('capabilities',{}).get('experimentalApi'):
            print(json.dumps({'id':request['id'],'error':{'code':-32600,'message':'experimental API not accepted'}}),flush=True)
            continue
        result={}
    elif method=='thread/read':result={'thread':scenario['thread']}
    elif method=='thread/list':
        pages=scenario['pages'];index=int(request['params'].get('cursor') or 0)
        result=pages[index]
    else:result=scenario.get('responses',{}).get(method,{})
    behavior=scenario.get('behavior') if method!='initialize' else None
    if behavior=='close':sys.exit(0)
    if behavior=='timeout':time.sleep(60)
    if behavior=='invalid':print('{bad',flush=True);continue
    if behavior=='request':print(json.dumps({'id':0,'method':'approval'}),flush=True);continue
    if behavior=='wrong-id':print(json.dumps({'id':999,'result':{}}),flush=True);continue
    if behavior=='error':print(json.dumps({'id':request['id'],'error':{'code':-32601,'message':'secret'}}),flush=True);continue
    print(json.dumps({'method':'notification','params':{}}),flush=True)
    print(json.dumps({'id':request['id'],'result':result}),flush=True)
'''


@unittest.skipUnless(os.name == "nt", "실제 Windows 조회 프로세스")
class MetadataTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-metadata-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"; self.root.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        self.other = self.base / "other"; self.other.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.other)], check=True, capture_output=True)
        self.script = self.base / "server.py"; self.script.write_text(SERVER, encoding="utf-8")
        self.scenario, self.log = self.base / "scenario.json", self.base / "log.jsonl"
        self.id = "00000000-0000-4000-8000-000000000001"
        self.second = "00000000-0000-4000-8000-000000000002"
        self.thread = {"id": self.id, "cwd": str(self.root), "name": "chosen"}
        self.save(thread=self.thread)
        self.installation = CodexInstallation(InstallationKind.NATIVE, Path(sys.executable),
                                             (sys.executable, "-B", "-u", str(self.script), str(self.scenario), str(self.log)))
        self.options = RuntimeOptions((), (), None)

    def save(self, **values):
        self.scenario.write_text(json.dumps(values), encoding="utf-8")

    def requests(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def fails(self, reason, selected="chosen"):
        with self.assertRaises(Problem) as error:
            resolve_session(self.installation, self.root, selected, self.options)
        self.assertEqual(error.exception.reason, reason)
        self.assertNotIn("secret", str(error.exception))

    def test_id_reads_metadata_without_list_or_turns(self):
        self.assertEqual(resolve_session(self.installation, self.root, self.id, self.options), self.id)
        requests = self.requests()
        self.assertEqual([r['method'] for r in requests], ["initialize", "initialized", "thread/read"])
        self.assertEqual(requests[-1]['params'], {"threadId": self.id, "includeTurns": False})

    def test_installation_omits_params_only_for_the_policy_query(self):
        self.save(responses={"config/read": {"config": {}},
                             "configRequirements/read": {"requirements": {"allowManagedHooksOnly": True}}})
        with self.assertRaises(Problem) as denied:
            host.check_installation(self.installation.command, self.root, (), {})
        self.assertEqual(denied.exception.reason, "hooks_conflict")
        settings, policy = self.requests()[2:]
        self.assertEqual(settings["method"], "config/read")
        self.assertEqual(settings["params"], {"cwd": str(self.root), "includeLayers": False})
        self.assertEqual(policy["method"], "configRequirements/read")
        self.assertNotIn("params", policy)

    def test_stable_server_supports_id_and_name_without_experimental_opt_in(self):
        self.save(stable_only=True, thread=self.thread,
                  pages=[{"data": [self.thread], "nextCursor": None}])
        for selected in (self.id, "chosen"):
            with self.subTest(selected=selected):
                self.assertEqual(resolve_session(self.installation, self.root, selected, self.options), self.id)

    def test_additive_metadata_fields_do_not_change_selected_thread(self):
        self.save(thread={**self.thread, "additionalMetadata": {"version": 2}},
                  pages=[{"data": [{**self.thread, "extra": True}], "nextCursor": None,
                          "additionalResult": "retained by host"}])
        self.assertEqual(resolve_session(self.installation, self.root, "chosen", self.options), self.id)

    def test_nested_same_project_is_accepted(self):
        nested = self.root / "nested"; nested.mkdir()
        self.save(thread={**self.thread, "cwd": str(nested)})
        self.assertEqual(resolve_session(self.installation, self.root, self.id, self.options), self.id)

    def test_other_project_and_wrong_id_are_rejected(self):
        self.save(thread={**self.thread, "cwd": str(self.other)})
        self.fails("session_project_mismatch", self.id)
        self.save(thread={**self.thread, "id": self.second})
        self.fails("codex_thread_invalid", self.id)

    def test_missing_or_relative_thread_location_is_not_current_project(self):
        for value in (".", "C:relative", "missing", None):
            self.save(thread={**self.thread, "cwd": value})
            self.fails("codex_thread_invalid", self.id)

    def test_all_name_pages_are_checked_before_read(self):
        self.save(thread=self.thread, pages=[{"data": [{**self.thread, "name": "chosen-more"}], "nextCursor": "1"},
                                            {"data": [self.thread], "nextCursor": None}])
        self.assertEqual(resolve_session(self.installation, self.root, "chosen", self.options), self.id)
        requests = self.requests()
        self.assertEqual(sum(r['method'] == 'thread/list' for r in requests), 2)
        self.assertTrue(all(r['params']['useStateDbOnly'] for r in requests if r['method'] == 'thread/list'))

    def test_name_ambiguity_across_pages_is_not_newest_match(self):
        self.save(thread=self.thread, pages=[{"data": [self.thread], "nextCursor": "1"},
                                            {"data": [{**self.thread, "id": self.second}], "nextCursor": None}])
        self.fails("session_selection_required")
        self.assertFalse(any(r['method'] == 'thread/read' for r in self.requests()))

    def test_missing_name_is_unknown_not_global_absence(self):
        self.save(pages=[{"data": [], "nextCursor": None}])
        self.fails("session_selection_required")

    def test_invalid_or_repeated_cursor_does_not_finish_incomplete_list(self):
        for pages in ([{"data": []}], [{"data": [], "nextCursor": "0"}]):
            self.save(pages=pages)
            self.fails("codex_thread_invalid")

    def test_changed_name_is_rechecked_at_read(self):
        self.save(thread={**self.thread, "name": "renamed"}, pages=[{"data": [self.thread], "nextCursor": None}])
        self.fails("codex_thread_changed")

    def test_failed_closed_and_unexpected_protocol_never_become_success(self):
        for behavior, reason in (("close", "codex_query_failed"), ("invalid", "codex_query_invalid"),
                                 ("request", "codex_query_requires_action"), ("wrong-id", "codex_query_invalid"),
                                 ("boolean-id", "codex_query_invalid"),
                                 ("error", "codex_query_unsupported")):
            with self.subTest(behavior=behavior):
                self.save(behavior=behavior, thread=self.thread)
                self.fails(reason, self.id)

    def test_timeout_stops_only_owned_query_process(self):
        self.save(behavior="timeout")
        host = MetadataSession(self.installation.command, self.root, timeout=.1)
        with self.assertRaises(Problem) as error:
            with host:
                host.request("config/read", {})
        self.assertEqual(error.exception.reason, "codex_query_timeout")
        self.assertIsNotNone(host.child.poll())

    def test_profile_is_not_removed_to_make_query_succeed(self):
        options = RuntimeOptions((), ("--enable", "fixture"), "private")
        with patch("oneploom.codex.metadata.MetadataSession", side_effect=Problem("test", "stop")) as create:
            with self.assertRaises(Problem):
                resolve_session(self.installation, self.root, self.id, options)
        self.assertEqual(create.call_args.kwargs["arguments"], ("--enable", "fixture", "--profile", "private"))

    def test_empty_profile_is_preserved_for_the_hosts_diagnostic(self):
        options = RuntimeOptions((), (), "")
        with patch("oneploom.codex.metadata.MetadataSession", side_effect=Problem("test", "stop")) as create:
            with self.assertRaises(Problem):
                resolve_session(self.installation, self.root, self.id, options)
        self.assertEqual(create.call_args.kwargs["arguments"], ("--profile", ""))
