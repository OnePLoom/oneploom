"""JSON과 운영 설정의 형식 및 원본 보존 검사."""

import json
from pathlib import Path
import tempfile
import unittest

from oneploom.errors import Problem
from oneploom.projects.config import parse_settings, read_json


class JsonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.json"

    def test_invalid_json_and_duplicate_keys_preserve_bytes(self):
        for content in [b"{", b"\xff", b'{"id":"one","id":"two"}', b'{"wiki":{"path":null,"path":"docs"}}', b'{"launch":NaN}', b'Infinity']:
            self.path.write_bytes(content)
            with self.subTest(content=content), self.assertRaises(Problem):
                read_json(self.path)
            self.assertEqual(self.path.read_bytes(), content)


class SettingsTests(unittest.TestCase):
    def test_default_does_not_create_saved_choices(self):
        local = {}
        self.assertEqual(parse_settings(local), (None, None))
        self.assertEqual(local, {})

    def test_explicit_choices_preserve_values_without_running_them(self):
        local = {"wiki_path": "C:/자료/WIKI", "codex_path": "C:/도구 폴더/codex.exe"}
        before = json.dumps(local)
        wiki, codex = parse_settings(local)
        self.assertEqual(wiki, Path(local["wiki_path"]))
        self.assertEqual(codex, Path(local["codex_path"]))
        self.assertEqual(json.dumps(local), before)

    def test_invalid_codex_path_does_not_echo_its_value(self):
        for value in [None, 1, "", "codex", "C:relative", "\\\\host\\share\\codex.exe", "https://SECRET_VALUE"]:
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                parse_settings({"codex_path": value})
            self.assertEqual(caught.exception.reason, "invalid_config")
            self.assertNotIn("SECRET_VALUE", str(caught.exception))

    def test_codex_owned_settings_are_not_saved_in_project_connection(self):
        samples = [{"launch": {"args": ["--sandbox", "workspace-write"], "context": "a" * 64}},
                   {"sandbox_mode": "workspace-write"}, {"approval_policy": "never"},
                   {"model": "chosen"}, {"default_permissions": ":workspace"},
                   {"permissions": {}}, {"profile": "user"}]
        for value in samples:
            before = json.dumps(value)
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                parse_settings(value)
            self.assertEqual(caught.exception.reason, "invalid_config")
            self.assertEqual(json.dumps(value), before)

    def test_only_operational_fields_are_allowed(self):
        for value in (None, [], {"module_path": "other"}, {"project_id": "a"}, {"future": True}):
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                parse_settings(value)
            self.assertEqual(caught.exception.reason, "invalid_config")

    def test_missing_and_explicit_null_are_different(self):
        self.assertEqual(parse_settings({}), (None, None))
        for key in ("wiki_path", "codex_path"):
            with self.subTest(key=key), self.assertRaises(Problem):
                parse_settings({key: None})

    def test_unpaired_unicode_is_rejected_in_paths(self):
        samples = [{"wiki_path": "C:/bad\ud800"}, {"codex_path": "C:/bad\udfff"}]
        for value in samples:
            with self.subTest(value=value), self.assertRaises(Problem) as caught:
                parse_settings(value)
            self.assertEqual(caught.exception.reason, "invalid_config")
