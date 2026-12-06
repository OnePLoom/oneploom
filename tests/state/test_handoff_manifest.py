"""같은 파일의 모든 참조와 미생성/유실의 구분을 실제 Windows 관측으로 확인한다."""

import copy
from dataclasses import replace
import hashlib
import json
import os
from types import MappingProxyType
import unittest

from oneploom.errors import Problem
from oneploom.state.handoff_manifest import build_file_manifest, validate_file_manifest
from tests.state import test_handoff_records as fixture


@unittest.skipUnless(os.name == "nt", "실제 Windows 파일 관측과 인계 목록")
class HandoffManifestTests(unittest.TestCase):
    setUp = fixture.HandoffRecordTests.setUp
    tx = fixture.HandoffRecordTests.tx
    references = fixture.HandoffRecordTests.references
    inputs = fixture.HandoffRecordTests.inputs
    make_backup = fixture.HandoffRecordTests.make_backup
    prepare = fixture.HandoffRecordTests.prepare
    target_tx = fixture.HandoffRecordTests.target_tx
    record_tx = fixture.HandoffRecordTests.record_tx
    observed = fixture.HandoffRecordTests.observed
    receive = fixture.HandoffRecordTests.receive
    release = fixture.HandoffRecordTests.release
    activate = fixture.HandoffRecordTests.activate

    def register(self, identifier, path, body=b"original", root="state"):
        if root == "state":
            target = self.state / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        with self.tx(write=True) as db:
            db.execute("INSERT INTO artifacts(id,plan_id,role,root,path,sha256) VALUES(?,'plan-a','candidate',?,?,?)",
                       (identifier, root, path, hashlib.sha256(body).hexdigest()))

    def test_never_created_active_is_explicit_absence_without_fake_hash(self):
        before = self.db_path.read_bytes()
        self.assertEqual(build_file_manifest(self.inputs()), [{"refs": [{"kind": "active", "id": "active.md"}],
            "root": "state", "path": "active.md", "presence": "absent", "basis": {"kind": "not_created"}}])
        self.assertFalse((self.state / "active.md").exists())
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_existing_active_keeps_observed_content(self):
        (self.state / "active.md").write_bytes(b"current progress")
        observed = self.inputs()
        item, = build_file_manifest(observed)
        self.assertEqual((item["presence"], item["sha256"], item["size"]),
                         ("present", hashlib.sha256(b"current progress").hexdigest(), 16))
        self.assertEqual(item["basis"], {"kind": "observed", "identity": observed.active.file.identity,
                                        "file_id": observed.active.file.file_id})

    def test_reference_cannot_change_physical_file_id(self):
        (self.state / "active.md").write_bytes(b"current progress")
        inventory = self.inputs()
        changed = replace(inventory.active, file=replace(inventory.active.file, file_id="different-file"))
        with self.assertRaises(Problem) as caught:
            build_file_manifest(replace(inventory, active=changed))
        self.assertEqual(caught.exception.reason, "invalid_handoff_payload")

    def test_two_artifacts_share_one_body_and_keep_both_references(self):
        self.register("candidate-a", "copies/note")
        self.register("candidate-b", "copies/note")
        value = build_file_manifest(self.inputs())
        item, = [item for item in value if item["presence"] == "present"]
        self.assertEqual(item["refs"], [{"kind": "artifact", "id": "candidate-a"}, {"kind": "artifact", "id": "candidate-b"}])
        self.assertEqual(item["path"], "copies/note")

    def test_case_aliases_keep_original_db_references_without_duplicate_copy(self):
        self.register("lower", "notes/data")
        self.register("upper", "NOTES/DATA")
        before = self.db_path.read_bytes()
        value = build_file_manifest(self.inputs())
        item, = [item for item in value if item["presence"] == "present"]
        self.assertEqual({ref["id"] for ref in item["refs"]}, {"lower", "upper"})
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_backup_member_indexes_preserve_repeated_and_absent_originals(self):
        def change(value, folder):
            value["files"].append({"role": "active", "root": "state", "original_path": "active.md",
                                   "presence": "absent", "reason": "not created"})
            value["files"].append(value["files"][0] | {"artifact_id": "second", "path": "FILES/LOG"})
        folder, raw = self.make_backup(change=change)
        before = (folder / "manifest.json").read_bytes()
        value = build_file_manifest(self.inputs())
        item, = [item for item in value if item["path"].endswith("files/log")]
        self.assertEqual(item["refs"], [{"kind": "backup_member", "id": "backup-a", "index": 1},
                                       {"kind": "backup_member", "id": "backup-a", "index": 3}])
        manifest, = [item for item in value if item["path"].endswith("manifest.json")]
        self.assertEqual(manifest["refs"], [{"kind": "backup", "id": "backup-a"}])
        self.assertEqual((folder / "manifest.json").read_bytes(), before)
        self.assertEqual(json.loads(before), raw)

    def test_code_and_wiki_artifacts_do_not_become_state_file_copies(self):
        self.register("code", "outside/code", root="code")
        self.register("wiki", "outside/wiki", root="wiki")
        self.assertEqual([item["path"] for item in build_file_manifest(self.inputs())], ["active.md"])
        self.assertFalse((self.state / "outside").exists())

    def test_registered_file_omission_is_not_success(self):
        self.register("required", "log")
        observed = self.inputs()
        with self.assertRaises(Problem) as caught:
            build_file_manifest(replace(observed, files=()))
        self.assertEqual(caught.exception.reason, "invalid_handoff_payload")

    def test_database_registration_cannot_be_removed_by_omitting_grouped_observation(self):
        self.register("required", "log")
        observed = self.inputs()
        changed = replace(observed, registered=replace(observed.registered, files=()))
        item, = [item for item in build_file_manifest(changed) if item["path"] == "log"]
        self.assertEqual(item["refs"], [{"kind": "artifact", "id": "required"}])

    def test_unregistered_non_active_file_is_not_adopted(self):
        (self.state / "active.md").write_bytes(b"progress")
        observed = self.inputs()
        item, = observed.files
        with self.assertRaises(Problem):
            build_file_manifest(replace(observed, files=(replace(item, path="unknown"),), active=None))

    def test_missing_backup_observation_is_not_omitted(self):
        self.make_backup()
        observed = self.inputs()
        with self.assertRaises(Problem):
            build_file_manifest(replace(observed, backups=()))

    def test_recorded_active_absence_is_not_claimed_never_created(self):
        with self.tx(write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,active_hash,state,reason,created_at,ended_at) "
                       "VALUES('old-active','task-a','plan-a','handoff',2,'{}',?,'ended','fixture','now','later')", ("a" * 64,))
        with self.assertRaises(Problem) as caught:
            build_file_manifest(self.inputs())
        self.assertEqual(caught.exception.reason, "invalid_handoff_payload")

    def test_old_active_observation_is_preserved_without_overwriting_current_body(self):
        (self.state / "active.md").write_bytes(b"new text")
        with self.tx(write=True) as db:
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,sequence,input_json,active_hash,state,reason,created_at,ended_at) "
                       "VALUES('old-active','task-a','plan-a','handoff',2,'{}',?,'ended','fixture','now','later')", ("a" * 64,))
        before = self.db_path.read_bytes()
        item, = build_file_manifest(self.inputs())
        self.assertEqual(item["sha256"], hashlib.sha256(b"new text").hexdigest())
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_absence_entry_survives_real_database_copy_and_receipt(self):
        self.prepare(include_active=False)
        entry, = json.loads(self.prepared.payload_json)["files"]
        self.assertEqual(entry["presence"], "absent")
        self.assertEqual(self.copied, ())
        active = self.activate(self.release(self.receive()))
        self.assertEqual(active.phase, "active")
        self.assertFalse((self.target_root / "active.md").exists())

    def test_malformed_manifests_do_not_turn_missing_files_into_absence(self):
        self.register("required", "log")
        good = build_file_manifest(self.inputs())
        cases = []
        for change in (
            lambda value: value[0].update(sha256="0" * 64),
            lambda value: value[0].update(basis={"kind": "cleaned"}),
            lambda value: value[1].update(refs=[]),
            lambda value: value[1].update(root="wiki"),
            lambda value: value[1].update(path="../escape"),
            lambda value: value[1].update(path="state.db"),
            lambda value: value[1].update(size=True),
            lambda value: value[1].update(basis={"kind": "observed", "identity": ""}),
            lambda value: value[1]["refs"].append(value[1]["refs"][0]),
            lambda value: value.append(copy.deepcopy(value[1])),
            lambda value: value.reverse(),
        ):
            value = copy.deepcopy(good)
            change(value)
            cases.append(value)
        for value in cases:
            with self.subTest(value=value), self.assertRaises((ValueError, Problem)):
                validate_file_manifest(value)

    def test_unknown_reference_kind_and_invalid_member_index_are_rejected(self):
        self.make_backup()
        value = build_file_manifest(self.inputs())
        item = next(item for item in value if item["path"].endswith("files/log"))
        for ref in ({"kind": "unknown", "id": "x"}, {"kind": "backup_member", "id": "backup-a", "index": True},
                    {"kind": "backup_member", "id": "backup-a", "index": -1}):
            item["refs"] = [ref]
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                validate_file_manifest(value)

    def test_actual_body_with_missing_registration_ref_is_not_dropped(self):
        self.register("required", "log")
        observed = self.inputs()
        records = dict(observed.registered.references.records)
        records["artifacts"] = ()
        changed = replace(observed, registered=replace(observed.registered,
            references=replace(observed.registered.references, records=MappingProxyType(records))))
        with self.assertRaises(Problem):
            build_file_manifest(changed)

    def test_forged_reference_data_with_unchanged_database_hash_is_rejected_on_prepare(self):
        from oneploom.platforms.windows import files
        from oneploom.state import handoff_records
        observed = self.inputs()
        data = dict(observed.registered.references.records)
        data["active_observations"] = ({"id": "forged"},)
        # 실제 active가 있으면 과거 관측을 그대로 보존하므로 형식 검사만으로는 조작을 찾지 못한다.
        (self.state / "active.md").write_bytes(b"progress")
        actual = self.inputs()
        changed = replace(actual, registered=replace(actual.registered,
            references=replace(actual.registered.references, records=MappingProxyType(data))))
        source = handoff_records.HandoffLocation(str(self.db_path), actual.registered.root_identity,
                                                 files.observe_file(self.db_path).identity)
        target = handoff_records.HandoffLocation(str(self.state.parent / "target/state.db"), "root", "file")
        before = self.db_path.read_bytes()
        with self.assertRaises(Problem) as caught, self.tx(write=True) as db:
            handoff_records.prepare_handoff_record(db, handoff_id="handoff-a", source=source,
                                                  target=target, inventory=changed)
        self.assertEqual(caught.exception.reason, "handoff_input_changed")
        self.assertEqual(self.db_path.read_bytes(), before)
