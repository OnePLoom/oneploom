"""중단된 실제 파일 효과를 같은 DB 기록으로 재개하고 사용자 파일을 보존한다."""

from dataclasses import asdict
import sqlite3
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.installation import files
from oneploom.installation.cleanup import environment_inventory, remove_environment
from oneploom.installation.planning import confirm_request, prepare_request
from oneploom.installation.store import EffectKind, RegistrationJournal
from oneploom.platforms.windows.files import observe_file
from oneploom.platforms.windows.security import private_directory
from tests.installation.fixtures import RegistrationFixture


class RecoveryTests(RegistrationFixture, unittest.TestCase):
    def setup_effect(self, body=b'{"current":null}'):
        plan = prepare_request("install", self.wheel, **self.options)
        plan, _ = confirm_request(plan.reference(), operation="install", decision="approved",
                                  evidence={"channel": "terminal", "response": "y"})
        journal = plan.journal
        attempt = journal.start(plan.review)
        with private_directory(self.root):
            pass
        effect = files.prepare_publication(journal, attempt, "pending", self.root / "registration.json",
                                           before=None, body=body)
        return journal, effect

    def test_empty_candidate_after_interruption_is_preserved_and_replaced(self):
        journal, effect = self.setup_effect()
        original = RegistrationJournal.observe
        def interrupt(journal, effect_id, **values):
            original(journal, effect_id, **values)
            if values.get("progress", {}).get("created") and not values["progress"].get("candidate"):
                raise KeyboardInterrupt()
        with patch.object(RegistrationJournal, "observe", interrupt), self.assertRaises(KeyboardInterrupt):
            files.publish_file(journal, effect)
        old = self.root / f".oneploom-{effect['id']}.new"
        self.assertEqual(old.read_bytes(), b"")
        files.publish_file(journal, journal.effects()[0])
        self.assertEqual((self.root / "registration.json").read_bytes(), b'{"current":null}')
        self.assertEqual(old.read_bytes(), b"")

    def test_move_then_missing_result_is_observed_without_second_write(self):
        journal, effect = self.setup_effect()
        original = files.place_verified_file
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt()
        with patch.object(files, "place_verified_file", interrupt), self.assertRaises(KeyboardInterrupt):
            files.publish_file(journal, effect)
        observed = observe_file(self.root / "registration.json")
        self.assertEqual(files.publish_file(journal, journal.effects()[0]), observed)

    def test_foreign_destination_is_not_overwritten(self):
        journal, effect = self.setup_effect()
        destination = self.root / "registration.json"
        destination.write_text("user content", encoding="utf-8")
        with self.assertRaises(Problem):
            files.publish_file(journal, effect)
        self.assertEqual(destination.read_text(), "user content")

    def test_cleanup_preserves_new_file_changed_file_and_extra_stream(self):
        environment = self.area / "environment"
        environment.mkdir()
        source = environment / "code.py"
        source.write_bytes(b"original")
        baseline = environment_inventory(environment)
        extra = environment / "notes.txt"
        extra.write_bytes(b"user notes")
        self.assertFalse(remove_environment(environment, baseline)["removed"])
        self.assertEqual(source.read_bytes(), b"original")
        extra.unlink()
        source.write_bytes(b"edited")
        self.assertFalse(remove_environment(environment, baseline)["removed"])
        source.write_bytes(b"original")
        # 기본 본문이 같아도 별도 데이터가 추가됐으면 제거하지 않는다.
        with open(str(source) + ":note", "wb") as stream:
            stream.write(b"keep")
        self.assertFalse(remove_environment(environment, baseline)["removed"])
        with open(str(source) + ":note", "rb") as stream:
            self.assertEqual(stream.read(), b"keep")

    def test_cleanup_resumes_after_some_owned_files_have_been_deleted(self):
        environment = self.area / "environment"
        environment.mkdir()
        (environment / "one.py").write_bytes(b"one")
        (environment / "two.py").write_bytes(b"two")
        baseline = environment_inventory(environment)
        from oneploom.platforms.windows import files as windows_files
        original = windows_files._mark_deleted
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt()
        with patch.object(windows_files, "_mark_deleted", interrupt), self.assertRaises(KeyboardInterrupt):
            remove_environment(environment, baseline)
        self.assertEqual(remove_environment(environment, baseline), {"removed": True})
        self.assertFalse(environment.exists())

    def test_database_cannot_complete_without_real_effects_or_change_intent(self):
        journal, effect = self.setup_effect()
        with journal.transaction(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE command_effects SET intent_json='{}' WHERE id=?", (effect["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE command_registrations SET completed_at='now' WHERE task_id=?", (journal.task_id,))

    def test_interrupted_path_write_keeps_unrelated_edits_and_does_not_claim_unknown_entry(self):
        from oneploom.installation import execution
        from oneploom.platforms.windows.environment import UserPath, read_user_path, write_user_path

        journal, _ = self.setup_effect()
        attempt = journal.effects()[0]
        with journal.transaction() as db:
            attempt_id = db.execute("SELECT attempt_id FROM command_effects WHERE id=?", (attempt["id"],)).fetchone()[0]
        context = journal.record()["context"]
        original = execution.write_user_path
        def interrupt(before, after):
            original(before, after)
            raise KeyboardInterrupt()
        with patch.object(execution, "write_user_path", interrupt), self.assertRaises(KeyboardInterrupt):
            execution._path(journal, attempt_id, context)
        current = read_user_path()
        write_user_path(current, UserPath(current.value + ";C:\\OtherAdded", current.kind))
        after, added = execution._path(journal, attempt_id, context)
        self.assertIn("C:\\OtherAdded", after.value)
        self.assertFalse(added)  # 반영 관측 전 외부 변경이 섞이면 삭제 소유를 추정하지 않는다.
        self.assertEqual(after, read_user_path())
