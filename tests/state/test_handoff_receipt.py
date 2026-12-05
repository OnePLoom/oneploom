"""수신 당시의 실제 파일과 이후 원본 확인/활성화의 관측을 Windows에서 대조한다."""

from contextlib import closing
from dataclasses import replace
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest

from oneploom.errors import Problem
from oneploom.state import handoff_records as records
from oneploom.state.handoff_format import validate_receipt
from tests.state import test_handoff_records as fixture


@unittest.skipUnless(os.name == "nt", "Windows 실제 인계 파일 수신")
class HandoffReceiptTests(unittest.TestCase):
    setUp = fixture.HandoffRecordTests.setUp
    tx = fixture.HandoffRecordTests.tx
    references = fixture.HandoffRecordTests.references
    make_backup = fixture.HandoffRecordTests.make_backup
    inputs = fixture.HandoffRecordTests.inputs
    prepare = fixture.HandoffRecordTests.prepare
    target_tx = fixture.HandoffRecordTests.target_tx
    record_tx = fixture.HandoffRecordTests.record_tx
    observed = fixture.HandoffRecordTests.observed
    receive = fixture.HandoffRecordTests.receive
    release = fixture.HandoffRecordTests.release
    activate = fixture.HandoffRecordTests.activate

    def replace_file(self, root):
        original = root / "active.md"
        preserved = root.parent / (root.name + "-preserved.md")
        original.rename(preserved)
        shutil.copyfile(preserved, original)
        self.assertEqual(original.read_bytes(), preserved.read_bytes())

    def test_receipt_and_confirmation_keep_source_target_identities(self):
        self.prepare(include_backup=True)
        received = self.receive()
        receipt = json.loads(received.receipt_json)
        self.assertEqual(len(receipt["files"]), len(self.inventory.files))
        self.assertEqual({item["file"]["identity"] for item in receipt["files"]},
                         {item.file.identity for item in self.copied})
        released = self.release(received)
        active = self.activate(released)
        self.assertEqual(received.receipt_json, released.receipt_json)
        self.assertEqual(received.receipt_json, active.receipt_json)
        comparisons = {entry["path"]: entry for entry in json.loads(active.confirmation_json)["files"]}
        for source in self.inventory.files:
            entry = comparisons[source.path]
            self.assertEqual(entry["source"]["identity"], source.file.identity)
            self.assertNotEqual(entry["target"]["identity"], source.file.identity)
            self.assertEqual(entry["source"]["sha256"], entry["target"]["sha256"])

    def test_never_created_active_remains_explicit_absence_through_activation(self):
        self.prepare(include_active=False)
        received = self.receive()
        active = self.activate(self.release(received))
        self.assertEqual(json.loads(received.receipt_json)["files"], [{"path": "active.md", "file": None}])
        self.assertEqual(json.loads(active.confirmation_json)["files"],
                         [{"path": "active.md", "source": None, "target": None}])

    def test_repeat_receipt_rejects_same_bytes_in_another_file(self):
        self.prepare()
        original = self.receive()
        self.replace_file(self.target_root)
        with self.assertRaises(Problem) as caught:
            self.receive(copied=self.observed(self.target_root))
        self.assertEqual(caught.exception.reason, "handoff_receipt_conflict")
        with self.target_tx() as db:
            self.assertEqual(records.read_handoff_record(db, "handoff-a"), original)

    def test_source_replacement_is_rejected_before_release(self):
        self.prepare()
        received = self.receive()
        self.replace_file(self.state)
        with self.assertRaises(Problem) as caught:
            self.release(received)
        self.assertEqual(caught.exception.reason, "handoff_copy_mismatch")
        with self.tx() as db:
            self.assertEqual(records.read_handoff_record(db, "handoff-a"), self.prepared)

    def test_target_replacement_is_rejected_before_release(self):
        self.prepare()
        received = self.receive()
        self.replace_file(self.target_root)
        with self.assertRaises(Problem) as caught:
            self.release(received)
        self.assertEqual(caught.exception.reason, "handoff_receipt_conflict")

    def test_target_replacement_is_rejected_before_activation(self):
        self.prepare()
        released = self.release(self.receive())
        self.replace_file(self.target_root)
        with self.assertRaises(Problem) as caught:
            self.activate(released)
        self.assertEqual(caught.exception.reason, "handoff_receipt_conflict")
        with self.target_tx() as db:
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE id='handoff-a'").fetchone(), ("prepared",))
            self.assertEqual(records.read_handoff_record(db, "handoff-a").phase, records.HandoffPhase.RECEIVED)

    def test_changed_source_content_is_rejected_even_with_same_identity(self):
        self.prepare()
        received = self.receive()
        (self.state / "active.md").write_text("다른 내용", encoding="utf8")
        with self.assertRaises(Problem) as caught:
            self.release(received)
        self.assertEqual(caught.exception.reason, "handoff_copy_mismatch")

    def test_changed_target_content_is_rejected_before_activation(self):
        self.prepare()
        released = self.release(self.receive())
        (self.target_root / "active.md").write_text("다른 내용", encoding="utf8")
        with self.assertRaises(Problem) as caught:
            self.activate(released)
        self.assertEqual(caught.exception.reason, "handoff_copy_mismatch")

    def test_missing_or_wrong_root_observations_cannot_release(self):
        self.prepare()
        received = self.receive()
        first, = self.copied
        for target in ((), (replace(first, root_identity="different"),)):
            with self.subTest(target=target), self.assertRaises(Problem) as caught, self.record_tx() as db:
                records.release_handoff(db, received, location=self.source,
                                        source_files=self.inventory.files, target_files=target)
            self.assertEqual(caught.exception.reason, "handoff_copy_mismatch")

    def test_receipt_cannot_be_recorded_before_reception_or_changed_later(self):
        self.prepare()
        with self.assertRaises(sqlite3.IntegrityError), closing(sqlite3.connect(self.target_path, autocommit=True)) as db:
            db.execute("UPDATE handoffs SET receipt_json='{}'")
        self.receive()
        for statement in ("UPDATE handoffs SET receipt_json='{}'", "UPDATE handoffs SET receipt_json=NULL"):
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError), closing(
                    sqlite3.connect(self.target_path, autocommit=True)) as db:
                db.execute(statement)

    def test_receipt_shape_is_required_by_sql_and_contents_by_reader(self):
        self.prepare()
        with closing(sqlite3.connect(self.target_path, autocommit=True)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE handoffs SET state='received',receipt_id='receipt-a'")
            db.execute("UPDATE handoffs SET state='received',receipt_id='receipt-a',receipt_json='{}'")
        with self.assertRaises(Problem) as caught, self.target_tx() as db:
            records.read_handoff_record(db, "handoff-a")
        self.assertEqual(caught.exception.reason, "invalid_handoff_record")

    def test_invalid_receipt_file_values_do_not_pass_format_validation(self):
        self.prepare(include_backup=True)
        received = self.receive()
        original = json.loads(received.receipt_json)
        mutations = [lambda x: x["files"].pop(), lambda x: x["files"].append(x["files"][0]),
                     lambda x: x["files"][0].update(path="../other"),
                     lambda x: x["files"][0].update(file=None),
                     lambda x: x["files"][0]["file"].update(identity=""),
                     lambda x: x["files"][0]["file"].update(size=True),
                     lambda x: x["files"][0]["file"].update(sha256="0" * 64),
                     lambda x: x["files"][1]["file"].update(identity=x["files"][0]["file"]["identity"])]
        for index, mutate in enumerate(mutations):
            value = json.loads(json.dumps(original))
            mutate(value)
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            with self.subTest(index=index), self.assertRaises(ValueError):
                validate_receipt(json.loads(received.payload_json)["files"], text)

    def test_receipt_write_is_rolled_back_with_interrupted_transaction(self):
        self.prepare()
        with self.assertRaises(KeyboardInterrupt), self.record_tx(target=True) as db:
            records.receive_handoff(db, self.prepared, location=self.target, files=self.copied, receipt_id="receipt-a")
            raise KeyboardInterrupt
        with self.target_tx() as db:
            record = records.read_handoff_record(db, "handoff-a")
            self.assertEqual(record.phase, records.HandoffPhase.PREPARED)
            self.assertIsNone(record.receipt_json)
        self.receive()

    def test_invalid_file_observation_is_a_problem_without_receipt(self):
        self.prepare()
        first, = self.copied
        with self.assertRaises(Problem) as caught:
            self.receive(copied=(replace(first, file=None),))
        self.assertEqual(caught.exception.reason, "invalid_handoff_inventory")
        with self.target_tx() as db:
            self.assertEqual(records.read_handoff_record(db, "handoff-a"), self.prepared)

    def test_activation_rejects_inconsistent_external_receipt(self):
        self.prepare()
        released = self.release(self.receive())
        with self.assertRaises(Problem) as caught:
            self.activate(replace(released, receipt_json="{}"))
        self.assertEqual(caught.exception.reason, "handoff_not_released")

    def test_operating_gate_rejects_corrupted_receipt_after_activation(self):
        self.prepare()
        self.activate(self.release(self.receive()))
        with closing(sqlite3.connect(self.target_path, autocommit=True)) as db:
            # 제품 경로에서 허용되지 않는 외부 훼손을 주입한다.
            db.execute("DROP TRIGGER handoffs_update")
            db.execute("UPDATE handoffs SET receipt_json='{}'")
        with self.assertRaises(Problem) as caught, self.target_tx(write=True):
            self.fail("corrupt receipt must not permit ordinary writes")
        self.assertEqual(caught.exception.reason, "invalid_handoff_record")

    def test_committed_receipt_survives_process_exit_and_repeats_without_changes(self):
        self.prepare()
        script = """
import os, sys
from pathlib import Path
from oneploom.state import handoff, handoff_records as r
path = Path(sys.argv[1])
with r.handoff_transaction(path, db_id='db-a', handoff_id='handoff-a') as db:
    expected = r.read_handoff_record(db, 'handoff-a')
files = (handoff.observe_handoff_file(path.parent, 'active.md'),)
with r.handoff_transaction(path, db_id='db-a', handoff_id='handoff-a') as db:
    r.receive_handoff(db, expected, location=expected.target, files=files, receipt_id='receipt-a')
os._exit(73)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.target_path)], capture_output=True)
        self.assertEqual(result.returncode, 73, result.stderr)
        before = self.target_path.read_bytes()
        received = self.receive()
        self.assertEqual(self.target_path.read_bytes(), before)
        self.activate(self.release(received))

    def test_active_retry_does_not_roll_back_later_file_edits(self):
        self.prepare()
        released = self.release(self.receive())
        active = self.activate(released)
        (self.target_root / "active.md").write_text("활성화 뒤 정상 작업", encoding="utf8")
        self.assertEqual(self.activate(released), active)
        self.assertEqual((self.target_root / "active.md").read_text(encoding="utf8"), "활성화 뒤 정상 작업")


if __name__ == "__main__":
    unittest.main()
