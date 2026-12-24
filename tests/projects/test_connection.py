"""개인 연결 값에서 실제 내부/외부 WIKI를 해석하고 원문을 보존한다."""

import contextlib
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.projects.connection import resolve_connection
from oneploom.projects.suggestions import first_wiki


@unittest.skipUnless(os.name == "nt", "실제 Windows 파일과 경로 검사")
class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-connection-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "프로젝트 A"
        self.root.mkdir()
        self.wiki = self.root / "문서 WIKI"
        self.wiki.mkdir()
        self.note = self.wiki / "원문.md"
        self.note.write_text("사용자 문서\n", encoding="utf-8")
        self.settings = {"wiki_path": str(self.wiki)}

    def snapshot(self):
        return {str(p.relative_to(self.base)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.base.rglob("*") if p.is_file()}

    def junction(self, link, target):
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_first_suggestion_distinguishes_location_hints_from_unrelated_links(self):
        docs = self.root / "docs"
        local = "[위키]( <문서 WIKI/원문.md> )"
        build = "[빌드](https://example.invalid/build)"
        for name, text, expected in (
            ("README.md", "외부 WIKI를 사용합니다.", None),
            ("README.md", f"External wiki. {build}", None),
            ("AGENTS.override.md", "WIKI는 [여기](../manual)에 있습니다.", None),
            ("README.md", f"별도 위키를 사용합니다. {local}", None),
            ("README.md", "WIKI는 [이곳](../team)에 있습니다. [참여](<문서 WIKI/원문.md>)", None),
            ("README.md", "[외부 WIKI](<문서 WIKI/원문.md>)", None),
            ("README.md", f"{local} {build}", self.wiki),
            ("README.md", f"WIKI는 [여기](<문서 WIKI/원문.md>)에 있습니다. {build}", self.wiki),
            ("README.md", f"[위키][kb] {local}\n\n[kb]: https://example.invalid/guide", None),
            ("AGENTS.md", "[WIKI][kb]\n[kb]: ../manual", None),
            ("README.md", "[위키][]\n\n[위키]: <문서 WIKI/원문.md>", self.wiki),
            ("README.md", f"[KB]: <문서 WIKI/원문.md>\n\n[WIKI][kb] {build}", self.wiki),
            ("AGENTS.md", f"{build} 후 WIKI를 참고합니다.", docs),
            ("AGENTS.md", f"먼저 WIKI를 읽어 주세요. {build}", docs),
            ("README.md", f"[WIKI][missing] {local}", None),
            ("AGENTS.md", "작업할 때 WIKI를 참고하세요.", docs),
            ("README.md", "Wikipedia, wikiClient", docs),
        ):
            with self.subTest(name=name, text=text):
                guide = self.root / name
                guide.write_text(text, encoding="utf8")
                choice = first_wiki(self.root, project_only=True)
                guide.unlink()
                self.assertEqual(choice.suggested, expected)
                self.assertEqual(choice.create, expected == docs)
        self.assertFalse(docs.exists())
        self.assertFalse((self.root / ".oneploom").exists())

    def test_internal_wiki_uses_saved_path_without_project_configuration(self):
        before = self.snapshot()
        with contextlib.chdir(self.base):
            result = resolve_connection(self.root, self.settings)
        self.assertEqual(result.wiki_root, self.wiki)
        self.assertIsNone(result.codex_path)
        self.assertFalse((self.root / ".oneploom").exists())
        self.assertEqual(before, self.snapshot())

    def test_external_wiki_uses_the_same_settings_contract(self):
        external = self.base / "외부 문서 ' B"
        self.wiki.rename(external)
        before = self.snapshot()
        result = resolve_connection(self.root, {"wiki_path": str(external)})
        self.assertEqual(result.wiki_root, external)
        self.assertEqual(before, self.snapshot())

    def test_missing_registration_does_not_guess_a_folder(self):
        with self.assertRaises(Problem) as caught:
            resolve_connection(self.root, {})
        self.assertEqual(caught.exception.reason, "wiki_not_connected")
        self.assertEqual(caught.exception.code, 3)

    def test_saved_path_rejects_relative_uri_and_invalid_values(self):
        for value in [None, "", "docs", "C:docs", "\\docs", "https://SECRET_VALUE", "\\\\host\\share"]:
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                resolve_connection(self.root, {"wiki_path": value})
            self.assertEqual(caught.exception.reason, "invalid_config")
            self.assertNotIn("SECRET_VALUE", str(caught.exception))

    def test_missing_wiki_is_not_created(self):
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            resolve_connection(self.root, {"wiki_path": str(self.root / "missing")})
        self.assertEqual(caught.exception.reason, "wiki_not_found")
        self.assertEqual(before, self.snapshot())

    def test_file_project_root_and_private_state_are_not_wiki(self):
        private = self.root / ".oneploom/state"
        private.mkdir(parents=True)
        for target in (self.note, self.root, private, private.parent):
            with self.subTest(target=target), self.assertRaises(Problem) as caught:
                resolve_connection(self.root, {"wiki_path": str(target)})
            self.assertEqual(caught.exception.reason, "invalid_wiki")
            self.assertEqual(caught.exception.code, 3)

    def test_junction_uses_actual_location_for_internal_and_external_wiki(self):
        external = self.base / "external"
        external.mkdir()
        for name, target in [("inside", self.wiki), ("outside", external)]:
            link = self.root / name
            self.junction(link, target)
            with self.subTest(target=target):
                connected = resolve_connection(self.root, {"wiki_path": str(link)})
                self.assertEqual(connected.wiki_root, target)

    def test_junction_does_not_bypass_project_root_or_private_state_rejection(self):
        private = self.root / ".oneploom"
        private.mkdir()
        for name, target in [("root-link", self.root), ("state-link", private)]:
            link = self.root / name
            self.junction(link, target)
            with self.subTest(target=target), self.assertRaises(Problem) as caught:
                resolve_connection(self.root, {"wiki_path": str(link)})
            self.assertEqual(caught.exception.reason, "invalid_wiki")

    def test_connection_does_not_require_or_generate_a_document_map(self):
        before = self.snapshot()
        self.assertEqual(resolve_connection(self.root, self.settings).wiki_root, self.wiki)
        self.assertFalse((self.wiki / "map.json").exists())
        self.assertEqual(self.snapshot(), before)

    def test_existing_document_map_is_neither_executed_nor_modified(self):
        mapping = self.wiki / "map.json"
        mapping.write_bytes(b"not a connection configuration")
        before = self.snapshot()
        with patch.object(Path, "open", side_effect=AssertionError("document read")):
            self.assertEqual(resolve_connection(self.root, self.settings).wiki_root, self.wiki)
        self.assertEqual(self.snapshot(), before)

    def test_network_or_unknown_drive_is_unsupported(self):
        for kind in (0, 1, 4):
            with self.subTest(kind=kind), patch("oneploom.platforms.windows.paths.ctypes.WinDLL") as native:
                native.return_value.GetDriveTypeW.return_value = kind
                with self.assertRaises(Problem) as caught:
                    resolve_connection(self.root, self.settings)
                self.assertEqual(caught.exception.reason, "unsupported_wiki_location")
                self.assertEqual(caught.exception.code, 5)

    def test_access_error_is_not_missing_folder(self):
        with patch.object(Path, "resolve", side_effect=PermissionError), self.assertRaises(Problem) as caught:
            resolve_connection(self.root, self.settings)
        self.assertEqual(caught.exception.reason, "wiki_access_failed")

    def test_interrupt_during_resolution_is_not_reported_as_success(self):
        before = self.snapshot()
        with patch.object(Path, "resolve", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            resolve_connection(self.root, self.settings)
        self.assertEqual(before, self.snapshot())
