import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.wiki.mapping import Role, locate_documents
from tests.test_file_rename import set_junction


@unittest.skipUnless(os.name == "nt", "실제 Windows 문서 연결")
class MappingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="oneploom-document-map-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.code, self.wiki = self.base / "code", self.base / "WIKI # 한글"
        self.code.mkdir(); self.wiki.mkdir()
        self.document = self.wiki / "요구 조건.md"
        self.document.write_text("# 실제 요구\n\n내용은 조회 결과에 복제하지 않습니다.\n", encoding="utf8")
        self.entry = {"role": "requirements", "scope": "common", "root": "wiki", "path": self.document.name}
        self.mapping = self.wiki / "map.json"
        self.save({"entries": [self.entry]})

    def save(self, value, path=None):
        (path or self.mapping).write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    def locate(self, **options):
        return locate_documents(self.code, self.wiki, **({"roles": ["requirements"]} | options))

    def reasons(self, result):
        return {issue["reason"] for issue in result["issues"]}

    def test_only_direct_context_requirements_are_read_across_maps(self):
        leaf = dict(self.entry, scope="leaf", context=["group"])
        shared = dict(self.entry, scope="group", context=["other"])
        self.save({"entries": [self.entry, leaf], "maps": ["sub.json"]})
        self.save({"entries": [shared, dict(self.entry, scope="other"),
                              dict(self.entry, scope="group", role="contract", path="missing.md")]},
                  self.wiki / "sub.json")
        result = self.locate(scopes=["leaf"])
        self.assertFalse(result["issues"])
        refs = result["entries"][0]["references"]
        self.assertEqual([r["scope"] for r in refs], ["common", "leaf", "group"])
        self.assertEqual([r["scope"] for r in refs if r.get("read_only")], ["group"])
        self.assertEqual(len(self.locate()["entries"][0]["references"]), 1)
        for context in ([], ["leaf"], ["common"], "group", ["group", "group"], [1]):
            with self.subTest(context=context):
                self.save({"entries": [dict(leaf, context=context)]})
                self.assertIn("invalid_entry", self.reasons(self.locate(scopes=["leaf"])))
        self.save({"entries": [leaf, dict(self.entry, scope="group", role="contract")]})
        self.assertIn("unknown_context", self.reasons(self.locate(scopes=["leaf"])))

    def test_exact_roles_common_and_selected_scopes_preserve_all_references(self):
        contract = self.code / "contract.json"
        contract.write_text("{}")
        self.save({"entries": [self.entry,
                              self.entry | {"scope": "validation", "section": "실제 요구"},
                              self.entry | {"scope": "check"},
                              {"role": "contract", "scope": "validation", "root": "code", "path": contract.name}]})
        before = self.mapping.read_bytes(), self.document.read_bytes(), contract.read_bytes()
        result = self.locate(roles=["requirements", "contract"], scopes=["validation"])
        self.assertEqual(result["issues"], [])
        self.assertEqual(len(result["entries"]), 2)
        document = result["entries"][0]
        self.assertEqual([r["scope"] for r in document["references"]], ["common", "validation"])
        self.assertEqual(document["references"][1]["section_status"], "not_checked")
        self.assertFalse(document["content_read"])
        self.assertNotIn("내용은 조회", json.dumps(result, ensure_ascii=False))
        self.assertEqual(before, (self.mapping.read_bytes(), self.document.read_bytes(), contract.read_bytes()))

    def test_split_and_single_maps_have_same_document_relationships(self):
        (self.wiki / "maps").mkdir()
        child = self.wiki / "maps/feature.json"
        extra = self.entry | {"scope": "validation"}
        self.save({"entries": [self.entry, extra]})
        single = self.locate(scopes=["validation"])
        self.save({"entries": [extra]}, child)
        self.save({"entries": [self.entry], "maps": ["maps/feature.json"]})
        split = self.locate(scopes=["validation"])
        self.assertEqual(split["issues"], [])
        for result in (single, split):
            for entry in result["entries"]:
                for reference in entry["references"]:
                    reference.pop("source"); reference.pop("position")
        self.assertEqual(single, split)

    def test_query_lists_only_registered_scopes_and_does_not_read_documents(self):
        self.save({"entries": [self.entry | {"scope": "입력 검증"}, self.entry | {"role": "contract"}]})
        with patch.object(Path, "read_text", side_effect=AssertionError("unexpected document read")):
            result = locate_documents(self.code, self.wiki, listing=True)
        self.assertEqual(result["roles"], [role.value for role in Role])
        self.assertEqual(result["registered_roles"], ["contract", "requirements"])
        self.assertEqual(result["scopes"], ["common", "입력 검증"])

    def test_unknown_scope_does_not_select_similarly_named_or_all_scopes(self):
        self.save({"entries": [self.entry | {"scope": "validation"}]})
        result = self.locate(scopes=["valid"])
        self.assertEqual(result["entries"], [])
        self.assertEqual(self.reasons(result), {"scope_not_registered", "role_not_registered"})

    def test_invalid_queries_never_read_maps(self):
        for options in ({"roles": []}, {"roles": ["unknown"]}, {"roles": [{}]},
                        {"roles": "requirements"}, {"scopes": [""]}, {"scopes": [" validation"]},
                        {"scopes": ["validation\nother"]}, {"listing": True}):
            with self.subTest(options=options), patch("oneploom.wiki.mapping._load") as read:
                with self.assertRaises(Problem):
                    self.locate(**options)
                read.assert_not_called()

    def test_absent_empty_invalid_or_duplicate_keys_are_not_empty_success(self):
        cases = [('{}', "map_unconfigured"), ('{"entries":[]}', "map_unconfigured"),
                 ('{"entries":[],"entries":[]}', "invalid_map"), ('[]', "invalid_map"),
                 ('{"entries":NaN}', "invalid_map"), ('{"entries":{}}', "invalid_entries"),
                 ('{"unknown":"PRIVATE_VALUE"}', "invalid_map"), ('bad PRIVATE_VALUE', "invalid_map")]
        for body, reason in cases:
            with self.subTest(reason=reason):
                self.mapping.write_text(body, encoding="utf8")
                result = self.locate()
                self.assertIn(reason, self.reasons(result))
                self.assertNotIn("PRIVATE_VALUE", json.dumps(result))
                self.assertEqual(self.mapping.read_text(encoding="utf8"), body)
        self.mapping.unlink()
        self.assertIn("map_not_found", self.reasons(self.locate()))
        self.assertFalse(self.mapping.exists())

    def test_bad_entries_are_reported_without_discarding_other_valid_relationships(self):
        for changes in ({"role": "PRIVATE_VALUE"}, {"root": "PRIVATE_VALUE"}, {"scope": ""},
                        {"section": ""}, {"section": None}, {"path": "C:/PRIVATE_VALUE.md"},
                        {"scope": "\ud800"}, {"section": "\ud800"}, {"path": "\ud800.md"},
                        {"path": "../PRIVATE_VALUE.md"}, {"path": "note.md:secret"},
                        {"path": ".git/config"}, {"path": ".oneploom/state/active.md"},
                        {"path": "https://example.org/doc"}, {"extra": "PRIVATE_VALUE"}):
            with self.subTest(changes=changes):
                self.mapping.write_text(json.dumps({"entries": [self.entry, self.entry | changes]}), encoding="utf8")
                result = self.locate()
                self.assertEqual(len(result["entries"]), 1)
                self.assertIn("invalid_entry", self.reasons(result))
                self.assertNotIn("PRIVATE_VALUE", json.dumps(result))

    def test_missing_document_and_duplicate_relationship_have_distinct_results(self):
        self.save({"entries": [self.entry, self.entry | {"path": "absent.md"}, self.entry]})
        result = self.locate()
        self.assertEqual(self.reasons(result), {"document_not_found", "duplicate_entry"})
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(len(result["entries"][0]["references"]), 2)
        self.assertFalse((self.wiki / "absent.md").exists())

    def test_submap_errors_are_not_silently_omitted(self):
        child = self.wiki / "child.json"
        for data, expected in (({"maps": ["deeper.json"]}, "invalid_map"), ({}, "map_unconfigured")):
            with self.subTest(data=data):
                self.save(data, child)
                self.save({"entries": [self.entry], "maps": ["child.json", "missing.json", "../PRIVATE_VALUE"]})
                result = self.locate()
                self.assertTrue({expected, "map_not_found", "invalid_map_path"} <= self.reasons(result))
                self.assertEqual(len(result["entries"]), 1)
        self.save({"entries": [self.entry]}, child)
        self.save({"maps": ["child.json", "child.json"]})
        self.assertIn("duplicate_map", self.reasons(self.locate()))

    def test_private_sources_are_rejected_before_opening_and_other_maps_stay_unnamed(self):
        self.save({"entries": [self.entry]}, self.wiki / "auth.json")
        self.save({"entries": [self.entry, self.entry | {"path": ".env"}],
                   "maps": ["auth.json", "unrelated.json"]})
        with patch("oneploom.wiki.mapping.read_observed_file", wraps=files.read_observed_file) as read:
            result = self.locate()
        read.assert_called_once_with(self.mapping)
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(self.reasons(result), {"invalid_entry", "invalid_map_path", "map_not_found"})
        missing = next(issue for issue in result["issues"] if issue["reason"] == "map_not_found")
        self.assertEqual((missing["source"], missing["map_position"]), ("map.json", 2))
        for name in ("auth.json", ".env", "unrelated.json"):
            self.assertNotIn(name, json.dumps(result))

    def test_private_registration_is_reported_only_for_its_role_or_full_inventory(self):
        self.save({"entries": [self.entry], "maps": ["other.json"]})
        private = dict(self.entry, role="decision", path="secrets/notes.md")
        self.save({"entries": [private]}, self.wiki / "other.json")
        result = self.locate()
        self.assertEqual(result["issues"], [])
        self.assertEqual(len(result["entries"]), 1)
        for query in ({"roles": ["requirements", "decision"]}, {"roles": [], "listing": True}):
            with self.subTest(query=query):
                result = self.locate(**query)
                self.assertIn("invalid_entry", self.reasons(result))
                self.assertEqual(result["issues"][0]["map_position"], 1)
                for name in ("other.json", "secrets", "notes.md"):
                    self.assertNotIn(name, json.dumps(result))
        self.assertEqual(result["registered_roles"], ["requirements"])

    def test_map_replaced_during_query_is_reported(self):
        real = files.observe_file
        def changed(path):
            path.write_text('{"entries":[]}', encoding="utf8")
            return real(path)
        with patch("oneploom.wiki.mapping.observe_file", side_effect=changed):
            result = self.locate()
        self.assertIn("map_changed", self.reasons(result))

    def test_registered_junction_is_rechecked_even_when_original_map_is_unchanged(self):
        old, new = self.wiki / "old", self.wiki / "new"
        old.mkdir(); new.mkdir()
        self.save({"entries": [self.entry]}, old / "part.json")
        self.save({"entries": [self.entry | {"role": "contract"}]}, new / "part.json")
        (self.base / "part.json").write_text("PRIVATE_OUTSIDE_MAP", encoding="utf8")
        alias = self.wiki / "maps"
        alias.mkdir(); set_junction(alias, old)
        self.addCleanup(lambda: alias.rmdir() if alias.exists() else None)
        self.save({"maps": ["maps/part.json"]})
        original_body = (old / "part.json").read_bytes()
        real = files.observe_file

        for destination in (new, self.base, None):
            with self.subTest(destination=destination):
                if alias.exists():
                    alias.rmdir()
                alias.mkdir(); set_junction(alias, old)
                switched = False

                def retarget(path):
                    nonlocal switched
                    if not switched:
                        alias.rmdir()
                        if destination is not None:
                            alias.mkdir(); set_junction(alias, destination)
                        switched = True
                    return real(path)

                with patch("oneploom.wiki.mapping.observe_file", side_effect=retarget):
                    result = self.locate()
                changed = [issue for issue in result["issues"] if issue["reason"] == "map_changed"]
                self.assertEqual([issue["source"] for issue in changed], ["maps/part.json"])
                self.assertEqual((old / "part.json").read_bytes(), original_body)
                self.assertNotIn("PRIVATE_OUTSIDE_MAP", json.dumps(result))

        alias.mkdir(); set_junction(alias, new)
        refreshed = self.locate(roles=["contract"])
        self.assertEqual(refreshed["issues"], [])
        self.assertEqual(refreshed["entries"][0]["references"][0]["role"], "contract")

    def test_read_permission_error_is_distinct_and_private_exception_text_is_hidden(self):
        with patch("oneploom.wiki.mapping._read_map", side_effect=PermissionError("PRIVATE_VALUE")):
            result = self.locate()
        self.assertIn("map_access_denied", self.reasons(result))
        self.assertNotIn("PRIVATE_VALUE", json.dumps(result))

    def test_busy_map_does_not_read_around_the_failure(self):
        with files.protected_file(self.mapping):
            result = self.locate()
        self.assertIn("file_busy", self.reasons(result))
        self.assertEqual(result["entries"], [])

    def test_hard_links_share_one_document_with_both_roles(self):
        alias = self.wiki / "같은 내용.md"
        os.link(self.document, alias)
        self.save({"entries": [self.entry, self.entry | {"role": "contract", "path": alias.name}]})
        result = self.locate(roles=["requirements", "contract"])
        self.assertEqual(result["issues"], [])
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(len(result["entries"][0]["references"]), 2)

    def test_junction_outside_root_is_rejected_before_reading_an_external_map(self):
        outside = self.base / "outside"; outside.mkdir()
        (outside / "child.json").write_text('{"PRIVATE_VALUE":true}')
        alias = self.wiki / "alias"; alias.mkdir(); set_junction(alias, outside)
        self.addCleanup(alias.rmdir)
        self.save({"entries": [self.entry], "maps": ["alias/child.json"]})
        result = self.locate()
        self.assertIn("invalid_map", self.reasons(result))
        self.assertNotIn("PRIVATE_VALUE", json.dumps(result))

    def test_internal_wiki_and_aliased_private_state_are_separated(self):
        self.wiki = self.code / "docs"; self.wiki.mkdir()
        self.mapping = self.wiki / "map.json"
        (self.wiki / self.document.name).write_text("# Internal", encoding="utf8")
        self.save({"entries": [self.entry]})
        self.assertEqual(self.locate()["issues"], [])
        private = self.code / ".oneploom"; private.mkdir()
        (private / "note.md").write_text("PRIVATE_VALUE")
        alias = self.code / "alias"; alias.mkdir(); set_junction(alias, private)
        self.addCleanup(alias.rmdir)
        self.save({"entries": [self.entry | {"root": "code", "path": "alias/note.md"}]})
        result = self.locate()
        self.assertIn("invalid_document_path", self.reasons(result))
        self.assertEqual(result["entries"], [])
