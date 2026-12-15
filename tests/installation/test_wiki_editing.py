"""같은 보존/중단 검사를 연결된 외부 WIKI에도 적용하고 연결 경계를 추가 검증한다."""

import hashlib
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from oneploom.errors import Problem
from oneploom.installation import editing
from oneploom.installation.edit_records import FileEditJournal
from oneploom.plans.models import DecisionRequest, PlanChange, PlanUnit, TaskPlan, VerificationPlan
from oneploom.plans.review import read_review, save_review
from oneploom.plans.store import prepare_plan
from . import test_editing


class WikiFileEditingTests(test_editing.FileEditingTests):
    operation = "wiki.reconstruct"

    def setUp(self):
        super().setUp()
        self.target = self.wiki / "REQUIREMENTS.md"
        self.target.write_bytes(self.original)
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=? WHERE singleton=1", (str(self.wiki),))

    def test_wiki_write_preserves_code_and_records_wiki_relative_location(self):
        code_file = self.root / self.target.name
        code_file.write_bytes(b"original in project")
        code_before = code_file.read_bytes()
        journal = self.prepare_edit()
        editing.apply_file_edit(journal, self.content)
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertEqual(code_file.read_bytes(), code_before)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT root,path FROM attempt_files WHERE attempt_id=?",
                                        (journal.attempt_id,)).fetchall(), [("wiki", "REQUIREMENTS.md")])
        self.assertFalse((self.wiki / ".oneploom").exists())

    def test_changed_wiki_connection_preserves_both_locations(self):
        journal = self.prepare_edit()
        other = self.base / "다른 WIKI"
        other.mkdir()
        (other / self.target.name).write_bytes(b"other user content")
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?,revision=revision+1 WHERE singleton=1", (str(other),))
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_connection_changed")
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual((other / self.target.name).read_bytes(), b"other user content")

    def test_reconstruction_cannot_change_code_instructions_config_or_templates(self):
        for path in ("example.py", "map.json", "config.toml", "AGENTS.md", "agents.OVERRIDE.md",
                     "sub/Skill.md", ".agents/example.md", ".codex/note.md", "templates/rule.md",
                     "folder./rule.md", "aux.md", "guide.md "):
            with self.subTest(path=path), self.assertRaises(Problem) as caught:
                self.prepare_edit(path=path)
            self.assertEqual(caught.exception.reason, "invalid_wiki_document")
        for role in (None, "instructions"):
            with self.subTest(role=role), self.assertRaises(Problem):
                self.prepare_edit(role=role)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM file_edits").fetchone(), (0,))
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_internal_wiki_cannot_target_a_skill_directory_itself(self):
        self.wiki = self.root / ".agents" / "skills" / "example"
        self.wiki.mkdir(parents=True)
        self.target = self.wiki / "guide.md"
        self.target.write_bytes(self.original)
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=? WHERE singleton=1", (str(self.wiki),))
        with self.assertRaises(Problem) as caught:
            self.prepare_edit()
        self.assertEqual(caught.exception.reason, "invalid_wiki_document")
        self.target.write_bytes(b"manually edited")
        self.assertEqual(self.target.read_bytes(), b"manually edited")

    def test_reopened_edit_must_match_reviewed_role_path_and_content(self):
        journal = self.prepare_edit()
        intent, progress, _ = journal.record()
        self.assertEqual(intent["role"], "requirements")
        for field, other in (("role", "contract"), ("path", "elsewhere.md"), ("after_size", 1)):
            with self.subTest(field=field), patch.object(FileEditJournal, "record",
                    return_value=({**intent, field: other}, progress, None)), self.assertRaises(Problem):
                editing.apply_file_edit(journal, self.content)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertFalse((self.wiki / "elsewhere.md").exists())

    def test_returning_to_the_same_folder_cannot_reactivate_an_old_document_write(self):
        journal = self.prepare_edit()
        internal = self.root / "docs"
        internal.mkdir()
        self.connect_wiki(internal)
        self.connect_wiki(self.wiki)
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_connection_changed")
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertIsNone(journal.record()[2])

    def test_replaced_wiki_directory_is_not_the_old_approved_target(self):
        journal = self.prepare_edit()
        self.wiki.rename(self.base / "원래 WIKI")
        self.wiki.mkdir()
        self.target.write_bytes(self.original)
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_connection_changed")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_connection_changed_before_journal_start_is_rejected(self):
        journal = self.prepare_edit()
        other = self.base / "바뀐 위치"
        other.mkdir()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=? WHERE singleton=1", (str(other),))
        with self.assertRaises(Problem) as caught:
            FileEditJournal.start(self.path.parent, self.root, self.review,
                                  decision_id=self.decision, change_id="instructions")
        self.assertEqual(caught.exception.reason, "edit_connection_changed")
        self.assertIsNone(journal.record()[2])

    def test_internal_wiki_create_reuse_and_post_write_edit_preservation(self):
        wiki = self.root / "docs"
        wiki.mkdir()
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=? WHERE singleton=1", (str(wiki),))
        identifier = str(uuid4())
        task = TaskPlan(identifier, identifier + "-plan",
                        self.wiki_target(wiki),
                        {"operation": self.operation}, "새 기능 문서 생성", {}, {})
        change = PlanChange("document", 0, "create", {"path": "features/core.md", "role": "contract", "before": None,
                            "after_sha256": hashlib.sha256(self.content).hexdigest(), "after_size": len(self.content)})
        unit = PlanUnit("core", "required", "not_required", "not_required", {}, (change,))
        with self.tx(write=True) as db:
            prepare_plan(db, task, revision=0, verification=VerificationPlan(identifier + "-checks", "파일 저장", {}, {}, ()), units=(unit,))
            review = read_review(db, [identifier], operation=self.operation)
            decision = identifier + "-decision"
            save_review(db, review, [DecisionRequest(decision, identifier, task.plan_id)],
                        decision="approved", evidence={"channel": "terminal", "response": "y"})
        journal = FileEditJournal.start(self.path.parent, self.root, review, decision_id=decision, change_id="document")
        result = editing.apply_file_edit(journal, self.content)
        target = wiki / "features/core.md"
        self.assertEqual(target.read_bytes(), self.content)
        self.assertEqual(editing.apply_file_edit(journal, self.content), result)
        with self.tx() as db:
            self.assertEqual(db.execute("SELECT root,path FROM attempt_files WHERE attempt_id=?",
                                        (journal.attempt_id,)).fetchall(), [("wiki", "features\\core.md")])
        target.write_bytes(b"later user edit")
        with self.assertRaises(Problem) as caught:
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(caught.exception.reason, "edit_result_changed")
        self.assertEqual(target.read_bytes(), b"later user edit")

    def test_wiki_ownership_prevents_parallel_writers_from_another_project(self):
        journal = self.prepare_edit()
        script = '''
import sys
from pathlib import Path
from oneploom.platforms.windows.ownership import directory_ownership
with directory_ownership(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.readline()
'''
        child = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.wiki)],
                                 cwd=Path(__file__).resolve().parents[2], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaises(Problem) as caught:
                editing.apply_file_edit(journal, self.content)
            self.assertEqual(caught.exception.reason, "state_busy")
            self.assertEqual(self.target.read_bytes(), self.original)
        finally:
            child.communicate("done\n", timeout=10)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(editing.apply_file_edit(journal, self.content)["status"], "applied")

    def test_wiki_swap_while_acquiring_ownership_is_rechecked(self):
        journal = self.prepare_edit()
        ownership = editing.directory_ownership
        def changed(path):
            if path == self.wiki:
                with self.tx(write=True) as db:
                    db.execute("UPDATE current_connection SET wiki_path=? WHERE singleton=1", (str(self.root / "AGENTS.md"),))
            return ownership(path)
        with patch.object(editing, "directory_ownership", side_effect=changed), self.assertRaises(Problem):
            editing.apply_file_edit(journal, self.content)
        self.assertEqual(self.target.read_bytes(), self.original)
