"""요청형 백업에서 복구 자료를 실제로 다시 열고 현용 자료와 분리하는지 검사한다."""

from contextlib import redirect_stdout
import errno
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from oneploom.backups import archive, records, restore, workspace
from oneploom.cli import main
from oneploom.errors import Problem
from oneploom.harness import installation
from oneploom.projects.loading import load_connection
from oneploom.state.database import inspect_database
from tests.harness.fixtures import prepare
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
        self.assertIn("active", before["absent"])
        self.active.write_bytes(b"current context")
        (self.context / "scope.json").write_bytes(b'{"code":["note.md"]}')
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

    def test_corrupt_backups_do_not_fall_back_to_an_older_copy(self):
        self.active.write_bytes(b"first")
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
        self.active.write_bytes(b"same")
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
        self.active.write_bytes(b"original")
        valid = self.invoke("create")["id"]
        with patch.object(records, "register", side_effect=KeyboardInterrupt):
            self.invoke("create", code=4)
        self.active.write_bytes(b"modified")
        self.assertEqual(self.invoke("create", code=3)["reason"], "backup_changed")
        self.assertEqual(self.invoke("verify")["id"], valid)
        self.assertNotEqual(self.invoke("create")["id"], valid)

    def test_unconfirmed_copy_remains_visible_even_without_a_registered_backup(self):
        self.active.write_bytes(b"original")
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
        self.active.write_bytes(b"saved")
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
            self.active.write_bytes(b"started during backup")
            return result

        with patch.object(archive, "_seal", side_effect=create_context):
            self.assertEqual(self.invoke("create", code=3)["reason"], "backup_changed")
        self.assertEqual(self.invoke("list")["backups"], [])
        self.assertNotIn("active", self.invoke("create")["absent"])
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
