"""문서를 검토한 범위만 다시 비교한다. Git 변경과 원문을 건드리지 않는다."""

from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from oneploom.cli import main
from oneploom.projects.git import GitQuery
from tests.projects.fixtures import ConnectRequestFixture


@unittest.skipUnless(os.name == "nt", "Windows Git의 작업 사본과 실제 프로젝트 DB")
class DocumentReviewTests(ConnectRequestFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.rule = self.old / "rule.md"
        self.rule.write_text("기존 원문\n", encoding="utf8")
        self.write_json(self.old / "map.json", {"entries": [
            {"role": "requirements", "scope": scope, "root": "wiki", "path": self.rule.name, "section": scope}
            for scope in ("common", "core", "other")
        ]})
        self.src = self.root / "src"
        self.src.mkdir()
        self.source = self.src / "이름 포함.txt"
        self.source.write_bytes(b"initial\n")
        self.git("add", "src")
        self.git("commit", "-m", "initial")

    def git(self, *arguments):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", "commit.gpgsign=false", *arguments], cwd=self.root, capture_output=True,
                              check=True).stdout

    def query(self, *, token=None, scope="core", path="src", files=(), expected=0):
        action = [] if token is None else ["--record", token]
        selection = ["--code-path", path] if path else []
        for name in files:
            selection.extend(("--code-file", name))
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            code = main(["docs", "--project", str(self.root), "--role", "requirements", "--scope", scope,
                         *selection, "--json", *action])
        result = json.loads(output.getvalue())
        self.assertEqual(code, expected, result)
        self.assertNotIn("기존 원문", output.getvalue())
        return result if expected else result["review"]

    def record(self, **selection):
        review = self.query(**selection)
        self.assertTrue(self.query(token=review["review_token"], **selection)["recorded"])
        return review

    def test_manual_commits_partial_stage_and_private_files(self):
        first = self.record()
        self.assertEqual(first["baseline"], "missing")
        self.assertTrue(first["needs_review"])
        self.source.write_bytes(b"updated\n")
        self.git("commit", "-am", "related")
        (self.root / "other.txt").write_bytes(b"other\n")
        self.git("add", "other.txt")
        self.git("commit", "-m", "unrelated")
        # 마지막 커밋의 검토를 끝내도 앞선 변경은 마무리 대조에 남아야 한다.
        self.record(scope="other", path="other.txt")
        name = "src/" + self.source.name
        clean = self.query()
        self.assertTrue(clean["needs_review"])
        self.assertEqual((clean["since"], clean["committed"]), (first["head"], [name]))
        self.assertFalse(clean["pending_changed"])
        self.source.write_bytes(b"staged\n")
        self.git("add", "src")
        self.source.write_bytes(b"updated\n")
        new = self.src / "new.txt"
        new.write_bytes(b"new\n")
        (self.src / ".env").write_bytes(b"PRIVATE_VALUE")
        index = self.git("ls-files", "-s", "-z")
        pending = self.query()
        self.assertEqual((pending["staged"], pending["unstaged"], pending["untracked"]),
                         ([name], [name], ["src/new.txt"]))
        self.assertTrue(pending["pending_changed"])
        self.assertTrue(pending["needs_review"])
        new.write_bytes(b"latest\n")
        self.assertEqual(self.query(token=pending["review_token"], expected=3)["reason"], "document_review_changed")
        self.record()
        unchanged = self.query()
        self.assertFalse(unchanged["pending_changed"])
        self.assertFalse(unchanged["needs_review"])
        self.assertEqual(self.git("ls-files", "-s", "-z"), index)
        self.assertEqual(self.source.read_bytes(), b"updated\n")
        self.assertFalse(self.query(scope="other", path="other.txt")["needs_review"])
        self.assertEqual(self.query(scope="other")["baseline"], "missing")

    def test_unrelated_commit_reuses_review_without_writing_or_hiding_later_changes(self):
        first = self.record()
        before = self.path.read_bytes()
        (self.root / "other.txt").write_bytes(b"other\n")
        self.git("add", "other.txt")
        self.git("commit", "-m", "unrelated")
        with patch("oneploom.wiki.reviews.transaction", side_effect=AssertionError("unexpected write")):
            same = self.query()
            self.assertNotEqual(first["head"], same["head"])
            self.assertFalse(same["needs_review"])
            self.assertFalse(self.query(token=same["review_token"])["recorded"])
        self.assertEqual(self.path.read_bytes(), before)
        self.source.write_bytes(b"changed\n")
        self.git("commit", "-am", "related")
        changed = self.query()
        self.assertEqual(changed["since"], first["head"])
        self.assertTrue(changed["needs_review"])
        self.assertEqual(self.query(token=same["review_token"], expected=3)["reason"], "document_review_changed")

    def test_file_review_never_collects_former_children_from_git(self):
        name = "src"
        self.source.unlink()
        self.src.rmdir()
        self.src.write_bytes(b"replacement")
        self.git("add", "--", name)
        before = self.git("ls-files", "-s", "-z")
        run = GitQuery.run
        output = []

        def exact(git, *args, **options):
            result = run(git, *args, **options)
            output.append(result.stdout)
            return result

        with patch.object(GitQuery, "run", exact):
            review = self.record()
            self.assertEqual(review["staged"], [name])
            self.assertEqual(self.git("ls-files", "-s", "-z"), before)
            self.git("commit", "-m", "replace folder")
            changed = self.query()
            self.assertEqual(changed["committed"], [name])
            self.assertTrue(changed["needs_review"])
            self.record()
        self.assertNotIn(self.source.name.encode(), b"".join(output))
        self.assertFalse(self.query()["needs_review"])

    def test_pinned_file_and_folder_can_be_reviewed_independently_after_replacement(self):
        name = "[a]"
        item = self.src / name
        item.write_bytes(b"initial")
        self.git("--literal-pathspecs", "add", "--", "src/" + name)
        self.git("commit", "-m", "file")
        name = "src/" + name
        file_only = {"path": None, "files": [name]}
        prior = self.record(**file_only)
        self.assertFalse(prior["staged"])
        item.unlink()
        item.mkdir()
        (item / "child").write_bytes(b"child")
        (self.src / "a").write_bytes(b"other")
        child = name + "/child"
        before = self.query(**file_only)
        self.assertEqual((before["unstaged"], before["untracked"]), ([name], []))
        folder = self.query(path=name + "/")
        self.assertEqual((folder["baseline"], folder["unstaged"], folder["untracked"]), ("missing", [], [child]))
        self.git("--literal-pathspecs", "add", "--", name)
        self.assertEqual(self.query(**file_only)["staged"], [name])
        self.assertEqual(self.query(path=name + "/")["staged"], [child])
        both = self.query(path=None, files=[name, child])
        self.assertEqual(both["staged"], [name, child])
        self.assertEqual(both["untracked"], [])
        self.assertEqual(self.query(path=name + "/", files=[name])["staged"], [name, child])
        self.assertEqual(self.query(path="src/", files=[name])["staged"], [name, child])
        self.assertEqual(self.query(token=both["review_token"], expected=3)["reason"], "document_review_changed")
        self.git("commit", "-m", "folder")
        self.assertEqual(self.query(**file_only)["committed"], [name])

    def test_edited_wiki_changed_connection_and_lost_ancestry_are_not_accepted(self):
        self.record()
        previous = self.query()
        self.rule.write_text("사용자 수정\n", encoding="utf8")
        self.assertEqual(self.query(token=previous["review_token"], expected=3)["reason"], "document_review_changed")
        edited = self.query()
        self.assertTrue(edited["documents_changed"])
        self.assertTrue(edited["needs_review"])
        self.assertEqual(self.rule.read_text(encoding="utf8"), "사용자 수정\n")
        self.git("switch", "-c", "new-context")
        self.assertEqual(self.query()["baseline"], "invalidated")
        self.git("switch", "-")
        self.git("commit", "--amend", "-m", "rewritten")
        rewritten = self.query()
        self.assertEqual((rewritten["baseline"], rewritten["committed"]), ("invalidated", None))
        self.assertTrue(rewritten["needs_review"])
        self.record()
        self.connect_wiki(self.wiki)
        self.connect_wiki(self.old)
        self.assertEqual(self.query()["baseline"], "invalidated")

    def test_excluded_paths_and_missing_documents_never_advance_the_baseline(self):
        (self.root / ".gitignore").write_text("/.oneploom/\n/src/\n", encoding="utf8")
        for path in ("../outside", ".oneploom", "src/.env", "src"):
            with self.subTest(path=path):
                self.assertEqual(self.query(path=path, expected=2)["reason"], "invalid_document_scope")
        self.rule.unlink()
        incomplete = self.query(expected=3)
        self.assertNotIn("review", incomplete)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM document_reviews").fetchone()[0], 0)

    def test_unrelated_private_entry_does_not_block_review_or_resume(self):
        mapping = self.old / "map.json"
        data = json.loads(mapping.read_text(encoding="utf8"))
        selection = {"path": None, "files": [self.source.relative_to(self.root).as_posix()]}
        token = self.query(**selection)["review_token"]
        data["entries"][2]["path"] = "secrets/other.md"
        self.write_json(mapping, data)
        self.assertTrue(self.query(token=token, **selection)["recorded"])
        self.assertFalse(self.query(**selection)["needs_review"])

        original = self.path.read_bytes()
        data["entries"][1]["context"] = ["other"]
        self.write_json(mapping, data)
        for record in (None, token):
            denied = self.query(token=record, expected=3, **selection)
            self.assertNotIn("review", denied)
            self.assertNotIn("secrets", json.dumps(denied))
            self.assertEqual(denied["issues"][0]["position"], 3)
        self.assertEqual(self.path.read_bytes(), original)
        del data["entries"][1]["context"]
        self.write_json(mapping, data)
        self.assertFalse(self.query(**selection)["needs_review"])

    def test_changed_mapping_and_private_target_block_stale_record(self):
        current = self.query()
        mapping = self.old / "map.json"
        data = json.loads(mapping.read_text(encoding="utf8"))
        data["entries"][1]["section"] = "revised"
        self.write_json(mapping, data)
        self.assertEqual(self.query(token=current["review_token"], expected=3)["reason"], "document_review_changed")
        data["entries"][1]["path"] = ".env"
        (self.old / ".env").write_bytes(b"PRIVATE_VALUE")
        self.write_json(mapping, data)
        invalid = self.query(expected=3)
        self.assertEqual(invalid["issues"][0]["reason"], "invalid_entry")
        self.assertNotIn(".env", json.dumps(invalid))
        self.assertNotIn("review", invalid)
        self.assertEqual(self.query(token=current["review_token"], expected=3)["issues"], invalid["issues"])
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM document_reviews").fetchone()[0], 0)

    def test_missing_table_does_not_initialize_or_overwrite_existing_state(self):
        with self.tx(write=True) as db:
            db.execute("DROP TABLE document_reviews")
        before = self.path.read_bytes()
        self.assertEqual(self.query(expected=3)["reason"], "document_review_unavailable")
        self.assertEqual(self.path.read_bytes(), before)
