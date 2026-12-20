"""복원할 코드 범위와 WIKI 문서 선택이 서로의 허가를 확대하지 않는지 확인한다."""

import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

from oneploom import cli
from oneploom.platforms.windows import files
from tests.projects.fixtures import ConnectionFixture


@unittest.skipUnless(os.name == "nt", "Windows 문서 후보와 CLI")
class SelectionTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("/.oneploom/\n")
        self.connect_wiki(self.wiki, clear_codex=True)
        for name in ("src/primary", "tests/primary", "src/second", "무관한 폴더"):
            folder = self.root / name
            folder.mkdir(parents=True)
            (folder / "example.py").write_bytes(b"do not read")
        (self.root / "README.md").write_bytes(b"code readme")
        for name in ("period.md", "실행 계약.md", "second.md", "unregistered.md"):
            (self.wiki / name).write_bytes(b"do not read")
        self.entries = [
            dict(root="wiki", path="period.md", scope="common", role="contract"),
            dict(root="wiki", path="period.md", scope="primary", role="contract", section="승인"),
            dict(root="wiki", path="period.md", scope="second", role="contract", section="반환"),
            dict(root="wiki", path="실행 계약.md", scope="primary", role="requirements"),
            dict(root="wiki", path="second.md", scope="second", role="decision"),
            dict(root="code", path="README.md", scope="primary", role="development"),
        ]
        self.write_json(self.mapping, {"entries": self.entries})

    def query(self, *options, code=0, cwd=None):
        before = self.files()
        with contextlib.chdir(cwd or self.root), contextlib.redirect_stdout(io.StringIO()) as stream, \
                patch("oneploom.commands.reconstruct.discover_codex") as discover:
            actual = cli.main(["reconstruct", *options, "--json"])
        self.assertEqual(actual, code, stream.getvalue())
        discover.assert_not_called()
        self.assertEqual(self.files(), before)
        result = json.loads(stream.getvalue())
        if "--summary" in options or "--choices" in options:
            self.assertNotIn(self.base.name, stream.getvalue())
        return result

    def test_selection_order_preserves_one_common_document_and_each_feature_section(self):
        first = self.query("--choices", "--feature", "second", "--feature", "primary")
        second = self.query("--choices", "--feature", "primary", "--feature", "second",
                            "--feature", "primary")
        self.assertEqual(first, second)
        self.assertEqual(len(first["documents"]), 3)
        common = first["documents"][0]
        self.assertEqual(common["path"], "period.md")
        self.assertEqual([(item["scope"], item["section"]) for item in common["references"]],
                         [("common", ""), ("primary", "승인"), ("second", "반환")])
        self.assertEqual([item.get("read_only", False) for item in common["references"]], [True, False, False])
        self.assertEqual(first["code_hints"], ["src/primary", "src/second", "tests/primary"])
        self.assertNotIn("README.md", str(first))

    def test_exact_feature_scoped_hints_do_not_select_files_or_other_features(self):
        # 목록을 만드는 동안 본문을 읽지 않으므로 파일 하나의 이름을 대화에 미리 노출하지 않는다.
        (self.root / "src/primary.py").write_bytes(b"token=EXCLUDED_VALUE\n")
        result = self.query("--choices", "--feature", "primary", "--exclude", "tests")
        self.assertEqual(result["code_hints"], ["src/primary"])
        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(cli.main(["reconstruct", "--choices", "--feature", "primary"]), 0)
        self.assertIn("src/primary.py", stream.getvalue())
        self.assertNotIn("EXCLUDED_VALUE", stream.getvalue())
        self.assertEqual([doc["path"] for doc in result["documents"]], ["period.md", "실행 계약.md"])
        self.assertNotIn("반환", str(result))
        subdir = self.query("--choices", "--feature", "primary", cwd=self.root / "tests")
        self.assertEqual(subdir["code_hints"], ["tests/primary"])
        file_only = self.query("--choices", "--feature", "primary", "--scope", "src/primary/example.py")
        self.assertEqual(file_only["code_hints"], [])
        self.assertEqual(self.query("--preview", "--feature", "primary", code=3)["reason"],
                         "feature_scope_required")

    def test_unknown_name_never_expands_to_common_or_all(self):
        result = self.query("--choices", "--feature", "api", code=3)
        self.assertEqual(result["features"], ["primary", "second"])
        self.assertEqual(result["documents"], [])
        self.assertEqual(result["code_hints"], [])
        reply = self.query("--preview", "--feature", "primary", "--feature", "api",
                           "--scope", "src", "--summary", code=3)
        self.assertEqual(reply["reason"], "unknown_feature")
        self.assertNotIn("counts", reply)

    def test_multiple_selected_documents_and_limit_are_independent_of_source_inventory(self):
        options = ("--preview", "--scope", "src/primary", "--feature", "primary",
                   "--document", "실행 계약.md", "--document", "period.md",
                   "--document", "PERIOD.md", "--max-documents", "1")
        result = self.query(*options)
        self.assertEqual(result["inventory"]["includes"], ["src/primary"])
        self.assertEqual(len(result["targets"]["documents"]), 2)
        summary = self.query(*options, "--summary")
        self.assertEqual(summary["files"], result["files"])
        self.assertEqual(summary["counts"]["code"]["available"], 1)
        self.assertEqual(summary["targets"], {"goal": "selected", "max_documents": 1,
                         "selected_count": 2, "feature_count": 1, "unavailable": 0})
        for private in ("period.md", "실행 계약.md", "primary", "example.py"):
            self.assertNotIn(private, str(summary))
        goal = self.query("--preview", "--scope", "src", "--max-documents", "1")["targets"]
        self.assertEqual((goal["goal"], goal["max_documents"]), ("all_core", 1))

    def test_foreign_excluded_unregistered_or_missing_targets_are_not_user_approved(self):
        scope = ("--preview", "--summary", "--scope", "src", "--feature", "primary", "--document")
        for value in ("second.md", "unregistered.md", "README.md", "1", "map.json"):
            with self.subTest(value=value):
                self.assertEqual(self.query(*scope, value, code=3)["reason"], "unknown_document")
        for value in ("../README.md", "docs/../period.md", str(self.wiki / "period.md")):
            with self.subTest(value=value):
                self.assertEqual(self.query(*scope, value, code=2)["reason"], "invalid_document_path")
        (self.wiki / "period.md").rename(self.wiki / "different.md")
        self.assertEqual(self.query("--choices", "--feature", "primary")["unavailable"], 1)
        self.assertEqual(self.query(*scope, "period.md", code=3)["reason"], "unknown_document")

    def test_missing_map_preserves_unmapped_preview(self):
        self.mapping.rename(self.wiki / "old.json")
        self.assertEqual(self.query("--choices", code=3)["reason"], "map_unavailable")
        report = self.query("--preview", "--summary", "--scope", "src")
        self.assertEqual(report["counts"]["code"]["available"], 2)

    def test_a_map_cannot_enable_reading_a_sensitive_file_as_a_nested_map(self):
        self.write_json(self.mapping, {"entries": self.entries, "maps": ["credentials.json"]})
        self.write_json(self.wiki / "credentials.json", {"entries": self.entries})
        with patch("oneploom.wiki.mapping.read_observed_file", wraps=files.read_observed_file) as read:
            self.assertEqual(self.query("--choices", code=3)["reason"], "map_unavailable")
        self.assertEqual([call.args[0] for call in read.call_args_list], [self.mapping])

    def test_split_map_keeps_documents_but_not_the_registry_itself(self):
        self.write_json(self.mapping, {"maps": ["child.json"]})
        self.write_json(self.wiki / "child.json", {"entries": self.entries + [
            dict(root="wiki", path="child.json", scope="primary", role="index")]})
        result = self.query("--choices", "--feature", "primary")
        self.assertEqual([doc["path"] for doc in result["documents"]], ["period.md", "실행 계약.md"])
        self.assertEqual(result["unavailable"], 1)

    def test_terminal_guidance_and_selection_use_the_same_cli(self):
        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(cli.main(["reconstruct"]), 0)
            self.assertEqual(cli.main(["reconstruct", "--choices", "--feature", "primary"]), 0)
            self.assertEqual(cli.main(["reconstruct", "--preview", "--scope", "src/primary",
                                       "--feature", "primary", "--document", "period.md",
                                       "--max-documents", "1"]), 0)
        for text in ("--choices", "토큰", "선택 문서 1개", "1. period.md", "승인", "착수 한도"):
            self.assertIn(text, stream.getvalue())

    def test_internal_wiki_exclusion_applies_to_both_documents_and_maps(self):
        wiki = self.root / "docs"
        self.wiki.rename(wiki)
        self.connect_wiki(wiki)
        filtered = self.query("--choices", "--exclude", "docs/period.md")
        self.assertEqual(filtered["unavailable"], 1)
        self.assertNotIn("period.md", str(filtered))
        with patch("oneploom.wiki.mapping.read_observed_file") as read:
            self.assertEqual(self.query("--choices", "--exclude", "docs", code=3)["reason"], "map_unavailable")
        read.assert_not_called()

    def test_changed_map_invalidates_choices_without_retry_or_path_disclosure(self):
        def modify(path):
            self.write_json(path, {"entries": self.entries[1:]})
            return files.observe_file(path)
        with patch("oneploom.wiki.mapping.observe_file", side_effect=modify):
            with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as stream:
                code = cli.main(["reconstruct", "--choices", "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(stream.getvalue())["reason"], "map_changed")
        self.assertNotIn(self.base.name, stream.getvalue())

    def test_mixed_roles_do_not_substitute_one_features_contract_for_another(self):
        args = ("--inspect", "--scope", "src", "--feature", "primary", "--feature", "second")
        rows = [self.entries[3], dict(root="wiki", path="period.md", scope="primary", role="contract"),
                dict(root="wiki", path="second.md", scope="second", role="requirements")]
        self.write_json(self.mapping, {"entries": rows})
        inspected = self.query(*args)
        self.assertEqual(inspected["wiki_references"]["by_scope"], [
            {"scope": "primary", "roles": ["contract", "requirements"]},
            {"scope": "second", "roles": ["requirements"]},
        ])
        self.assertEqual(inspected["wiki_references"]["unresolved_contracts"], 1)
        self.assertEqual(inspected["wiki_references"]["unresolved_requirements"], 0)
        rows.append(dict(root="wiki", path="period.md", scope="common", role="contract"))
        self.write_json(self.mapping, {"entries": rows})
        summary = self.query(*args, "--summary")
        self.assertEqual(summary["wiki_references"]["unresolved_contracts"], 1)
        self.assertNotIn("by_scope", summary["wiki_references"])
        self.assertNotIn("second", str(summary))
        rows.append(dict(root="wiki", path="period.md", scope="second", role="contract"))
        self.write_json(self.mapping, {"entries": rows})
        ready = self.query(*args)
        self.assertEqual(ready["wiki_references"]["unresolved_contracts"], 0)
        self.assertEqual(ready["checked"]["wiki"], 3)
        partial = self.query(*args, "--document", "second.md")
        self.assertEqual(partial["checked"]["wiki"], 1)
        self.assertEqual(partial["wiki_references"]["unresolved_contracts"], 2)
        self.assertEqual(partial["wiki_references"]["unresolved_requirements"], 1)
        self.assertEqual(partial["wiki_references"]["by_scope"][0], {"scope": "primary", "roles": []})
        self.assertNotIn("period.md", str(partial))

    def test_document_selection_uses_its_own_scopes_and_masks_suspect_names(self):
        name = "token=SYNTHETIC_VALUE"
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", path="period.md", scope=name, role="requirements"),
            dict(root="code", path="README.md", scope=name, role="contract"),
        ]})
        self.assertNotIn(name, str(self.query("--choices")))
        self.assertNotIn(name, str(self.query("--choices", "--feature", name + "X", code=3)))
        result = self.query("--inspect", "--scope", ".", "--document", "period.md")
        self.assertNotIn(name, str(result))
        self.assertEqual(result["wiki_references"]["unresolved_contracts"], 1)
        self.assertEqual(result["wiki_references"]["by_scope"], [{"scope": "(생략)", "roles": ["requirements"]}])

    def test_failed_section_and_excluded_content_cannot_count_as_checked(self):
        self.write_json(self.mapping, {"entries": [self.entries[0], self.entries[2], self.entries[3]]})
        args = ("--inspect", "--scope", "src", "--feature", "primary")
        bad = self.query(*args, code=3)
        self.assertEqual(bad["findings"], {"section_missing": 1})
        self.assertEqual(bad["checked"]["wiki"], 1)
        self.assertEqual(bad["wiki_references"]["by_scope"], [{"scope": "primary", "roles": ["requirements"]}])
        (self.wiki / "period.md").write_bytes("# 공통\n초\n# 반환\nSECOND_BODY".encode())
        ok = self.query(*args)
        item = next(i for i in ok["files"] if i["path"] == "period.md")
        self.assertEqual(item["sections"]["ranges"], [[1, 2]])
        self.assertNotIn("SECOND_BODY", str(ok))
        self.assertEqual(ok["wiki_references"]["by_scope"][0], {"scope": "common", "roles": ["contract"]})
