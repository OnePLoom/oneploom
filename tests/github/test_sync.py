"""실제 작업 사본과 원격 응답 대역을 조합해 저장, 유실과 재조회를 확인한다."""

from io import StringIO
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.github import branches, client, drafts, sync
from tests.harness.fixtures import prepare
from tests.projects.fixtures import ConnectRequestFixture
from oneploom.harness import installation


def target(role):
    return {"repo": "team/" + role, "visibility": "PUBLIC" if role == "code" else "PRIVATE",
            "id": role, "head": "review", "base": "main", "sha": role * 10, "base_sha": "a" * 40}


def pull(side, state="OPEN"):
    return {"headRepository": {"id": side["id"]}, "headRefOid": side["sha"], "baseRefOid": side["base_sha"],
            "headRefName": "review", "baseRefName": "main", "number": 3, "state": state, "isDraft": False,
            "reviewDecision": None, "mergeStateStatus": "UNKNOWN", "mergeCommit": None,
            "commits": {"nodes": [{"commit": {"oid": side["sha"], "statusCheckRollup": None}}]}}


class GitHubTests(unittest.TestCase):
    def test_check_without_number_does_not_request_template_bodies(self):
        side = target("code")
        repo = dict(side, nameWithOwner=side["repo"], pulls={"nodes": [pull(side)], "pageInfo": {"hasNextPage": False}})
        with patch.object(client, "graphql", return_value={"repository": repo}) as query:
            self.assertEqual(branches.observe(side, None)["state"], "open")
        document, variables = query.call_args.args
        self.assertIn("pullRequestTemplates @include(if:$templates)", document)
        self.assertFalse(variables["templates"])

    def test_missing_blank_and_ambiguous_templates(self):
        data = {"title": "변경 요약"}
        form = {"filename": "change.md", "body": "## 근거"}
        self.assertIn("미확인", drafts.draft(data, {"pullRequestTemplates": []})["body"])
        self.assertIn("변경 요약", drafts.draft(data, {"pullRequestTemplates": [dict(form, body="  ")]})["body"])
        templates = {"pullRequestTemplates": [form, dict(form, filename="other.md")]}
        for item in (data, dict(data, body="본문"), dict(data, template="missing.md")):
            with self.subTest(item=item), self.assertRaises(Problem):
                drafts.draft(item, templates)
        supplied = dict(data, body="## 근거\n확인", template="change.md")
        self.assertEqual(drafts.draft(supplied, templates)["body"], supplied["body"])

    def test_public_links_once_and_unrelated_private_references_are_blocked(self):
        contents = {"code": {"title": "작업", "body": "기준"}}
        issue = {"repo": "team/docs", "repo_id": "docs", "url": "https://github.com/team/docs/issues/8",
                 "visibility": "PUBLIC"}
        targets = {"code": target("code")}
        drafts.link_issue(targets, contents, issue)
        drafts.link_issue(targets, contents, issue)
        self.assertEqual(contents["code"]["body"].count(issue["url"]), 1)
        with self.assertRaises(Problem):
            drafts.link_issue(targets, contents, dict(issue, visibility="PRIVATE"))

    def test_no_disclosure_or_early_close(self):
        pair = {"code": target("code"), "wiki": target("private-notes")}
        pair["wiki"]["sha"] = "abcd1234" * 5
        drafts.check_pulls(None, pair, {"code": {"body": "https://github.com/team/code/issues/1", "title": "title"}})
        drafts.check_pulls(None, pair, {"code": {"body": "private-notes.example", "title": "다른 주소"}})
        for text in ("https://github.com/team/private-notes", "team%2FPrivate%2Dnotes", "Fixes #12",
                     "https://github.com/team/private-notes.git", "기존 team/private-notes.", "team/private-notes에서",
                     "private-notes.git", "private-notes#13", "private-notes@1234abc",
                     "ABCD123", "관련 변경 abcd1234", "기준 " + pair["wiki"]["base_sha"],
                     ".oneploom/state/state.db", "file:///local", "password=value"):
            with self.subTest(text=text), self.assertRaises(Problem):
                drafts.check_pulls(None, pair, {"code": {"body": text, "title": "title"}})
        with self.assertRaises(Problem):
            drafts.read_request("-", StringIO('{"code":{},"code":"unchanged","wiki":"local"}'))

    def test_foreign_fork_closed_and_racing_branch(self):
        side = target("code")
        active = pull(side)
        rows = [dict(active, headRepository={"id": "fork"})]
        repo = {"pulls": {"nodes": rows, "pageInfo": {"hasNextPage": False}}}
        self.assertIsNone(branches.find_pull(repo, side))
        rows.append(pull(side, "CLOSED"))
        with self.assertRaises(Problem):
            branches.find_pull(repo, side)
        rows.append(active)
        self.assertEqual(branches.find_pull(repo, side)["number"], 3)
        rows[-1] = dict(active, headRefOid="new")
        with self.assertRaises(Problem):
            branches.find_pull(repo, side)

    def test_pair_checks_older_private_revisions_locally(self):
        pair = {"code": target("code"), "wiki": target("private-notes")}
        pair["wiki"]["sha"] = "abcd1234" * 5
        wiki = SimpleNamespace(wiki_root="linked")
        with patch.object(drafts, "load_connection", return_value=wiki), \
                patch.object(drafts, "GitQuery") as query, patch.object(client, "graphql") as remote:
            git = query.return_value
            git.run.return_value.stdout = b""
            drafts.check_pulls("project", pair, {"code": {"body": "다른 변경", "title": "abcd1239"}})
            query.assert_called_once_with(wiki.wiki_root)
            prior = "bcdef012" * 5
            git.run.return_value.stdout = prior.encode()
            for ref in (prior, prior[:8]):
                with self.subTest(ref=ref), self.assertRaises(Problem) as error:
                    drafts.check_pulls("project", pair, {"code": {"body": ref, "title": "근거"}})
                self.assertEqual(error.exception.reason, "pr_private")
                git.run.assert_called_with("rev-parse", "--disambiguate=" + ref)
            remote.assert_not_called()

    def test_single_wiki_submission_only_checks_matching_code_references(self):
        git = unittest.mock.Mock()
        git.run.return_value.stdout = b"abcd1234\n"
        draft = {"title": "근거", "body": "https://github.com/team/other/pull/1"}
        with patch.object(branches, "checkout", return_value=(git, "team/source")), \
                patch.object(client, "graphql", return_value={"repository": None}) as query:
            drafts.check_companion(None, "wiki", "team/notes", draft)
            query.assert_not_called()
            for ref in ("team/source#1", "https://github.com/team/%73ource", "ABCD123"):
                with self.subTest(ref=ref), self.assertRaises(Problem) as error:
                    drafts.check_companion(None, "wiki", "team/notes", dict(draft, title=ref))
                self.assertEqual(error.exception.reason, "pr_private")
                self.assertEqual(query.call_args.args[1], {"owner": "team", "name": "source"})

    def test_checks_review_merge_and_commit_drift_are_independent(self):
        side = target("code")
        merged = pull(side, "MERGED")
        self.assertEqual(branches.review(side, merged)["state"], "unconfirmed")
        merged["mergeCommit"] = {"oid": "b" * 40}
        merged["baseRefOid"] = "updated"
        result = branches.review(side, merged)
        self.assertEqual(result["merge_sha"], "b" * 40)
        self.assertIsNone(result["checks"])
        self.assertIsNone(result["review"])
        self.assertEqual(result["state"], "merged")
        changed = branches.review(side, dict(merged, headRefOid="new"))
        self.assertEqual(changed["state"], "changed")
        self.assertIsNone(changed["merge_sha"])

    def test_pr_check_reports_ci_separately_from_lookup_success(self):
        side = target("code")
        active = pull(side)
        commit = active["commits"]["nodes"][0]["commit"]
        args = SimpleNamespace(check=1)
        cases = (("FAILURE", "CI 실패", "로그"), ("ERROR", "CI 오류", "원인"),
                 ("EXPECTED", "CI 대기", "시작"), ("PENDING", "CI 진행 중", "다시 확인"),
                 (None, "CI 미확인", "필요한 검사"), ("UNKNOWN", "CI 미확인", "필요한 검사"),
                 ("SUCCESS", "CI 집계 성공", "검토 조건"))
        saved = ({"code": side}, {"code": 3}, None)
        with patch.object(sync.records, "read", return_value=saved), \
                patch.object(branches, "checkout", return_value=(None, side["repo"])), \
                patch.object(client, "repository", return_value=dict(side, pullRequest=active)) as lookup:
            for state, guidance, action in cases:
                with self.subTest(state=state):
                    commit["statusCheckRollup"] = {"state": state} if state else None
                    result, code = sync.synchronize(None, None, args, None)
                    self.assertEqual((code, result["status"], result["pulls"]["code"]["checks"]), (0, "review", state))
                    self.assertIn(guidance, result["message"])
                    self.assertIn(action, result["message"])
                    self.assertNotIn("직접 병합하세요", result["message"])
            self.assertEqual(lookup.call_count, len(cases))
            active.update(headRefOid="updated", reviewDecision="APPROVED", mergeStateStatus="CLEAN")
            commit.update(oid="updated", statusCheckRollup={"state": "SUCCESS"})
            result, code = sync.synchronize(None, None, args, None)
            self.assertEqual((code, result["status"]), (3, "incomplete"))
            self.assertNotIn("CI 집계 성공", result["message"])
            self.assertNotIn("APPROVED", result["message"])
            changed = result["pulls"]["code"]
            self.assertEqual((changed["number"], changed["state"]), (3, "changed"))
            self.assertIsNone(changed["checks"])
            self.assertIsNone(changed["review"])
            self.assertIsNone(changed["mergeability"])

    def test_conflict_is_reported_once_even_if_ci_passes_or_the_base_has_moved(self):
        result = {}
        for role in ("code", "wiki"):
            side = target(role)
            pr = dict(pull(side), mergeStateStatus="DIRTY")
            pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = {"state": "SUCCESS"}
            result[role] = branches.review(side, pr)
        report, code = sync._report(1, result, None)
        self.assertEqual((code, report["reason"]), (3, "pr_conflict"))
        self.assertEqual(report["message"].count("⚠️ "), 1)
        self.assertIn("이어서 진행해", report["message"])
        self.assertIn("CI 집계 성공", report["message"])
        pr.update(mergeStateStatus="DRAFT", mergeable="CONFLICTING", baseRefOid="new")
        changed = branches.review(side, pr)
        self.assertEqual(changed["state"], "changed")
        self.assertIsNone(changed["checks"])
        self.assertIn("⚠️ ", sync._report(1, {"wiki": changed}, None)[0]["message"])

    def test_issue_lookup_does_not_replace_pull_or_check_results(self):
        saved = ({"code": target("code"), "wiki": target("wiki")}, {"code": 3, "wiki": 3},
                 {"url": "https://github.com/team/code/issues/8"})
        merged = {"state": "merged", "checks": "FAILURE"}
        unreadable = Problem("pr_identity", "다른 저장소")
        moved = Problem("pr_remote_changed", "원격 주소 변경")

        def check(code, wiki):
            with patch.object(sync.records, "read", return_value=saved), \
                    patch.object(sync, "_observe", side_effect=[code, wiki]), \
                    patch.object(sync, "_issue", side_effect=Problem("issues_disabled", "이슈 기능이 꺼져 있습니다.")):
                result, exit_code = sync._check(None, None, 1)
            self.assertEqual((exit_code, result["status"], result["issue_reason"]), (3, "incomplete", "issues_disabled"))
            self.assertNotIn(saved[2]["url"], json.dumps(result))
            self.assertIn("이슈 기능", result["message"])
            return result

        result = check(merged, merged)
        self.assertEqual(result["reason"], "issues_disabled")
        self.assertEqual(result["pulls"], {"code": merged, "wiki": merged})
        self.assertIn("병합", result["message"])
        self.assertIn("CI 실패", result["message"])
        self.assertNotIn("변경된 PR", result["message"])

        result = check(merged, unreadable)
        self.assertEqual(result["pulls"]["code"], merged)
        self.assertEqual(result["pulls"]["wiki"]["reason"], "pr_identity")
        self.assertIn("다른 저장소", result["message"])

        result = check(moved, unreadable)
        self.assertIn("원격 주소 변경", result["message"])
        self.assertIn("다른 저장소", result["message"])

    def test_reconciliation_does_not_guess_between_matching_pull_requests(self):
        side = target("code")
        closed = pull(side, "CLOSED")
        rows = [closed]
        repo = dict(side, pulls={"nodes": rows, "pageInfo": {"hasNextPage": False}})
        with patch.object(client, "repository", return_value=repo):
            self.assertEqual(branches.observe(side, None)["state"], "closed")
            rows.append(dict(pull(side), number=4))
            with self.assertRaises(Problem) as error:
                branches.observe(side, None)
            self.assertEqual(error.exception.reason, "pr_ambiguous")
        self.assertEqual(branches.review(side, dict(closed, commits={"nodes": []}))["state"], "unconfirmed")

    def test_resume_needs_one_remaining_repository_and_the_original_work(self):
        request = {"code": {"repo": "team/code", "base": "main", "title": "제안"}, "wiki": "unchanged", "resume": 1}
        for override in ({"resume": True}, {"resume": 0}, {"resume": -1}, {"wiki": "local"},
                         {"wiki": dict(request["code"])}, {"issue": {"role": "code", "number": 1, "repo": "team/code"}}):
            with self.subTest(override=override), self.assertRaises(Problem):
                drafts.read_request("-", StringIO(json.dumps(request | override)))

    def test_bad_remote_version_and_empty_branch_stop_before_writing(self):
        git = unittest.mock.Mock()
        git.ready_head.return_value = "head"
        git.run.return_value = SimpleNamespace(stdout=b"head\n", returncode=0)
        remote = {"head": {"target": {"oid": "old"}}, "base": {"target": {"oid": "base"}}}
        with patch.object(branches, "checkout", return_value=(git, "team/code")), \
                patch.object(client, "repository", return_value=remote), patch.object(client, "create") as create:
            for sha, reason in (("old", "pr_head_changed"), ("head", "pr_empty")):
                remote["head"]["target"]["oid"] = sha
                with self.assertRaises(Problem) as error:
                    branches.prepare(None, {"repo": "team/code", "base": "main"}, role="code")
                self.assertEqual(error.exception.reason, reason)
            create.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows 작업 사본과 로컬 DB")
class WorkTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.base_plan = prepare(self.root)
        installation.apply(self.root, self.base_plan.reference(), evidence=self.evidence)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_settings VALUES(1,1)")
        self.pulls = {}
        self.created = []
        self.request = {r: {"repo": target(r)["repo"], "base": "main", "title": "검토", "body": "사용자 입력"}
                        for r in ("code", "wiki")}

    def repository(self, role):
        item = target(role)
        return {"id": role, "visibility": item["visibility"], "pullRequestTemplates": [],
                "pulls": {"nodes": [self.pulls[role]] if role in self.pulls else [], "pageInfo": {"hasNextPage": False}},
                "pullRequest": self.pulls.get(role)}

    def prepare_branch(self, directory, item, *, role):
        self.assertEqual(role, item["repo"].split("/")[1])
        return target(role), self.repository(role)

    def create(self, side, title, body):
        role = side["id"]
        self.assertEqual(body, "사용자 입력")
        self.created.append(role)
        self.pulls[role] = pull(side)
        if role == "wiki":
            raise Problem("response_lost", "응답 유실", 3)
        return 3

    def run_request(self, *, apply=None, check=None, structured=True):
        args = SimpleNamespace(input="-", apply=apply, check=check, json=structured)
        with patch.object(branches, "prepare", side_effect=self.prepare_branch), \
                patch.object(branches, "checkout", side_effect=lambda p: (None, "team/code" if p == self.root else "team/wiki")), \
                patch.object(client, "repository", side_effect=lambda name, **kwargs: self.repository(name.split("/")[1])), \
                patch.object(client, "create", side_effect=self.create):
            return sync.synchronize(self.root, self.base_plan, args, StringIO(json.dumps(self.request)))

    def test_preview_keeps_the_body_once_and_the_same_plan_in_both_formats(self):
        self.request["code"]["body"] = "공개한 코드 설명"
        preview, _ = self.run_request()
        terminal, _ = self.run_request(structured=False)
        self.assertEqual(preview["plan"], terminal["plan"])
        for role in ("code", "wiki"):
            body = self.request[role]["body"]
            self.assertEqual(preview["create"][role]["body"], body)
            self.assertEqual(json.dumps(preview, ensure_ascii=False).count(body), 1)
            self.assertEqual(terminal["message"].count(body), 1)
        self.assertFalse(self.created)

    def test_review_an_ordinary_word_without_publishing_or_looking_up_the_text(self):
        for scope in (self.request["wiki"], "unchanged"):
            self.request["wiki"] = scope
            self.request["code"]["body"] = "WIKI 문법 예시를 보완했습니다."
            with patch.object(client, "graphql") as query:
                preview, _ = self.run_request()
                self.assertEqual(preview["create"]["code"]["body"], self.request["code"]["body"])
                self.assertIn("비공개", preview["message"])
                query.assert_not_called()
        self.assertFalse(self.created)

    def test_earlier_database_allows_status_but_never_assumes_a_missing_number_is_unsent(self):
        targets = {name: target(name) for name in ("code", "wiki")}
        with self.tx(write=True) as db:
            db.execute("DROP TABLE pr_requests")
            db.execute("INSERT INTO pr_work(targets,code_number) VALUES(?,3)", (json.dumps(targets),))
        self.pulls["code"] = pull(targets["code"])
        before = self.path.read_bytes()
        recent, = sync.records.recent(self.base_plan)
        self.assertEqual((recent["code"], recent["wiki"]), (3, None))
        self.assertEqual(recent["reason"], "pr_history_unavailable")
        status, code = self.run_request(check=recent["work"])
        self.assertEqual((code, status["pulls"]["code"]["number"]), (3, 3))
        self.assertEqual(status["pulls"]["wiki"]["state"], "unconfirmed")
        self.assertEqual(status["reason"], "pr_history_unavailable")
        self.assertNotIn("이어서 요청", status["message"])
        for apply in (None, "a" * 64):
            with self.assertRaises(Problem) as blocked:
                self.run_request(apply=apply)
            self.assertEqual(blocked.exception.reason, "pr_history_unavailable")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.created)

    def test_response_loss_retry_partial_merge_and_history(self):
        preview, _ = self.run_request()
        self.assertFalse(self.created)
        self.request["code"]["title"] = "다른 제목"
        with self.assertRaises(Problem):
            self.run_request(apply=preview["plan"])
        self.assertFalse(self.created)
        preview, _ = self.run_request()
        interrupted, code = self.run_request(apply=preview["plan"])
        self.assertEqual((code, interrupted["reason"]), (3, "response_lost"))
        # GitHub가 요청을 처리했지만 아직 목록에 보이지 않을 수 있다.
        hidden = self.pulls.pop("wiki")
        with self.assertRaises(Problem) as pending:
            self.run_request()
        self.assertEqual(pending.exception.reason, "pr_pending")
        self.assertIn(f"--check {interrupted['work']}", str(pending.exception))
        self.assertEqual(self.run_request(check=interrupted["work"])[0]["status"], "incomplete")
        with patch.dict(self.request, code="unchanged"), self.assertRaises(Problem) as single:
            self.run_request()
        self.assertEqual(single.exception.reason, "pr_pending")
        self.pulls["wiki"] = hidden
        retry, _ = self.run_request()
        self.assertEqual(set(retry["reuse"]), {"code", "wiki"})
        result, code = self.run_request(apply=retry["plan"])
        self.assertEqual((code, result["work"]), (0, interrupted["work"]))
        self.assertEqual(self.created, ["code", "wiki"])
        for role, status in (("code", "partial"), ("wiki", "merged")):
            self.pulls[role].update(state="MERGED", mergeCommit={"oid": role})
            self.assertEqual(self.run_request(check=result["work"])[0]["status"], status)
        self.pulls["wiki"]["headRefOid"] = "changed"
        self.assertEqual(self.run_request(check=result["work"])[0]["status"], "incomplete")
        with self.tx() as db:
            rows = db.execute("SELECT targets,code_number,wiki_number FROM pr_work").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("사용자 입력", rows[0][0])
        self.assertEqual(rows[0][1:], (3, 3))

    def test_lost_number_is_observed_after_merge_without_writing_on_check(self):
        plan = self.run_request()[0]["plan"]
        work = self.run_request(apply=plan)[0]["work"]
        self.assertEqual(self.run_request(check=work)[0]["status"], "review")
        self.pulls["wiki"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = {"state": "FAILURE"}
        for role, status in (("code", "partial"), ("wiki", "merged")):
            self.pulls[role].update(state="MERGED", mergeCommit={"oid": role})
            result = self.run_request(check=work)[0]
            self.assertEqual(result["status"], status)
            self.assertIn("코드 CI 미확인", result["message"])
            self.assertIn("WIKI CI 실패", result["message"])
        self.assertEqual(result["pulls"]["wiki"]["number"], 3)
        self.assertEqual(sync.records.read(self.base_plan, work)[1]["wiki"], None)
        with self.assertRaises(Problem) as error:
            self.run_request()
        self.assertEqual(error.exception.reason, "pr_history")
        self.assertEqual(self.created, ["code", "wiki"])

    def test_missing_side_after_first_merge_keeps_the_pair_and_rechecks_versions(self):
        def publish(side, title, body):
            role = side["id"]
            self.created.append(role)
            self.pulls[role] = pull(side)
            return 3

        self.create = publish
        plan = self.run_request()[0]["plan"]
        with patch.object(branches, "observe", return_value={"state": "merged", "number": 3}):
            original = self.run_request(apply=plan)[0]
        self.pulls["code"].update(state="MERGED", mergeCommit={"oid": "first"})
        self.request.update(code="unchanged", resume=original["work"])
        resume = self.run_request()[0]
        self.assertEqual(list(resume["create"]), ["wiki"])
        self.assertEqual(resume["reuse"]["code"]["state"], "merged")
        self.assertNotIn("team/code", resume["create"]["wiki"]["body"])
        self.pulls["code"]["headRefOid"] = "changed"
        with self.assertRaises(Problem) as error:
            self.run_request(apply=resume["plan"])
        self.assertEqual(error.exception.reason, "pr_resume_unconfirmed")
        self.pulls["code"]["headRefOid"] = target("code")["sha"]
        with patch.object(self, "prepare_branch", return_value=(dict(target("wiki"), sha="changed"), self.repository("wiki"))):
            with self.assertRaises(Problem) as error:
                self.run_request(apply=resume["plan"])
            self.assertEqual(error.exception.reason, "pr_resume_changed")
        result = self.run_request(apply=resume["plan"])[0]
        self.assertEqual((result["work"], result["status"]), (original["work"], "partial"))
        self.pulls["wiki"].update(state="MERGED", mergeCommit={"oid": "second"})
        self.assertEqual(self.run_request(check=original["work"])[0]["status"], "merged")
        self.assertEqual(self.created, ["code", "wiki"])

    def test_missing_list_entry_cannot_replace_a_known_number(self):
        plan = self.run_request()[0]["plan"]
        interrupted = self.run_request(apply=plan)[0]
        self.assertEqual(interrupted["reason"], "response_lost")
        del self.pulls["code"]
        with self.assertRaises(Problem) as error:
            self.run_request()
        self.assertEqual(error.exception.reason, "pr_pending")
        self.assertEqual(self.created, ["code", "wiki"])
        self.assertEqual(sync.records.read(self.base_plan, interrupted["work"])[1]["code"], 3)

    def test_adding_another_repository_cannot_replace_a_confirmed_pull(self):
        with patch.dict(self.request, wiki="unchanged"):
            original = self.run_request(apply=self.run_request()[0]["plan"])[0]
        self.pulls["code"]["number"] = 4
        with self.assertRaises(Problem) as changed:
            self.run_request()
        self.assertEqual(changed.exception.reason, "pr_number_changed")
        self.assertIn(f"--check {original['work']}", str(changed.exception))
        self.assertEqual(self.created, ["code"])
        self.pulls["code"]["number"] = 3
        plan = self.run_request()[0]["plan"]
        self.run_request(apply=plan)
        self.assertEqual(self.created, ["code", "wiki"])

    def test_recovery_in_another_group_keeps_the_first_submission_identity(self):
        work = self.run_request(apply=self.run_request()[0]["plan"])[0]["work"]
        # WIKI 요청의 응답을 잃었다. 열려 있는 한 건이 원래 요청인지 아직 모른다.
        repo = self.repository("wiki")
        repo["pulls"]["nodes"].append(dict(pull(target("wiki"), "CLOSED"), number=4))
        with patch.dict(self.request, code="unchanged"):
            with patch.object(self, "prepare_branch", return_value=(target("wiki"), repo)), self.assertRaises(Problem) as ambiguous:
                self.run_request()
            self.assertEqual(ambiguous.exception.reason, "pr_ambiguous")
            plan = self.run_request()[0]["plan"]
            self.assertIsNone(sync.records.read(self.base_plan, work)[1]["wiki"])
            self.run_request(apply=plan)
        self.assertEqual(sync.records.read(self.base_plan, work)[1]["wiki"], 3)
        self.pulls["wiki"]["number"] = 4
        self.assertEqual(self.run_request(check=work)[0]["status"], "incomplete")
        with self.assertRaises(Problem) as changed:
            self.run_request()
        self.assertEqual(changed.exception.reason, "pr_number_changed")
        self.assertEqual(self.created, ["code", "wiki"])

    def test_unattempted_side_completed_separately_is_checked_by_number_without_writing(self):
        def publish(side, title, body):
            self.created.append(side["id"])
            self.pulls[side["id"]] = pull(side)
            if side["id"] == "code":
                raise Problem("response_lost", "응답 유실", 3)
            return 3

        self.create = publish
        original = self.run_request(apply=self.run_request()[0]["plan"])[0]["work"]
        self.assertEqual(self.created, ["code"])
        with patch.dict(self.request, code="unchanged"):
            self.run_request(apply=self.run_request()[0]["plan"])
        before = self.path.read_bytes()
        self.assertEqual(sync.records.recent(self.base_plan)[-1]["wiki"], 3)
        self.assertEqual(self.run_request(check=original)[0]["status"], "review")
        self.pulls["wiki"]["number"] = 4
        result, _ = self.run_request(check=original)
        self.assertEqual((result["status"], result["pulls"]["wiki"]["state"]), ("incomplete", "unconfirmed"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.created, ["code", "wiki"])

    def test_limit_cancels_pending_publication_but_keeps_results_and_the_other_role(self):
        preview, _ = self.run_request()
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_local_only VALUES('wiki')")
        with self.assertRaises(Problem) as blocked:
            self.run_request(apply=preview["plan"])
        self.assertEqual(blocked.exception.reason, "git_local_only")
        self.assertFalse(self.created)
        self.request["wiki"] = "same"
        with self.assertRaises(Problem) as combined:
            self.run_request()
        self.assertEqual(combined.exception.reason, "git_local_only")
        self.request["wiki"] = "local"
        plan = self.run_request()[0]["plan"]
        self.request["wiki"] = "unchanged"
        with self.assertRaises(Problem) as changed:
            self.run_request(apply=plan)
        self.assertEqual(changed.exception.reason, "pr_plan_changed")
        self.request["wiki"] = "local"
        sent, _ = self.run_request(apply=plan)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_local_only VALUES('code')")
        checked, _ = self.run_request(check=sent["work"])
        self.assertEqual(checked["pulls"]["code"]["number"], 3)
        self.assertEqual(self.created, ["code"])

    def test_restricting_one_side_after_a_lost_response_does_not_erase_or_resend_it(self):
        sent, _ = self.run_request(apply=self.run_request()[0]["plan"])
        with self.tx(write=True) as db:
            db.execute("INSERT INTO git_local_only VALUES('wiki')")
        actual, _ = self.run_request(check=sent["work"])
        self.assertEqual(actual["pulls"]["wiki"]["number"], 3)
        with self.assertRaises(Problem) as stopped:
            self.run_request()
        self.assertEqual(stopped.exception.reason, "git_local_only")
        self.request["wiki"] = "local"
        code, _ = self.run_request()
        self.assertEqual((code["create"], code["reuse"]["code"]["number"]), ({}, 3))
        self.assertEqual(self.created, ["code", "wiki"])

    def test_no_extra_pull_for_local_or_unchanged_wiki(self):
        for mode in ("unchanged", "local"):
            self.request["wiki"] = mode
            self.assertEqual(list(self.run_request()[0]["create"]), ["code"])
        self.request["wiki"] = "same"
        with self.assertRaises(Problem):
            self.run_request()
        with patch.object(sync, "load_connection", return_value=SimpleNamespace(wiki_root=self.root/"docs")):
            self.assertEqual(list(self.run_request()[0]["create"]), ["code"])
        self.assertFalse(self.created)

    def test_only_code_is_published_but_linked_wiki_becomes_private(self):
        self.request["wiki"] = "unchanged"
        self.request["code"]["body"] = "https://github.com/team/wiki/pull/3"
        peer = {"nameWithOwner": "team/wiki", "visibility": "PUBLIC"}
        with patch.object(client, "graphql", return_value={"repository": peer}):
            preview, _ = self.run_request()
            peer["visibility"] = "PRIVATE"
            with self.assertRaises(Problem) as error:
                self.run_request(apply=preview["plan"])
            self.assertEqual(error.exception.reason, "pr_private")
        self.assertFalse(self.created)

    def test_change_between_submissions_leaves_the_second_request_unsent_and_resumable(self):
        prepare = self.prepare_branch
        wiki = target("wiki")

        def live_branch(directory, item, *, role):
            side, repo = prepare(directory, item, role=role)
            return (dict(wiki) if role == "wiki" else side), repo

        def publish(side, title, body):
            role = side["id"]
            self.created.append(role)
            self.pulls[role] = pull(side)
            if role == "code":
                wiki["base_sha"] = "b" * 40
            return 3

        self.prepare_branch = live_branch
        self.create = publish
        plan = self.run_request()[0]["plan"]
        stopped, code = self.run_request(apply=plan)
        self.assertEqual(self.created, ["code"])
        self.assertEqual((code, stopped["status"], stopped["pulls"]["code"]["number"]), (3, "incomplete", 3))
        self.assertFalse(stopped["pulls"]["wiki"]["attempted"])
        self.assertIn("WIKI PR 생성 요청은 보내지 않았습니다", stopped["message"])
        self.assertIsNone(sync.records.submission(self.base_plan, target("wiki")))
        self.assertIsNone(sync.records.submission(self.base_plan, wiki))

        # 기준 변경을 다시 검토한 뒤에도 첫 PR은 그대로 사용한다.
        preview, _ = self.run_request()
        self.assertEqual(set(preview["create"]), {"wiki"})
        self.assertEqual(preview["targets"]["wiki"]["base_sha"], wiki["base_sha"])
        result, code = self.run_request(apply=preview["plan"])
        self.assertEqual((code, result["status"]), (0, "review"))
        self.assertEqual(self.created, ["code", "wiki"])

    def test_new_template_after_first_submission_requires_review_before_sending_the_second(self):
        repository = self.repository

        def with_new_template(role):
            repo = repository(role)
            if role == "wiki" and self.created:
                repo["pullRequestTemplates"] = [{"filename": "review.md", "body": "## 팀의 검토 항목"}]
            return repo

        self.repository = with_new_template
        preview, _ = self.run_request()
        stopped, code = self.run_request(apply=preview["plan"])
        self.assertEqual(self.created, ["code"])
        self.assertEqual((code, stopped["status"]), (3, "incomplete"))
        self.assertIsNone(sync.records.submission(self.base_plan, target("wiki")))
        self.request.update(code="unchanged", resume=stopped["work"])
        retry, _ = self.run_request()
        self.assertEqual(retry["reuse"]["code"]["number"], 3)
        self.assertEqual(set(retry["create"]), {"wiki"})

    def test_final_report_rechecks_first_pull_even_if_second_response_is_lost(self):
        publish = self.create

        def with_concurrent_change(side, title, body):
            if side["id"] == "wiki":
                self.pulls["code"].update(headRefOid="changed", mergeStateStatus="DIRTY")
            return publish(side, title, body)

        self.create = with_concurrent_change
        plan = self.run_request()[0]["plan"]
        result, code = self.run_request(apply=plan)
        self.assertEqual((code, result["reason"]), (3, "response_lost"))
        self.assertEqual(result["pulls"]["code"]["state"], "changed")
        self.assertEqual(result["message"].count("⚠️ 코드 PR"), 1)
        self.assertEqual(result["pulls"]["wiki"]["state"], "unconfirmed")
        self.assertTrue(result["pulls"]["wiki"]["attempted"])
        self.assertNotIn("보내지 않았습니다", result["message"])
        self.assertEqual(self.created, ["code", "wiki"])

    def test_merge_during_creation_does_not_complete_unpublished_pair(self):
        preview, _ = self.run_request()
        with patch.object(branches, "observe", return_value={"state": "merged", "number": 3}):
            result, code = self.run_request(apply=preview["plan"])
        self.assertEqual((code, result["status"]), (3, "incomplete"))
        self.assertEqual(result["pulls"]["wiki"]["state"], "unconfirmed")
        self.assertEqual(self.created, ["code"])

    def test_issue_change_invalidates_plan_and_private_link_stays_local(self):
        self.request["issue"] = {"role": "wiki", "repo": "team/wiki", "number": 8}
        issue = {"number": 8, "id": "i", "state": "OPEN", "url": "https://github.com/team/wiki/issues/8",
                 "title": "요구 확인", "body": "기준 검토"}
        repo = {"id": "wiki", "visibility": "PRIVATE", "issue": issue}
        self.pulls["wiki"] = pull(target("wiki"))
        with patch.object(sync.issues, "lookup", return_value=repo):
            preview, _ = self.run_request()
            self.assertNotIn("team/wiki", preview["create"]["code"]["body"])
            issue["body"] = "다른 기준"
            with self.assertRaises(Problem) as error:
                self.run_request(apply=preview["plan"])
            self.assertEqual(error.exception.reason, "pr_plan_changed")
            self.assertFalse(self.created)
            current, _ = self.run_request()
            result, _ = self.run_request(apply=current["plan"])
            self.assertEqual(result["issue"]["url"], issue["url"])
            self.assertEqual(sync.records.recent(self.base_plan)[0]["issue"], issue["url"])
            self.pulls["code"].update(state="MERGED", mergeCommit={"oid": "new-code"})
            self.assertEqual(self.run_request(check=result["work"])[0]["status"], "partial")
            self.pulls["wiki"].update(state="MERGED", mergeCommit={"oid": "new-wiki"})
            self.assertEqual(self.run_request(check=result["work"])[0]["status"], "merged")
            repo["visibility"] = "PUBLIC"
            self.assertEqual(self.run_request(check=result["work"])[0]["status"], "incomplete")
