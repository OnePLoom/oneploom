"""실제 Windows 제품 DB에서 확인 범위 보존과 대기 뒤 재대조를 검사한다."""

from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from oneploom.errors import Problem
from oneploom.plans.models import DecisionRequest, PlanReference
from oneploom.plans.review import read_review, save_review
from oneploom.plans.store import prepare_plan
from oneploom.state.database import SCHEMA_VERSION, transaction
from oneploom.state.initialization import initialize_database
from tests.plans.test_preparation import plan_units, verification_plan
from tests.state.test_initialization import task_plan


@unittest.skipUnless(os.name == 'nt', '실제 Windows 제품 DB의 확인 범위')
class PlanReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='oneploom-review-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / 'state.db'
        self.task = task_plan(details={'wiki_path': 'D:\\wiki', 'permissions': {'read': True, 'write': True}})
        self.build(self.path)
        self.evidence = {'channel': 'terminal', 'response': 'y'}

    def tx(self, *, write=False):
        return transaction(self.path, db_id='review-db', schema_version=SCHEMA_VERSION, write=write)

    def build(self, path, *, task=None, verification=None, units=None, db_id='review-db'):
        task = task or self.task
        initialize_database(path, db_id=db_id, task=task)
        with transaction(path, db_id=db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            prepare_plan(db, task, revision=0, verification=verification or verification_plan(),
                         units=units or plan_units())

    def review(self, tasks=None, operation='wiki.connect'):
        with self.tx() as db:
            return read_review(db, tasks if tasks is not None else ['task-a'], operation=operation)

    def save(self, review, requests=None, decision='approved', evidence=None):
        if requests is None:
            requests = [DecisionRequest('answer-' + p.task_id, p.task_id, p.plan_id, p.decision_id)
                        for p in review.plans]
        with self.tx(write=True) as db:
            return save_review(db, review, requests, decision=decision,
                               evidence=evidence if evidence is not None else self.evidence)

    def add_second_task(self):
        task = task_plan(task_id='task-b', plan_id='plan-b')
        with self.tx(write=True) as db:
            prepare_plan(db, task, revision=0, verification=verification_plan(id='verify-b'), units=plan_units())

    def test_review_contains_saved_target_changes_checks_and_restore_obligations(self):
        before = self.path.read_bytes()
        review = self.review()
        scope = json.loads(review.scope_json)
        plan = scope['plans'][0]
        self.assertEqual(review.db_id, 'review-db')
        self.assertEqual(review.plans, (PlanReference('task-a', 'plan-a', None),))
        self.assertEqual(review.sha256, sha256(review.scope_json.encode('utf8')).hexdigest())
        self.assertEqual(plan['target'], self.task.target)
        self.assertEqual(plan['request'], self.task.request)
        self.assertEqual(plan['change']['context'], self.task.context)
        self.assertEqual(plan['change']['details'], self.task.details)
        self.assertEqual(plan['verification']['id'], 'verify-a')
        self.assertEqual(plan['units'][0]['restore_checks'], ['restore'])
        self.assertEqual(plan['units'][1]['dependencies'], ['connection'])
        self.assertEqual(plan['changes'][0]['details']['after'], 'D:\\wiki')
        self.assertEqual(len(plan['checks']), 2)
        self.assertEqual(self.path.read_bytes(), before)
        with self.tx() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM plan_decisions').fetchone(), (0,))

    def test_hash_does_not_depend_on_creation_time_or_object_and_relation_order(self):
        other = self.root / 'other.db'
        self.build(other, task=replace(self.task, details=dict(reversed(list(self.task.details.items())))),
                   units=tuple(reversed(plan_units())),
                   verification=replace(verification_plan(), checks=tuple(reversed(verification_plan().checks))))
        with transaction(other, db_id='review-db', schema_version=SCHEMA_VERSION) as db:
            second = read_review(db, ['task-a'], operation='wiki.connect')
        self.assertEqual(second.scope_json, self.review().scope_json)

    def test_changed_meaning_changes_hash(self):
        unit, notice = plan_units()
        verification = verification_plan()
        variants = [
            {'task': replace(self.task, target={'project_id': 'another'})},
            {'task': replace(self.task, request={'operation': 'wiki.connect', 'permission': 'changed'})},
            {'task': replace(self.task, reason='새 이유')},
            {'task': replace(self.task, context={'revision': 2})},
            {'task': replace(self.task, details={'wiki_path': 'D:\\different'})},
            {'verification': replace(verification, reason='검사 이유 변경')},
            {'verification': replace(verification, context={'runtime': 'changed'})},
            {'verification': replace(verification, details={'restore': 'changed'})},
            {'verification': replace(verification, checks=(replace(verification.checks[0], stage='completion'),
                                                          verification.checks[1]))},
            {'verification': replace(verification, checks=(replace(verification.checks[0], execution_policy='tool_reuse'),
                                                          verification.checks[1]))},
            {'verification': replace(verification, checks=(replace(verification.checks[0], details={'scope': ['other']}),
                                                          verification.checks[1]))},
            {'units': (replace(unit, completion={'required': 'new condition'}), notice)},
            {'units': (replace(unit, requirement='not_required'), notice)},
            {'units': (replace(unit, apply_checks=('restore',), restore_checks=('apply',)), notice)},
            {'units': (unit, replace(notice, dependencies=()))},
            {'units': (replace(unit, changes=(replace(unit.changes[0], position=1),)), notice)},
            {'units': (replace(unit, changes=(replace(unit.changes[0], action='create'),)), notice)},
            {'units': (replace(unit, changes=(replace(unit.changes[0], details={'after': 'D:\\new'}),)), notice)},
        ]
        original = self.review().sha256
        for i, options in enumerate(variants):
            with self.subTest(input=i):
                path = self.root / f'changed-{i}.db'
                self.build(path, **options)
                with transaction(path, db_id='review-db', schema_version=SCHEMA_VERSION) as db:
                    self.assertNotEqual(read_review(db, ['task-a'], operation='wiki.connect').sha256, original)

    def test_database_identity_and_operation_are_bound(self):
        original = self.review()
        self.assertNotEqual(self.review(operation='other').sha256, original.sha256)
        other = self.root / 'other-db.db'
        self.build(other, db_id='another-db')
        with transaction(other, db_id='another-db', schema_version=SCHEMA_VERSION) as db:
            self.assertNotEqual(read_review(db, ['task-a'], operation='wiki.connect').sha256, original.sha256)
        with transaction(other, db_id='another-db', schema_version=SCHEMA_VERSION, write=True) as db:
            with self.assertRaises(Problem) as caught:
                save_review(db, original, [DecisionRequest('answer', 'task-a', 'plan-a')],
                            decision='approved', evidence=self.evidence)
            self.assertEqual(caught.exception.reason, 'plan_changed')
            self.assertEqual(db.execute('SELECT count(*) FROM plan_decisions').fetchone(), (0,))

    def test_progress_and_decision_change_reference_but_not_scope_hash(self):
        before = self.review()
        self.save(before)
        with self.tx(write=True) as db:
            db.execute('UPDATE tasks SET revision=revision+1')
            db.execute("INSERT INTO attempts(id,task_id,plan_id,kind,unit_id,sequence,input_json,state,reason,created_at) "
                       "VALUES('run','task-a','plan-a','apply','connection',1,'{}','prepared','prepared','observed')")
        after = self.review()
        self.assertEqual(before.scope_json, after.scope_json)
        self.assertEqual(after.plans[0].decision_id, 'answer-task-a')

    def test_task_group_order_is_stable_and_missing_task_is_not_omitted(self):
        self.add_second_task()
        first = self.review(['task-a', 'task-b'])
        self.assertEqual(first, self.review(['task-b', 'task-a']))
        self.assertNotEqual(first.sha256, self.review().sha256)
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.review(['task-a', 'missing'])
        self.assertEqual(caught.exception.reason, 'plan_not_ready')
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_task_list_and_operation_never_write(self):
        before = self.path.read_bytes()
        for tasks in ([], 'task-a', ['task-a', 'task-a'], [None], [''], [{}]):
            with self.subTest(tasks=tasks), self.assertRaises(Problem):
                self.review(tasks)
        for operation in ('', '\n', None, 1):
            with self.subTest(operation=operation), self.assertRaises(Problem):
                self.review(operation=operation)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unpublished_or_missing_verification_is_not_a_review(self):
        with self.tx(write=True) as db:
            db.execute('UPDATE tasks SET current_verification_plan_id=NULL,revision=revision+1')
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.review()
        self.assertEqual(caught.exception.reason, 'plan_not_ready')
        self.assertEqual(self.path.read_bytes(), before)

    def test_no_transaction_is_rejected(self):
        with self.tx() as db:
            db.execute('ROLLBACK')
            with self.assertRaises(Problem) as caught:
                read_review(db, ['task-a'], operation='wiki.connect')
            self.assertEqual(caught.exception.reason, 'state_transaction_required')
            # transaction의 자체 종료 검사를 함께 통과시키기 위한 새 조회 트랜잭션이다.
            db.execute('BEGIN')

    def test_invalid_saved_json_is_not_silently_repaired(self):
        for i, invalid in enumerate(('[]', '{"a":1,"a":2}', '{"a":NaN}', '{"a":"\\ud800"}', '{', 'null')):
            with self.subTest(json=invalid):
                path = self.root / f'corrupt-{i}.db'
                self.build(path)
                # 손상 주입: 정상 제품 경로는 고정된 계획 본문을 변경할 수 없다.
                with transaction(path, db_id='review-db', schema_version=SCHEMA_VERSION, write=True) as db:
                    db.execute('DROP TRIGGER plans_immutable')
                    db.execute('UPDATE plans SET details_json=? WHERE id=?', (invalid, 'plan-a'))
                before = path.read_bytes()
                with transaction(path, db_id='review-db', schema_version=SCHEMA_VERSION) as db:
                    with self.assertRaises(Problem) as caught:
                        read_review(db, ['task-a'], operation='wiki.connect')
                    self.assertEqual(caught.exception.reason, 'invalid_plan_state')
                self.assertEqual(path.read_bytes(), before)

    def test_candidate_location_and_digest_are_part_of_scope(self):
        hashes = []
        for i, (location, digest) in enumerate((('first.txt', 'a'*64), ('second.txt', 'a'*64), ('first.txt', 'b'*64))):
            path = self.root / f'candidate-{i}.db'
            initialize_database(path, db_id='review-db', task=self.task)
            with transaction(path, db_id='review-db', schema_version=SCHEMA_VERSION, write=True) as db:
                db.execute("INSERT INTO artifacts(id,plan_id,role,root,path,sha256) VALUES(?,?,'candidate','state',?,?)",
                           ('candidate', 'plan-a', location, digest))
                unit, notice = plan_units()
                unit = replace(unit, changes=(replace(unit.changes[0], candidate_id='candidate'),))
                prepare_plan(db, self.task, revision=0, verification=verification_plan(), units=(unit, notice))
            with transaction(path, db_id='review-db', schema_version=SCHEMA_VERSION) as db:
                review = read_review(db, ['task-a'], operation='wiki.connect')
            self.assertEqual(json.loads(review.scope_json)['plans'][0]['candidates'],
                             [{'id':'candidate','root':'state','path':location,'sha256':digest}])
            hashes.append(review.sha256)
        self.assertEqual(len(set(hashes)), 3)

    def test_save_binds_entire_group_to_computed_hash(self):
        self.add_second_task()
        review = self.review(['task-a', 'task-b'])
        result = self.save(review)
        self.assertEqual(result, {'plan-a': 'answer-task-a', 'plan-b': 'answer-task-b'})
        with self.tx() as db:
            rows = db.execute('SELECT scope_hash,evidence_json FROM plan_decisions').fetchall()
            self.assertEqual(len(rows), 2)
            for scope_hash, evidence in rows:
                self.assertEqual(scope_hash, review.sha256)
                self.assertEqual(json.loads(evidence)['plans'],
                                 [{'task_id': 'task-a', 'plan_id': 'plan-a'}, {'task_id': 'task-b', 'plan_id': 'plan-b'}])
            self.assertEqual(db.execute('SELECT count(*) FROM current_connection').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone(), (0,))

    def test_exact_replay_uses_existing_decision_without_write(self):
        review = self.review()
        expected = self.save(review)
        before = self.path.read_bytes()
        self.assertEqual(self.save(review), expected)
        self.assertEqual(self.path.read_bytes(), before)

    def test_changed_evidence_or_decision_does_not_reuse_existing_id(self):
        review = self.review()
        self.save(review)
        before = self.path.read_bytes()
        for options in ({'evidence': {'channel': 'terminal', 'response': 'different'}}, {'decision':'cancelled'}):
            with self.subTest(options=options), self.assertRaises(Problem) as caught:
                self.save(review, **options)
            self.assertEqual(caught.exception.reason, 'decision_conflict')
            self.assertEqual(self.path.read_bytes(), before)

    def test_forged_scope_or_reference_does_not_save(self):
        review = self.review()
        before = self.path.read_bytes()
        for forged in (replace(review, operation='other'), replace(review, db_id='other'),
                       replace(review, scope_json='{}'), replace(review, plans=(PlanReference('task-a','other',None),)),
                       replace(review, plans=(PlanReference('task-a','plan-a','wrong'),)), None):
            with self.subTest(forged=forged), self.assertRaises(Problem):
                self.save(forged, [DecisionRequest('id','task-a','plan-a')])
            self.assertEqual(self.path.read_bytes(), before)

    def test_partial_extra_or_changed_group_is_rejected(self):
        self.add_second_task()
        review = self.review(['task-a','task-b'])
        before = self.path.read_bytes()
        for requests in ([DecisionRequest('a','task-a','plan-a')],
                         [DecisionRequest('a','task-a','plan-a'),DecisionRequest('b','task-b','plan-b','old')],
                         [DecisionRequest('a','task-a','plan-a'),DecisionRequest('a','task-b','plan-b')]):
            with self.subTest(requests=requests), self.assertRaises(Problem):
                self.save(review, requests)
            self.assertEqual(self.path.read_bytes(), before)

    def test_old_review_never_revives_cancelled_approval(self):
        review = self.review()
        self.save(review)
        current = self.review()
        self.save(current, [DecisionRequest('cancel','task-a','plan-a','answer-task-a')], decision='cancelled',
                  evidence={'channel':'terminal','response':'n'})
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.save(review)
        self.assertEqual(caught.exception.reason, 'decision_changed')
        self.assertEqual(self.path.read_bytes(), before)
        self.save(self.review(), [DecisionRequest('new-answer','task-a','plan-a','cancel')])
        self.assertEqual(self.review().plans[0].decision_id, 'new-answer')

    def test_plan_change_while_waiting_is_rejected(self):
        review = self.review()
        with self.tx(write=True) as db:
            db.execute('UPDATE tasks SET current_change_plan_id=NULL,revision=revision+1')
        before = self.path.read_bytes()
        with self.assertRaises(Problem):
            self.save(review)
        self.assertEqual(self.path.read_bytes(), before)

    def test_changed_stored_body_with_same_ids_is_not_confirmed(self):
        review = self.review()
        with self.tx(write=True) as db:
            # 손상 주입: 같은 ID만 대조하면 발견하지 못하는 본문 변경이다.
            db.execute('DROP TRIGGER plans_immutable')
            db.execute("UPDATE plans SET details_json='{}' WHERE id='plan-a'")
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.save(review)
        self.assertEqual(caught.exception.reason, 'plan_changed')
        self.assertEqual(self.path.read_bytes(), before)

    def test_rolled_back_preparation_cannot_be_confirmed_from_memory(self):
        with self.tx(write=True) as db:
            task = task_plan(task_id='task-b', plan_id='plan-b')
            prepare_plan(db, task, revision=0, verification=verification_plan(id='verify-b'), units=plan_units())
            review = read_review(db, ['task-b'], operation='wiki.connect')
            db.execute('ROLLBACK')
            db.execute('BEGIN IMMEDIATE')
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.save(review)
        self.assertEqual(caught.exception.reason, 'plan_not_ready')
        self.assertEqual(self.path.read_bytes(), before)

    def test_second_decision_failure_rolls_back_entire_group(self):
        self.add_second_task()
        review = self.review(['task-a','task-b'])
        with self.tx(write=True) as db:
            db.execute("CREATE TRIGGER injected_failure BEFORE INSERT ON plan_decisions "
                       "WHEN NEW.plan_id='plan-b' BEGIN SELECT RAISE(ABORT,'injected failure'); END")
        before = self.path.read_bytes()
        with self.assertRaises(Problem):
            self.save(review)
        self.assertEqual(self.path.read_bytes(), before)
        with self.tx() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM plan_decisions').fetchone(), (0,))

    def test_other_process_can_decide_after_read_transaction_is_closed(self):
        old = self.review()
        script = '''
from pathlib import Path
import sys
from oneploom.plans.models import DecisionRequest
from oneploom.plans.review import read_review, save_review
from oneploom.state.database import transaction, SCHEMA_VERSION
with transaction(Path(sys.argv[1]), db_id='review-db', schema_version=SCHEMA_VERSION, write=True) as db:
    review = read_review(db, ['task-a'], operation='wiki.connect')
    save_review(db, review, [DecisionRequest('cancel','task-a','plan-a')],
                decision='cancelled', evidence={'channel':'terminal','response':'n'})
'''
        result = subprocess.run([sys.executable,'-B','-X','utf8','-c',script,str(self.path)],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.path.read_bytes()
        with self.assertRaises(Problem) as caught:
            self.save(old)
        self.assertEqual(caught.exception.reason, 'decision_changed')
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
