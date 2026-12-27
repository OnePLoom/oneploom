"""요청형 백업에서 복구 자료를 실제로 다시 열고 현용 자료와 분리하는지 검사한다."""

from contextlib import redirect_stdout
import errno
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch
from uuid import uuid4

from oneploom.backups import archive, contents, records, restore, workspace
from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.followup import workspace as followup
from oneploom.followup.catalog import session_key
from oneploom.followup.observation import observe
from oneploom.followup.requests import run
from oneploom.harness import installation
from oneploom.projects.loading import load_connection
from oneploom.state.database import inspect_database
from tests.harness.fixtures import prepare
from tests.commands.backup_tasks import register_task
from tests.projects.fixtures import ConnectRequestFixture


@unittest.skipUnless(os.name == "nt", "Windows 실제 프로젝트 백업과 별도 복원")
class ProjectBackupTests(ConnectRequestFixture, unittest.TestCase):
    estimated_test_ms = 2_500

    def setUp(self):
        super().setUp()
        self.apply(self.initial())
        self.state = self.path.parent
        self.archives = self.state / "backups"
        self.context = self.state.parent / "followup"
        self.context.mkdir(exist_ok=True)
        self.active = self.context / "active.md"

    def invoke(self, *args, code=0):
        output = io.StringIO()
        with redirect_stdout(output):
            actual = main(["backup", *args, "--project", str(self.root), "--json"])
        result = json.loads(output.getvalue())
        self.assertEqual(actual, code, result)
        self.assertNotIn(str(self.root), result["message"])
        self.assertNotIn("project_root", result)
        return result

    def test_restore_reopens_an_older_copy_without_applying_it_or_nesting_archives(self):
        self.assertEqual(self.invoke("list")["backups"], [])
        self.assertFalse(self.archives.exists())
        self.assertEqual(self.invoke("verify", code=3)["reason"], "backup_not_found")
        before = self.invoke("create")
        self.assertEqual(before["file_count"], 0)
        register_task(self.root, "current context", scope={"code": ["note.md"]})
        (self.context / "marker.json").write_bytes(b"expired marker")
        (self.root / "note.md").write_bytes(b"not copied")
        latest = self.invoke("create")
        self.assertEqual(latest["file_count"], 2)
        self.assertEqual([r["id"] for r in self.invoke("list")["backups"]], [latest["id"], before["id"]])
        folder = self.archives / latest["id"]
        names = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
        self.assertEqual(names, {"state.db", "manifest.json", "files/followup/active.md", "files/followup/scope.json"})
        self.active.write_bytes(b"next task")
        current = self.path.read_bytes()
        observed = []
        inspect = restore.inspect_database

        def reopened(path):
            self.assertNotEqual(path, self.path)
            self.assertFalse(path.is_relative_to(self.archives))
            observed.append(path)
            return inspect(path)

        with patch.object(restore, "inspect_database", side_effect=reopened):
            self.assertEqual(self.invoke("verify")["id"], latest["id"])
            self.assertEqual(self.invoke("verify", before["id"])["id"], before["id"])
        self.assertEqual(len(observed), 2)
        self.assertFalse(any(p.exists() for p in observed))
        self.assertFalse(list(self.state.glob("verify-*")))
        self.assertEqual(self.active.read_bytes(), b"next task")
        self.assertEqual(self.path.read_bytes(), current)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain", "--", ".oneploom"], cwd=self.root), b"")

    def test_backup_accepts_edited_memos_but_requires_the_registered_generated_files(self):
        left = register_task(self.root, "대기", compact=True)["id"]
        register_task(self.root, "진행")
        folder = self.context / "tasks" / left
        memo = folder / "active.md"
        memo.write_bytes(b"user edits")
        valid = self.invoke("create")["id"]
        saved = self.archives / valid / "files/followup/tasks" / left
        self.assertEqual((saved / memo.name).read_bytes(), b"user edits")

        # 같은 내용으로 교체한 목록도, 원래 파일에 다른 내용을 쓴 관측도 등록한 파일과 다르다.
        original = self.active.with_suffix(".prior")
        self.active.rename(original)
        self.active.write_bytes(original.read_bytes())
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_reference_changed")
        self.assertEqual(self.active.read_bytes(), original.read_bytes())
        self.active.rename(self.active.with_suffix(".copy"))
        original.rename(self.active)

        compact = folder / "precompact.json"
        data = compact.read_bytes()
        compact.write_bytes(b"unrelated")
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_reference_changed")
        self.assertEqual(compact.read_bytes(), b"unrelated")
        self.assertEqual(self.invoke("verify", valid)["id"], valid)
        compact.write_bytes(data)
        self.assertEqual([b["id"] for b in self.invoke("list")["backups"]], [valid])
        after = self.invoke("create")
        self.assertEqual(self.invoke("verify", after["id"])["file_count"], 6)

    def test_review_keeps_the_registered_index_and_compaction_available_to_backup(self):
        # 두 번째 작업이 생겨서 메모가 분리되고 입구에는 목록이 남았다.
        key = session_key(str(uuid4()))
        first = register_task(self.root, "첫 작업", compact=True, session=key)
        register_task(self.root, "두 번째 작업")
        folder = self.context / "tasks" / first["id"]
        originals = {p: p.read_bytes() for p in (self.active, folder / "precompact.json")}
        access = followup.file_access
        with patch.object(followup, "file_access", lambda f: access(f) + "(A;;GR;;;SY)"):
            self.assertEqual(self.invoke("create", code=3)["reason"], "backup_access_changed")
            store = followup.Workspace(self.root)
            ref = run(store, key, "read", {})["ref"]
            observe(store, store.load(key, selected_only=True), "mark", {"ref": ref})
            saved = self.invoke("create")["id"]
            self.assertEqual(self.invoke("verify", saved)["id"], saved)
            for path, data in originals.items():
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual((self.archives / saved / "files" / path.relative_to(self.state.parent)).read_bytes(), data)

    def test_generated_record_must_still_match_at_copy_and_commit(self):
        key = session_key(str(uuid4()))
        register_task(self.root, "작업", session=key, compact=True)
        valid = self.invoke("create")["id"]
        access = followup.file_access
        copy_inputs = archive._copy_inputs
        register = records.register
        changed = False

        def during_copy(*args, **kwargs):
            with patch.object(followup, "file_access", lambda f: access(f) + "(A;;GR;;;SY)"):
                return copy_inputs(*args, **kwargs)

        def before_commit(*args, **kwargs):
            nonlocal changed
            register(*args, **kwargs)
            changed = True

        with patch.object(archive, "_copy_inputs", side_effect=during_copy):
            self.assertEqual(self.invoke("create", code=3)["reason"], "backup_access_changed")
        with patch.object(followup, "file_access", lambda f: access(f) + ("(A;;GR;;;SY)" if changed else "")):
            with patch.object(records, "register", side_effect=before_commit):
                self.assertEqual(self.invoke("create", code=3)["reason"], "backup_access_changed")
            self.assertTrue(changed)
            self.assertEqual([item["id"] for item in self.invoke("list")["backups"]], [valid])
            self.assertEqual(self.invoke("verify", valid)["id"], valid)
            store = followup.Workspace(self.root)
            ref = run(store, key, "read", {})["ref"]
            observe(store, store.load(key, selected_only=True), "mark", {"ref": ref})
            saved = self.invoke("create")["id"]
            self.assertEqual(self.invoke("verify")["id"], saved)

    def test_task_directory_stays_in_place_until_registration(self):
        register_task(self.root, "진행")
        seal = archive._seal
        moved = self.context.with_name("moved")

        def rename_during_backup(*args):
            result = seal(*args)
            try:
                self.context.rename(moved)
            except PermissionError:
                return result
            self.context.mkdir()
            for source in moved.iterdir():
                source.rename(self.context / source.name)
            return result

        with patch.object(archive, "_seal", side_effect=rename_during_backup) as attempt:
            saved = self.invoke("create")["id"]
        attempt.assert_called_once()
        self.assertFalse(moved.exists())
        self.assertEqual(self.invoke("verify")["id"], saved)
        self.assertEqual(self.active.read_text(encoding="utf-8"), "진행")

    def test_replacing_a_single_task_directory_cannot_substitute_its_contents(self):
        register_task(self.root, "첫 작업")
        original = self.context.with_name("saved")
        self.context.rename(original)
        self.context.mkdir()
        self.active.write_bytes(b"other")
        (self.context / "scope.json").write_bytes(b"{}")
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_reference_changed")
        self.assertEqual(self.invoke("list")["backups"], [])

    def test_copy_list_cannot_silently_omit_a_waiting_task_or_follow_a_replaced_directory(self):
        left = register_task(self.root, "대기", status="waiting")["id"]
        register_task(self.root, "진행")
        valid = self.invoke("create")["id"]
        sources = contents.sources
        with patch.object(contents, "sources", side_effect=lambda db: [f for f in sources(db) if left not in f.relative]):
            self.assertEqual(self.invoke("create", code=3)["reason"], "backup_changed")
            self.invoke("verify", valid, code=3)
        original = self.context / "tasks" / left
        original.rename(original.with_name("saved"))
        original.mkdir()
        (original / "active.md").write_bytes(b"other")
        (original / "scope.json").write_bytes(b"{}")
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_reference_changed")
        self.assertEqual(self.invoke("verify", valid)["id"], valid)

    def test_registered_original_is_included_and_missing_reference_is_not_optional(self):
        team = self.root / "AGENTS.md"
        team.write_bytes(b"Team instructions\n")
        installation.apply(self.root, prepare(self.root).reference(), evidence=self.evidence)
        changed = team.read_bytes()
        key = self.invoke("create")["id"]
        with inspect_database(self.path) as db:
            relative, = db.execute("SELECT path FROM artifacts WHERE role='before_image'").fetchone()
        self.assertEqual((self.archives / key / "files/state" / relative).read_bytes(), b"Team instructions\n")
        original = self.state / relative
        original.rename(original.with_name("missing"))
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_reference_changed")
        self.assertEqual(self.invoke("verify")["id"], key)
        self.assertEqual(team.read_bytes(), changed)

    def test_restored_workspace_contains_each_task_as_it_was_on_that_date(self):
        left = register_task(self.root, "답을 기다림", status="waiting", scope={"code": ["left"]})["id"]
        first = self.invoke("create")["id"]
        right = register_task(self.root, "검사 실패", scope={"code": ["right"]})["id"]
        other = self.context / "tasks" / "other"
        other.mkdir()
        (other / "active.md").write_bytes(b"private")
        second = self.invoke("create")["id"]
        missing = self.context / "tasks" / left / "active.md"
        missing.rename(missing.with_suffix(".saved"))
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_reference_changed")
        current = self.files()
        restored = {}
        finish = workspace._finish

        def check(work, manifest, digest):
            with inspect_database(work / "state/state.db") as db:
                statuses = dict(db.execute("SELECT id,status FROM followup_tasks"))
            folder = work / "followup"
            notes = {p.parent.relative_to(folder).as_posix(): (p.read_text(encoding="utf8"),
                     json.loads(p.with_name("scope.json").read_bytes())["code"])
                     for p in folder.rglob("active.md") if p.with_name("scope.json").exists()}
            self.assertFalse((folder / "tasks/other").exists())
            restored[manifest.id] = statuses, notes
            finish(work, manifest, digest)

        with patch.object(workspace, "_finish", side_effect=check):
            for key in (first, second):
                self.assertEqual(self.invoke("verify", key)["status"], "verified")
        self.assertEqual(restored[first], ({left: "waiting"}, {".": ("답을 기다림", ["left"])}))
        self.assertEqual(restored[second], ({left: "waiting", right: "open"}, {
            f"tasks/{left}": ("답을 기다림", ["left"]), f"tasks/{right}": ("검사 실패", ["right"])}))
        self.assertEqual(current, self.files())

    def test_corrupt_backups_do_not_fall_back_to_an_older_copy(self):
        register_task(self.root, "first")
        good = self.invoke("create")["id"]
        self.active.write_bytes(b"second")
        latest = self.invoke("create")["id"]
        folder = self.archives / latest
        for name in ("files/followup/active.md", "state.db", "manifest.json"):
            with self.subTest(name=name):
                path = folder / name
                original = path.read_bytes()
                path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
                self.invoke("verify", code=3)
                self.assertFalse(list(self.state.glob("verify-*")))
                path.write_bytes(original)
        (folder / "files/followup/active.md").unlink()
        self.invoke("verify", code=3)
        self.assertEqual(self.invoke("verify", good)["status"], "verified")
        self.assertEqual(self.active.read_bytes(), b"second")

    def test_retry_after_interruption_before_and_after_manifest_only_registers_once(self):
        register_task(self.root, "same")
        for stop in (patch.object(archive, "_seal", side_effect=KeyboardInterrupt),
                     patch.object(records, "register", side_effect=KeyboardInterrupt)):
            with stop:
                self.invoke("create", code=4)
            listing = self.invoke("list")
            self.assertTrue(listing["pending"])
            before = set(self.archives.iterdir())
            self.assertIn(self.archives / listing["pending_id"], before)
            self.assertEqual(listing["unconfirmed"], [])
            key = self.invoke("create")["id"]
            self.assertEqual(set(self.archives.iterdir()), before)
            self.assertFalse(self.invoke("list")["pending"])
            self.assertEqual(self.invoke("verify")["id"], key)
        self.assertEqual(len(self.invoke("list")["backups"]), 2)

    def test_changed_context_is_not_blessed_on_retry(self):
        register_task(self.root, "original")
        valid = self.invoke("create")["id"]
        with patch.object(records, "register", side_effect=KeyboardInterrupt):
            self.invoke("create", code=4)
        self.active.write_bytes(b"modified")
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_changed")
        self.assertEqual(self.invoke("verify")["id"], valid)
        self.assertNotEqual(self.invoke("create")["id"], valid)

    def test_unconfirmed_copy_remains_visible_even_without_a_registered_backup(self):
        register_task(self.root, "original")
        with patch.object(records, "register", side_effect=KeyboardInterrupt):
            self.invoke("create", code=4)
        candidate, = self.archives.iterdir()
        saved = (candidate / "files/followup/active.md").read_bytes()
        self.active.write_bytes(b"modified")
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_changed")
        listing = self.invoke("list")
        self.assertFalse(listing["pending"])
        self.assertEqual(listing["backups"], [])
        self.assertEqual(listing["unconfirmed"], [{"id": candidate.name, "reason": "backup_changed"}])
        self.assertIn(candidate.name, listing["message"])
        self.assertIn("backup create", listing["message"])
        self.assertEqual(self.invoke("verify", candidate.name, code=3)["reason"], "backup_unconfirmed")
        fresh = self.invoke("create")["id"]
        self.assertEqual(self.invoke("verify")["id"], fresh)
        self.assertEqual(self.invoke("list")["unconfirmed"], listing["unconfirmed"])
        self.assertEqual((candidate / "files/followup/active.md").read_bytes(), saved)

    def test_interrupted_verification_reclaims_only_the_copies_it_created(self):
        register_task(self.root, "saved")
        key = self.invoke("create")["id"]
        work = self.state / f"verify-{key}"
        with patch.object(workspace, "_finish", side_effect=KeyboardInterrupt):
            self.invoke("verify", key, code=4)
        self.assertEqual((work / "followup/active.md").read_bytes(), b"saved")
        changed = work / "local.txt"
        changed.write_bytes(b"user data")
        self.assertEqual(self.invoke("verify", key, code=3)["reason"], "backup_cleanup_pending")
        self.assertEqual(changed.read_bytes(), b"user data")
        changed.rename(self.base / "local.txt")
        self.assertEqual(self.invoke("verify", key)["id"], key)
        self.assertFalse(work.exists())

    def test_new_context_at_publication_is_not_reported_as_absent(self):
        seal = archive._seal

        def create_context(folder, body):
            result = seal(folder, body)
            register_task(self.root, "started during backup")
            return result

        with patch.object(archive, "_seal", side_effect=create_context):
            self.assertEqual(self.invoke("create", code=3)["reason"], "backup_changed")
        self.assertEqual(self.invoke("list")["backups"], [])
        self.assertEqual(self.invoke("create")["file_count"], 2)
        self.assertEqual(self.active.read_bytes(), b"started during backup")

    def test_manifest_write_failure_keeps_the_previous_copy_and_retry_identity(self):
        previous = self.invoke("create")["id"]
        with patch.object(archive, "candidate_file", side_effect=OSError(errno.ENOSPC, "full")):
            self.assertEqual(self.invoke("create", code=3)["reason"], "backup_io_failed")
        self.assertTrue(self.invoke("list")["pending"])
        self.assertEqual(self.invoke("verify")["id"], previous)
        before = set(self.archives.iterdir())
        self.assertNotEqual(self.invoke("create")["id"], previous)
        self.assertEqual(set(self.archives.iterdir()), before)

    def test_linked_source_and_unprotected_state_stop_before_copy(self):
        target = self.base / "outside"
        target.write_bytes(b"private")
        register_task(self.root, "registered")
        self.active.unlink()
        os.link(target, self.active)
        self.invoke("create", code=5)
        self.assertFalse(self.archives.exists())
        self.active.unlink()
        (self.root / ".gitignore").write_bytes(b"")
        self.invoke("create", code=3)
        self.assertFalse(self.archives.exists())
        self.assertEqual(target.read_bytes(), b"private")


class SourceBoundaryTests(unittest.TestCase):
    def test_only_owned_relative_resources_are_candidates(self):
        from oneploom.backups.contents import _artifact_path
        for path in ("../other", r"plans\p\..\other", "state.db", "backups/old/state.db",
                     "runs/another/report", "plans/p/name:stream", "plans/p//name", "C:/target"):
            with self.subTest(path=path), self.assertRaises(Problem):
                _artifact_path(path, "report", "p", "a")
