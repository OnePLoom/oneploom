"""원격 등록을 다시 보내지 않고 확인된 단계에서 이어가는지 검사한다."""

from io import StringIO
import json
import os
from subprocess import CompletedProcess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.github import boards, client, issues
from tests.projects.fixtures import ConnectRequestFixture


TEMPLATE = {"filename": "change.md", "title": "[Change] ", "body": "## Goal",
            "type": {"id": "type"}, "labels": {"nodes": [{"id": "label"}]}, "assignees": None}
REPO = {"id": "repo", "nameWithOwner": "team/code", "visibility": "PUBLIC", "isArchived": False,
        "viewerCanCreateIssues": True, "hasIssuesEnabled": True, "isBlankIssuesEnabled": True,
        "forms": None, "issueTemplates": [TEMPLATE]}
REQUEST = {"repo": "team/code", "role": "code", "title": "[Change] title", "body": "## Goal\nDetails"}
ISSUE = {"id": "issue", "number": 3, "url": "https://github.com/team/code/issues/3",
         "title": REQUEST["title"], "body": REQUEST["body"], "author": {"login": "author"}, "state": "OPEN"}


class ResponseTests(unittest.TestCase):
    def test_issue_settings_explain_a_failed_lookup_but_never_make_it_succeed(self):
        disabled = dict(REPO, hasIssuesEnabled=False, issue=None)
        cases = (
            (disabled, 1, True, "issues_disabled"),
            (disabled, 0, False, "issues_disabled"),
            (dict(disabled, nameWithOwner="other/code"), 1, True, "issue_repository"),
            (dict(REPO, hasIssuesEnabled=None, issue=ISSUE), 0, False, "issue_repository"),
            (dict(REPO, issue=ISSUE), 0, True, "github_unavailable"),
            (dict(REPO, issue=ISSUE), 1, False, "github_unavailable"),
            (dict(REPO, issue=None), 0, False, "issue_missing"),
        )
        with patch.object(client.os, "get_exec_path", return_value=[os.getcwd()]), \
                patch.object(client.Path, "is_file", return_value=True), patch.object(client.subprocess, "run") as run:
            for repo, code, errors, reason in cases:
                with self.subTest(code=code, reason=reason):
                    response = {"data": {"repository": repo}}
                    if errors:
                        response["errors"] = [{"message": "remote details"}]
                    run.return_value = CompletedProcess([], code, json.dumps(response).encode())
                    with self.assertRaises(Problem) as error:
                        issues.lookup("team/code", 3)
                    self.assertEqual(error.exception.reason, reason)
                    self.assertNotIn("remote details", str(error.exception))
            reply = {"data": {"repository": dict(REPO, issue=ISSUE)}}
            run.return_value = CompletedProcess([], 0, json.dumps(reply).encode())
            self.assertEqual(issues.lookup("team/code", 3)["issue"], ISSUE)
            self.assertEqual(run.call_count, len(cases) + 1)
            self.assertIn("hasIssuesEnabled", json.loads(run.call_args.kwargs["input"])["query"])


