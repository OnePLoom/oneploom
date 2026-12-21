"""기여자용 PR 검사기를 GitHub 쓰기나 제품 설치 없이 실행한다."""

from copy import deepcopy
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/oneploom-dev-pr/scripts"
CODE = "https://github.com/OnePLoom/oneploom"
WIKI = CODE + "-wiki"
ISSUE = CODE + "/issues/1"
check_close = runpy.run_path(str(SCRIPTS / "check_close.py"))["check"]
check_body = runpy.run_path(str(SCRIPTS / "check_body.py"))["check"]


def _target(repo, name, sha):
    return {
        "pr": {"url": repo + "/pull/2", "state": "MERGED", "baseRefName": "main",
               "closingIssuesReferences": [{"url": ISSUE}], "mergeCommit": {"oid": sha}},
        "run": {"url": repo + "/actions/runs/3", "workflowName": name, "headSha": sha,
                "headBranch": "main", "event": "push", "status": "completed", "conclusion": "success"},
    }


class ContributorCloseTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "issue": ISSUE,
            "pulls": {"Code": CODE + "/pull/2", "Wiki": WIKI + "/pull/2"},
            "targets": [_target(CODE, "Windows verification", "a" * 40),
                        _target(WIKI, "Document verification", "b" * 40)],
        }

    def test_every_required_pull_needs_its_own_merge_and_check(self):
        self.assertIn("댓글 생략", check_close(self.data))
        for key, field, value in (
            ("pr", "state", "OPEN"), ("pr", "state", "CLOSED"), ("pr", "baseRefName", "topic"),
            ("pr", "closingIssuesReferences", []), ("run", "headSha", "a" * 40),
            ("run", "conclusion", "failure"), ("run", "event", "pull_request"),
            ("run", "workflowName", "Windows verification"),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                data = deepcopy(self.data)
                data["targets"][1][key][field] = value
                check_close(data)
        self.data["targets"].pop()
        with self.assertRaises(ValueError):
            check_close(self.data)
        del self.data["pulls"]["Wiki"]
        check_close(self.data)

    def test_no_run_is_not_evidence_of_path_exclusion(self):
        target = self.data["targets"][0]
        target["run"] = None
        with self.assertRaises(ValueError):
            check_close(self.data)
        target.update(excluded=True, sameTree=True, checks=[{"name": "Windows tests", "state": "SUCCESS"}])
        check_close(self.data)
        for key, value in (("excluded", False), ("sameTree", False), ("checks", []),
                           ("checks", [{"name": "Windows tests", "state": "PENDING"}])):
            with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaises(ValueError):
                check_close(self.data)

    def test_optional_comment_needs_merged_evidence(self):
        self.data["body"] = ("<!-- oneploom:work -->\n### 변경 확인\n- **반영 결과** 제출 경로를 안내합니다.\n"
                             f"- **확인 근거** [확인]({WIKI}/actions/runs/3)")
        check_close(self.data)
        self.data["body"] = self.data["body"].replace("/runs/3", "/runs/4")
        with self.assertRaises(ValueError):
            check_close(self.data)


class ContributorBodyTests(unittest.TestCase):
    def test_earlier_commit_and_deleted_path_cannot_disappear_from_review(self):
        base, first, head = (digit * 40 for digit in "abc")
        template = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")
        results = {"show": template, "merge-base": base, "rev-list": f"{head}\n{first}\n",
                   "diff": "D\0old.md\0R100\0before.md\0new.md\0"}

        def git(root, verb, *args):
            if verb == "--literal-pathspecs":
                if args == ("ls-tree", "--full-tree", "-z", head, "--", "old.md"):
                    return ""
                self.assertEqual(args, ("ls-tree", "--full-tree", "-z", head, "--", "guide.md"))
                return f"100644 blob {first}\tguide.md\0"
            return results[verb]

        def table(columns, links):
            return f"<details><summary>근거</summary>\n\n| {columns} |\n| {links} |\n\n</details>"

        current = f"[변경]({CODE}/blob/{head}/new.md)"
        removed = f"[삭제]({CODE}/blob/{base}/old.md)"
        initial = f"[시작]({CODE}/commit/{first})"
        tables = [
            f"| 검토 순서 | 바로 가기 |\n| --- | --- |\n| 1 | {current} |",
            table("순서 | 요구사항 | 상세 번호 | 구현과 검사", current),
            table("순서 | 커밋 | 변경 내용", f"{initial} [마무리]({CODE}/commit/{head})"),
            table("역할 | 변경 파일", f"{removed} {current}"),
        ]
        body = template.replace("### 3.", "**1. 문서 변경**\n\n### 3.").replace(
            "## 💬", "\n\n".join(tables) + "\n\n## 💬")
        with patch.dict(check_body.__globals__, {"_git": git}):
            check_body(ROOT, base, head, body)
            guide = f"[안내]({CODE}/blob/{head}/guide.md)"
            check_body(ROOT, base, head, body.replace(f"| 1 | {current}", f"| 1 | {guide}"))
            with self.assertRaises(ValueError) as missing:
                check_body(ROOT, base, head, body.replace(removed, ""))
            self.assertNotIn("old.md", str(missing.exception))
            for before, after in ((f"| 1 | {current}", "| 1 | new.md"), (initial, ""), (removed, ""),
                                  (removed, removed.replace(base, head)),
                                  (initial, initial * 2), ("[x] Code", "[x] Wiki")):
                with self.subTest(before=before, after=after), self.assertRaises(ValueError):
                    check_body(ROOT, base, head, body.replace(before, after))
