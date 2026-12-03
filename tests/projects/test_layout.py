"""공유/로컬 배치와 다른 도구의 자료 독립성, 대상 충돌의 보존 검사."""

import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from oneploom.projects.discovery import find_module
from oneploom.projects.exclusion import protected_state_exclusion
from oneploom.projects.loading import find_state_database, load_connection
from oneploom.projects.planning import prepare_initial_connection
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 프로젝트 배치")
class StateLayoutTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n", encoding="utf8")
        with self.tx(write=True) as db:
            db.execute("UPDATE current_connection SET wiki_path=?,revision=revision+1", (str(self.wiki),))

    def inspect_exclusion(self):
        with protected_state_exclusion(self.root):
            pass

    def prepare_external(self):
        return prepare_initial_connection(
            self.base / "external.db", self.root, str(self.wiki), db_id="new-db",
            task_id="connect-task", plan_id="connect-plan", verification_id="connect-checks",
        )

    def assert_blocked_consumers(self, reason):
        operations = {
            "discovery": lambda: find_module(self.root),
            "database": lambda: find_state_database(self.root),
            "connection": lambda: load_connection(self.root),
            "exclusion": self.inspect_exclusion,
            "preparation": self.prepare_external,
        }
        for name, operation in operations.items():
            with self.subTest(consumer=name):
                self.assert_rejected(reason, operation)

    def test_shared_and_local_locations_are_consumed_without_changes(self):
        before = self.files()
        self.assertEqual(find_module(self.root).path, self.root / "oneploom")
        self.assertEqual(find_state_database(self.root), self.root / ".oneploom/state/state.db")
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.inspect_exclusion()
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".harness").exists())

    def test_other_tool_records_are_not_an_old_oneploom_installation(self):
        unrelated = self.root / ".HARNESS"
        (unrelated / "state").mkdir(parents=True)
        (unrelated / "LOCAL.JSON").write_bytes(b"PRIVATE_VALUE")
        (unrelated / "state/state.db").write_bytes(self.path.read_bytes())
        (unrelated / "state/state.db-journal").write_bytes(b"PRIVATE_VALUE")
        before = self.files()
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.inspect_exclusion()
        self.assertEqual(self.files(), before)

    def test_database_outside_product_location_is_not_a_fallback(self):
        (self.root / ".oneploom").rename(self.root / ".harness")
        before = self.files()
        self.assertIsNone(find_state_database(self.root))
        self.assertEqual(find_module(self.root).path, self.module)
        self.assert_rejected("connection_setup_required", lambda: load_connection(self.root))
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".oneploom").exists())

    def test_shared_files_in_local_location_stop_all_consumers(self):
        for name in ("project.json", "CLI.PY"):
            marker = self.root / ".oneploom" / name
            marker.write_bytes(b"PRIVATE_VALUE")
            with self.subTest(marker=name):
                self.assert_blocked_consumers("state_layout_conflict")
            marker.unlink()

    def test_unrelated_directory_is_not_probed_during_read_or_preparation(self):
        original = Path.lstat
        def blocked(path, *args, **kwargs):
            if path == self.root / ".harness":
                raise AssertionError("unrelated directory was probed")
            return original(path, *args, **kwargs)
        before = self.files()
        with patch.object(Path, "lstat", blocked):
            self.assertEqual(find_module(self.root).path, self.module)
            self.assertEqual(find_state_database(self.root), self.path)
            self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
            self.inspect_exclusion()
            self.prepare_external()
        after = self.files()
        self.assertEqual(set(after) - set(before), {"external.db"})
        self.assertEqual({key: after[key] for key in before}, before)

    def test_unrelated_junction_is_not_followed(self):
        target = self.base / "unrelated"
        target.mkdir()
        (target / "local.json").write_bytes(b"PRIVATE_VALUE")
        link = self.root / ".harness"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.addCleanup(link.rmdir)
        before = self.files()
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.inspect_exclusion()
        self.assertEqual(self.files(), before)

    def test_unrelated_ignore_rule_does_not_protect_product_state(self):
        (self.root / ".gitignore").write_text("/.harness/\n", encoding="utf8")
        self.assert_rejected("state_exclusion_required", self.inspect_exclusion)

    def test_private_directory_cannot_be_shared_module_path(self):
        local = self.root / ".oneploom/local.json"
        for name in (".oneploom", ".ONEPLOOM/extension"):
            self.write_json(local, {"project_id": "project-a", "project_root": str(self.root),
                                    "module_path": name})
            with self.subTest(name=name):
                self.assert_rejected("invalid_config", lambda: find_module(self.root))

    def test_explicit_custom_installation_is_not_rejected_by_an_unreserved_name(self):
        target = self.root / ".harness/extension"
        target.parent.mkdir()
        self.module.rename(target)
        self.write_json(self.root / ".oneploom/local.json", {
            "project_id": "project-a", "project_root": str(self.root), "module_path": ".harness/extension",
        })
        before = self.files()
        self.assertEqual(find_module(self.root).path, target)
        self.assertEqual(load_connection(self.root).wiki_root, self.wiki)
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