class TemplateTests(unittest.TestCase):
    def test_template_metadata_or_free_form_only_when_allowed(self):
        draft, _ = issues._draft(REPO, REQUEST)
        self.assertEqual((draft["labelIds"], draft["issueTypeId"]), (["label"], "type"))
        for templates in ([], [dict(TEMPLATE, body=" ")]):
            repo = dict(REPO, issueTemplates=templates)
            self.assertIn("확인 조건", issues._draft(repo, dict(REQUEST, body=""))[0]["body"])
            with self.assertRaises(Problem):
                issues._draft(dict(repo, isBlankIssuesEnabled=False), dict(REQUEST, body=""))

    def test_ambiguous_or_unfilled_template_and_invalid_input(self):
        forms = {"entries": [{"name": "change.yml"}]}
        for repo, request in ((dict(REPO, forms=forms), REQUEST), (dict(REPO, issueTemplates=[TEMPLATE]*2), REQUEST),
                              (REPO, dict(REQUEST, template="missing")), (REPO, dict(REQUEST, body="## Goal")),
                              (REPO, dict(REQUEST, body="file:///private"))):
            with self.assertRaises(Problem):
                issues._draft(repo, request)
        for fields in ({"number": True}, {"project": "other"}, {"number": 3, "title": "ambiguous"}):
            with self.assertRaises(Problem):
                issues._request("-", StringIO(json.dumps({"role": "code", "repo": "team/code", **fields})))

    def test_board_addition_and_automatic_enrollment_do_not_replace_fields(self):
        repo = dict(REPO, issue=ISSUE)
        project = {"id": "p", "title": "Board", "url": "url", "closed": False, "public": True, "viewerCanUpdate": True}
        item = {"id": "i", "isArchived": False, "project": {"id": "p"}}

        def membership(*items):
            return {"viewer": {"login": "user"}, "project": project,
                    "issue": dict(ISSUE, repository=REPO,
                                  projectItems={"nodes": list(items), "pageInfo": {"hasNextPage": False}})}

        with patch.object(client, "graphql", return_value=membership()) as query:
            terminal = boards.attach(repo, "p", None)[0]
            preview = boards.attach(repo, "p", None, structured=True)[0]
            plan = preview["plan"]
            self.assertEqual(terminal["plan"], plan)
            self.assertNotIn(plan, preview["message"])
            self.assertIn(plan, terminal["message"])
            with self.assertRaises(Problem):
                boards.attach(dict(repo, visibility="PRIVATE"), "p", plan)
            changed = membership()
            changed["issue"]["repository"] = dict(REPO, visibility="PRIVATE")
            query.return_value = changed
            with self.assertRaises(Problem) as restricted:
                boards.attach(repo, "p", plan)
            self.assertEqual(restricted.exception.reason, "project_changed")
            self.assertNotIn(boards.ADD, [call.args[0] for call in query.call_args_list])
            query.side_effect = [membership(), {"addProjectV2ItemById": {"item": item}}, membership(item),
                                 membership(item), membership(dict(item, isArchived=True))]
            self.assertEqual(boards.attach(repo, "p", plan)[0]["status"], "added")
            self.assertEqual(boards.attach(repo, "p", plan)[0]["status"], "existing")
            with self.assertRaises(Problem):
                boards.attach(repo, "p", plan)
            self.assertEqual(sum(c.args[0] == boards.ADD for c in query.call_args_list), 1)

        added = {"addProjectV2ItemById": {"item": item}}
        missing_page = membership(item)
        missing_page["issue"]["projectItems"]["pageInfo"]["hasNextPage"] = True
        for after in (dict(membership(), issue=None), membership(dict(item, project=None)), missing_page,
                      membership(dict(item, id="other")), membership(dict(item, isArchived=True)), membership()):
            with self.subTest(after=after), patch.object(
                    client, "graphql", side_effect=[membership(), added, after, membership(item)]) as query:
                with self.assertRaises(Problem) as error:
                    boards.attach(repo, "p", plan)
                self.assertEqual(error.exception.reason, "project_pending")
                self.assertEqual(boards.attach(repo, "p", plan)[0]["status"], "existing")
                self.assertEqual(sum(c.args[0] == boards.ADD for c in query.call_args_list), 1)

        for lost in ({"addProjectV2ItemById": None}, Problem("github_unavailable", "응답 유실")):
            with patch.object(client, "graphql", side_effect=[membership(), lost, membership(item)]) as query:
                self.assertEqual(boards.attach(repo, "p", plan)[0]["status"], "existing")
                self.assertEqual([c.args[0] for c in query.call_args_list], [boards.MEMBERSHIP, boards.ADD, boards.MEMBERSHIP])


