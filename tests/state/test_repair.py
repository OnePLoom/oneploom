"""유실된 사본의 동일 내용 출처만 제안하고 원본/정리 기록을 변경하지 않는다."""

from dataclasses import replace
import os
from types import MappingProxyType
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows import files
from oneploom.state import handoff, inventory, repair
from oneploom.state.repair import RecoveryBlock
from tests.state import test_handoff_backups as fixture
from tests.state.test_manifest import file_content


@unittest.skipUnless(os.name == 'nt', '실제 Windows 백업 유실 진단')
class BackupRecoveryTests(unittest.TestCase):
    # 같은 실제 등록 fixture를 사용하되 이전 테스트를 상속해 중복 실행하지 않는다.
    setUp = fixture.BackupHandoffTests.setUp
    tx = fixture.BackupHandoffTests.tx
    references = fixture.BackupHandoffTests.references
    make_backup = fixture.BackupHandoffTests.make_backup

    def assess(self, references=None):
        return repair.assess_backup_recovery(self.state, references or self.references())

    def snapshot(self):
        return {p.relative_to(self.state).as_posix(): p.read_bytes()
                for p in self.state.rglob('*') if p.is_file()}

    def missing_with_source(self, *, source_change=None):
        target, _ = self.make_backup('backup-a')
        source, _ = self.make_backup('backup-b', change=source_change)
        (target / 'files/log').unlink()
        return target, source

    def claimed(self, *, backup_id=None, artifact_id=None, path='unrelated', root='state', claimed=True):
        references = self.references()
        records = dict(references.records)
        records['cleanup_items'] = ({'plan_id': 'cleanup', 'item_id': 'item', 'root': root,
                                    'path': path, 'backup_id': backup_id, 'artifact_id': artifact_id,
                                    'sha256': file_content('log')['sha256']},)
        records['cleanup_claims'] = ({'plan_id': 'cleanup', 'item_id': 'item'},) if claimed else ()
        return replace(references, records=MappingProxyType(records))

    def test_intact_backups_need_no_replacement_and_read_only(self):
        self.make_backup()
        before = self.snapshot()
        result = self.assess()
        self.assertFalse(result.replacements)
        self.assertFalse(result.blocked)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(result.references, self.references())

    def test_missing_file_selects_registered_identical_copy_without_writing(self):
        target, source = self.missing_with_source()
        before = self.snapshot()
        result = self.assess()
        self.assertFalse(result.blocked)
        self.assertEqual(len(result.replacements), 1)
        candidate = result.replacements[0]
        self.assertEqual((candidate.backup_id, candidate.source_backup_id), ('backup-a', 'backup-b'))
        self.assertEqual(candidate.missing.path, 'backups/backup-a/files/log')
        self.assertEqual(candidate.source.path, 'backups/backup-b/files/log')
        self.assertEqual(candidate.source.file, files.observe_file(source / 'files/log'))
        self.assertFalse((target / 'files/log').exists())
        self.assertEqual(before, self.snapshot())

    def test_default_handoff_still_fails_on_missing_copy(self):
        self.missing_with_source()
        with self.assertRaises(Problem) as caught:
            handoff.observe_handoff_backups(self.state, self.references())
        self.assertEqual(caught.exception.reason, 'file_not_found')

    def test_diagnostic_missing_result_cannot_pass_inventory(self):
        self.missing_with_source()
        refs = self.references()
        registered = handoff.observe_registered_handoff_files(self.state, refs)
        assessed = self.assess(refs)
        with self.assertRaises(Problem) as caught:
            inventory.observe_handoff_inventory(self.state, registered, assessed.backups)
        self.assertEqual(caught.exception.reason, 'incomplete_backup')

    def test_all_copies_missing_does_not_adopt_original_or_unregistered_file(self):
        target, source = self.missing_with_source()
        (source / 'files/log').unlink()
        (self.state / 'runs').mkdir()
        (self.state / 'runs/한글.log').write_bytes(b'copy')
        (self.state / 'found-copy').write_bytes(b'copy')
        before = self.snapshot()
        result = self.assess()
        self.assertFalse(result.replacements)
        self.assertEqual(len(result.blocked), 2)
        self.assertTrue(all(item.reason is RecoveryBlock.NO_VERIFIED_COPY for item in result.blocked))
        self.assertEqual(before, self.snapshot())

    def test_same_bytes_with_different_source_meaning_are_not_adopted(self):
        target, _ = self.make_backup('backup-a')
        (target / 'files/log').unlink()
        for index, changes in enumerate(({'role': 'report'}, {'root': 'wiki'},
                                        {'original_path': 'runs/other.log'}, {'artifact_id': 'another'})):
            with self.subTest(changes=changes):
                self.make_backup('source-' + str(index), change=lambda value, folder: value['files'][0].update(changes))
                result = self.assess()
                self.assertFalse(result.replacements)
                self.assertEqual(result.blocked[0].reason, RecoveryBlock.NO_VERIFIED_COPY)

    def test_other_registered_content_is_not_selected(self):
        def change(value, folder):
            (folder / 'files/log').write_bytes(b'newer')
            value['files'][0].update(file_content('files/log', b'newer'))
        self.missing_with_source(source_change=change)
        result = self.assess()
        self.assertFalse(result.replacements)
        self.assertEqual(result.blocked[0].reason, RecoveryBlock.NO_VERIFIED_COPY)

    def test_existing_wrong_content_is_conflict_and_not_overwritten(self):
        target, source = self.missing_with_source()
        (target / 'files/log').write_bytes(b'user change')
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.assess()
        self.assertEqual(caught.exception.reason, 'handoff_content_mismatch')
        self.assertEqual(before, self.snapshot())

    def test_source_changed_from_manifest_is_not_used(self):
        target, source = self.missing_with_source()
        (source / 'files/log').write_bytes(b'changed')
        before = self.snapshot()
        with self.assertRaises(Problem) as caught:
            self.assess()
        self.assertEqual(caught.exception.reason, 'handoff_content_mismatch')
        self.assertEqual(before, self.snapshot())

    def test_missing_or_changed_manifest_is_not_guessed(self):
        target, _ = self.make_backup()
        path = target / 'manifest.json'
        body = path.read_bytes()
        path.unlink()
        with self.assertRaises(Problem) as caught:
            self.assess()
        self.assertEqual(caught.exception.reason, 'file_not_found')
        path.write_bytes(body + b'\n')
        with self.assertRaises(Problem) as caught:
            self.assess()
        self.assertEqual(caught.exception.reason, 'handoff_content_mismatch')

    def test_access_error_or_interrupt_is_not_absence(self):
        self.make_backup()
        for error in (Problem('file_access_denied', 'fixture'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__), patch.object(handoff, 'observe_handoff_file', side_effect=error):
                with self.assertRaises(type(error)):
                    self.assess()

    def test_source_and_target_cleanup_claims_are_respected(self):
        self.missing_with_source()
        result = self.assess(self.claimed(backup_id='backup-a'))
        self.assertEqual(result.blocked[0].reason, RecoveryBlock.CLEANUP_CLAIMED)
        result = self.assess(self.claimed(backup_id='backup-b'))
        self.assertEqual(result.blocked[0].reason, RecoveryBlock.NO_VERIFIED_COPY)
        result = self.assess(self.claimed(artifact_id='log-a'))
        self.assertEqual(result.blocked[0].reason, RecoveryBlock.CLEANUP_CLAIMED)

    def test_cleanup_path_ancestor_blocks_alias_without_inventing_physical_identity(self):
        self.missing_with_source()
        for path in ('BACKUPS/backup-a', 'backups\\backup-a\\files\\log'):
            with self.subTest(path=path):
                result = self.assess(self.claimed(path=path))
                self.assertEqual(result.blocked[0].reason, RecoveryBlock.CLEANUP_CLAIMED)
        result = self.assess(self.claimed(path='backups/backup-a-extra'))
        self.assertEqual(len(result.replacements), 1)

    def test_unclaimed_plan_does_not_retire_a_copy(self):
        self.missing_with_source()
        self.assertEqual(len(self.assess(self.claimed(backup_id='backup-b', claimed=False)).replacements), 1)

    def test_cleanup_of_same_original_content_under_another_id_is_respected(self):
        self.missing_with_source()
        result = self.assess(self.claimed(artifact_id='different-id', path='runs/한글.log'))
        self.assertEqual(result.blocked[0].reason, RecoveryBlock.CLEANUP_CLAIMED)

    def test_missing_file_appearing_during_scan_requires_fresh_assessment(self):
        def duplicate(value, folder):
            value['files'].append(dict(value['files'][0]))
        target, _ = self.make_backup(change=duplicate)
        path = target / 'files/log'
        path.unlink()
        observe = handoff.observe_handoff_file

        def appeared(root, relative):
            try:
                return observe(root, relative)
            except Problem as error:
                if error.reason == 'file_not_found':
                    path.write_bytes(b'copy')
                raise

        with patch.object(handoff, 'observe_handoff_file', side_effect=appeared), self.assertRaises(Problem) as caught:
            self.assess()
        self.assertEqual(caught.exception.reason, 'backup_changed')
        self.assertEqual(path.read_bytes(), b'copy')

    def test_empty_registration_does_not_search_disk_for_backups(self):
        (self.state / 'unknown').write_bytes(b'copy')
        with patch.object(handoff, 'read_observed_file', side_effect=AssertionError('must not read')):
            result = self.assess()
        self.assertFalse(result.backups or result.replacements or result.blocked)

    def test_claim_without_item_and_unsafe_cleanup_path_are_rejected(self):
        self.missing_with_source()
        refs = self.claimed()
        records = dict(refs.records)
        records['cleanup_items'] = ()
        for references in (replace(refs, records=MappingProxyType(records)), self.claimed(path='../escape')):
            with self.subTest(references=references), self.assertRaises(Problem) as caught:
                self.assess(references)
            self.assertEqual(caught.exception.reason, 'invalid_recovery_reference')

    def test_multiple_valid_sources_use_stable_order(self):
        self.missing_with_source()
        self.make_backup('backup-c')
        refs = self.references()
        records = dict(refs.records)
        records['backups'] = tuple(reversed(records['backups']))
        result = self.assess(replace(refs, records=MappingProxyType(records)))
        self.assertEqual(result.replacements[0].source_backup_id, 'backup-b')

    def test_declared_absence_is_not_created_or_repaired(self):
        def change(value, folder):
            value['files'].append({'role': 'active', 'root': 'state', 'original_path': 'active.md',
                                   'presence': 'absent', 'reason': 'not created'})
        self.make_backup(change=change)
        result = self.assess()
        self.assertFalse(result.replacements or result.blocked)
        self.assertFalse((self.state / 'active.md').exists())

    def test_exact_repeated_missing_reference_does_not_duplicate_replacement(self):
        def duplicate(value, folder):
            value['files'].append(dict(value['files'][0]))
        target, _ = self.make_backup('backup-a', change=duplicate)
        self.make_backup('backup-b')
        (target / 'files/log').unlink()
        self.assertEqual(len(self.assess().replacements), 1)

    def test_existing_multiple_references_are_preserved(self):
        def duplicate(value, folder):
            value['files'].append(value['files'][0] | {'artifact_id': 'other', 'path': 'FILES/LOG'})
        self.make_backup(change=duplicate)
        result = self.assess()
        self.assertFalse(result.replacements or result.blocked)
        self.assertEqual(len(result.backups[0].files), 3)

    def test_missing_case_aliases_are_not_silently_merged(self):
        def duplicate(value, folder):
            value['files'].append(value['files'][0] | {'path': 'FILES/LOG'})
        target, _ = self.make_backup(change=duplicate)
        (target / 'files/log').unlink()
        with self.assertRaises(Problem) as caught:
            self.assess()
        self.assertEqual(caught.exception.reason, 'backup_path_conflict')

    def test_missing_database_copy_is_not_current_database(self):
        target, _ = self.make_backup()
        (target / 'snapshot.db').unlink()
        result = self.assess()
        self.assertFalse(result.replacements)
        self.assertEqual(result.blocked[0].missing.member.role, 'database')
        self.assertEqual(result.blocked[0].reason, RecoveryBlock.NO_VERIFIED_COPY)
        self.assertTrue(self.db_path.exists())

    def test_invalid_reference_or_report_option_is_rejected(self):
        with self.assertRaises(Problem):
            repair.assess_backup_recovery(self.state, None)
        with self.assertRaises(Problem):
            handoff.observe_handoff_backups(self.state, self.references(), report_missing='yes')


if __name__ == '__main__':
    unittest.main()