@unittest.skipUnless(os.name == "nt", "Windows 작업 사본과 로컬 DB")
class IssueTests(ConnectRequestFixture, unittest.TestCase):
    def test_local_role_denies_writes_but_keeps_number_lookup(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_local_only VALUES('code')")
        base = SimpleNamespace(state_path=self.path)
        args = SimpleNamespace(input="-", apply=None, json=True)
        selected = {"repo": "team/code", "role": "code", "number": 3}
        with patch.object(issues.branches, "checkout", return_value=(None, "team/code")), \
                patch.object(issues, "lookup", return_value={"issue": ISSUE}) as read, \
                patch.object(client, "graphql") as query:
            for request in (REQUEST, dict(selected, project="team")):
                with self.assertRaises(Problem) as stopped:
                    issues.run(self.root, base, args, StringIO(json.dumps(request)))
                self.assertEqual(stopped.exception.reason, "git_local_only")
            read.assert_not_called()
            issues.run(self.root, base, args, StringIO(json.dumps(selected)))
            read.assert_called_once()
            query.assert_not_called()

    def test_issue_cannot_reference_private_companion(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_settings VALUES(1,1)")
            db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
        base = SimpleNamespace(state_path=self.path, review=SimpleNamespace(db_id=db_id))
        info = {"viewer": {"login": "author"}, "repository": dict(REPO, issues={"nodes": []})}
        peer = {"id": "notes", "nameWithOwner": "team/notes", "visibility": "PRIVATE"}
        data = dict(REQUEST, body="## Goal\nhttps://github.com/team/notes/issues/1")
        with patch.object(client, "graphql", return_value=dict(info, companion=peer)) as query, \
                patch.object(issues.drafts, "load_connection", return_value=SimpleNamespace(wiki_root=self.wiki)), \
                patch.object(issues.branches, "checkout", side_effect=[(None, "team/code"), (None, "team/notes")]):
            with self.assertRaises(Problem) as error:
                issues.run(self.root, base, SimpleNamespace(input="-", apply=None, json=True), StringIO(json.dumps(data)))
            self.assertEqual(error.exception.reason, "pr_private")
            query.assert_called_once()
            document, variables = query.call_args.args
            self.assertIn("issueTemplates", document)
            self.assertIn("companion:repository", document)
            self.assertEqual((variables["repository_name"], variables["companion_name"]), ("code", "notes"))
            self.assertNotIn(data["body"], str(variables))
            self.assertNotIn(issues.CREATE, [call.args[0] for call in query.call_args_list])
        data["body"] = "## Goal\nUpdate the release notes."
        with patch.object(client, "graphql", return_value=info) as query, \
                patch.object(issues.drafts, "load_connection", return_value=SimpleNamespace(wiki_root=self.wiki)), \
                patch.object(issues.branches, "checkout", side_effect=[
                    (None, "team/code"), (None, "team/notes"), (None, "team/code"), (None, "team/other")]):
            preview, _ = issues.run(self.root, base, SimpleNamespace(input="-", apply=None, json=True),
                                    StringIO(json.dumps(data)))
            self.assertIn("비공개", preview["message"])
            self.assertEqual(preview["draft"]["body"], data["body"])
            self.assertEqual(query.call_count, 1)
            self.assertNotIn("team/notes", json.dumps(preview))
            with self.assertRaises(Problem) as changed:
                issues.run(self.root, base, SimpleNamespace(input="-", apply=preview["plan"], json=True),
                           StringIO(json.dumps(data)))
            self.assertEqual(changed.exception.reason, "issue_plan_changed")
            self.assertNotIn(issues.CREATE, [call.args[0] for call in query.call_args_list])

    def test_real_database_guards_against_delayed_or_lost_response(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_settings VALUES(1,1)")
            db_id = db.execute("SELECT db_id FROM metadata").fetchone()[0]
        base = SimpleNamespace(state_path=self.path, review=SimpleNamespace(db_id=db_id))
        recent = []
        info = {"viewer": {"login": "author"}, "repository": dict(REPO, issues={"nodes": recent})}
        with patch.object(client, "graphql") as query, patch.object(issues.branches, "checkout", return_value=(None, "team/code")):
            def run(approval=None, *, structured=True):
                args = SimpleNamespace(input="-", apply=approval, json=structured)
                return issues.run(self.root, base, args, StringIO(json.dumps(REQUEST)))[0]

            query.return_value = info
            preview = run()
            plan = preview["plan"]
            terminal = run(structured=False)
            self.assertEqual(terminal["plan"], plan)
            self.assertEqual(terminal["message"].count(REQUEST["body"]), 1)
            self.assertNotIn(REQUEST["body"], preview["message"])
            self.assertEqual(preview["draft"]["body"], REQUEST["body"])
            with self.assertRaises(Problem):
                run("0"*64)
            query.side_effect = [info, Problem("interrupted", "응답 유실"), info]
            for expected in ("interrupted", "issue_ambiguous"):
                with self.assertRaises(Problem) as error:
                    run(plan)
                self.assertEqual(error.exception.reason, expected)
            recent.append(ISSUE)
            query.side_effect = [info, {"repository": dict(REPO, issue=ISSUE)}]
            self.assertEqual(run()["number"], 3)
            self.assertTrue(query.call_args.args[1]["content"])
            query.side_effect = [{"repository": dict(REPO, issue=ISSUE)}]
            by_number = {"repo": "team/code", "role": "code", "number": 3}
            current, _ = issues.run(self.root, base, SimpleNamespace(input="-", apply=None),
                                    StringIO(json.dumps(by_number)))
            self.assertEqual(current["number"], 3)
            self.assertFalse(query.call_args.args[1]["content"])
            self.assertEqual(sum(c.args[0] == issues.CREATE for c in query.call_args_list), 1)
