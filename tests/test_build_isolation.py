"""A second specialist in a chat has its own questions, delivery and evidence."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from adapter_hermes.runtime import Runtime
from core.model import KitError
from tests import test_construction_controller as fixtures


class BuildIsolationTests(unittest.TestCase):
    def setUp(self):
        self.chat = fixtures.ConstructionControllerTests()
        self.chat.setUp()
        self.addCleanup(self.chat.doCleanups)
        self.session = self.chat.session

    def restart(self):
        self.chat.runtime = Runtime(self.chat.root, context=self.chat.context)
        return self.chat.runtime.construction

    def test_new_build_resets_progress_and_delivery_and_keeps_current_authorization(self):
        first, args, result = self.chat.prepare_question()
        runtime = self.chat.runtime
        state = runtime._session(self.session)
        state.update(profile_name='toy', profile_bundle={'kit_id': first}, bundle_version=1,
                     host_refusal={'count': 1}, build_pause_reason='old refusal', finish_requested=True)
        runtime.command('Build another specialist', session_id=self.session,
                        source=SimpleNamespace(user_id='new-requester', is_bot=False))
        second = self.chat.start(authorize=False)
        self.assertEqual(runtime.construction.progress(self.session, second)['observed_tools'], [])
        control = self.restart()
        saved = control.read(self.session)
        self.assertEqual(saved['build_authorization']['actor'], 'new-requester')
        self.assertFalse(saved['finish_requested'])
        for field in ('profile_name', 'profile_bundle', 'bundle_version', 'host_refusal',
                      'build_pause_reason', 'native_task_signature', 'pending_build_question'):
            self.assertNotIn(field, saved)
        self.assertIsNone(control.tool_request('clarify', {}, session_id=self.session))
        self.chat.complete(second)
        plan = control.builder.plans.read(first)
        control.builder.plans.update(second, {'questions': plan['questions'], 'tasks': [
            task for task in plan['tasks'] if task['id'] == 'acquire']})
        for status in ('cancelled', 'success'):
            control.post_tool('clarify', args, result, self.session, 'old-answer', status)
            self.assertTrue(control.read(self.session)['build_active'])
            self.assertFalse(control.builder.plans.read(second)['questions'][0].get('resolution'))

    def test_foreign_question_cannot_be_prepared_displayed_or_answered(self):
        first, args, result = self.chat.prepare_question()
        control = self.chat.runtime.construction
        old = control.read(self.session)['pending_build_question']
        second, _, _ = self.chat.prepare_question()
        with self.assertRaises(KitError):
            control.question(self.session, first, old['question_id'], old['choices'])
        # Older sessions could persist a question from the previous kit.
        self.chat.runtime._session(self.session)['pending_build_question'] = old
        control.save(self.session)
        control = self.restart()
        self.assertIsNone(control.tool_request('clarify', {}, session_id=self.session))
        self.assertEqual(control.pre_tool('clarify', args, self.session)['action'], 'block')
        control.post_tool('clarify', args, result, self.session, 'foreign-answer', 'success')
        self.assertFalse(control.builder.plans.read(second)['questions'][0].get('resolution'))

    def test_identical_questions_accept_only_the_current_call_across_reload(self):
        _, args, result = self.chat.prepare_question()
        control = self.chat.runtime.construction
        self.assertIsNone(control.pre_tool('clarify', args, self.session, 'first'))
        second, current_args, _ = self.chat.prepare_question()
        self.assertEqual(current_args, args)
        self.assertIsNone(control.pre_tool('clarify', args, self.session, 'second'))
        control = self.restart()
        control.post_tool('clarify', args, result, self.session, 'first', 'success')
        control.post_tool('clarify', args, {}, self.session, 'unknown', 'cancelled')
        self.assertTrue(control.read(self.session)['build_active'])
        self.assertFalse(control.builder.plans.read(second)['questions'][0].get('resolution'))
        control.post_tool('clarify', args, result, self.session, 'second', 'success')
        resolution = control.builder.plans.read(second)['questions'][0]['resolution']
        self.assertEqual(resolution['tool_call_id'], 'second')

    def test_replayed_answer_before_new_pre_hook_cannot_resolve_an_identical_question(self):
        _, args, result = self.chat.prepare_question()
        # Simulate a session written before question ownership was tracked.
        self.chat.runtime._session(self.session).pop('question_owners', None)
        self.chat.runtime.construction.save(self.session)
        self.restart()
        second, _, _ = self.chat.prepare_question()
        control = self.restart()
        control.post_tool('clarify', args, result, self.session, 'legacy', 'success')
        self.assertFalse(control.builder.plans.read(second)['questions'][0].get('resolution'))
        self.assertEqual(control.pre_tool('clarify', args, self.session)['action'], 'block')
        self.assertIsNone(control.pre_tool('clarify', args, self.session, 'current'))
        control.post_tool('clarify', args, result, self.session, 'current', 'success')
        self.assertTrue(control.builder.plans.read(second)['questions'][0]['resolution'])

        third, _, _ = self.chat.prepare_question()
        control.post_tool('clarify', args, result, self.session, 'current', 'success')
        self.assertFalse(control.builder.plans.read(third)['questions'][0].get('resolution'))

    def test_legacy_session_switched_before_upgrade_keeps_the_previous_question_owner(self):
        _, args, result = self.chat.prepare_question()
        old = self.chat.runtime.construction.read(self.session)['pending_build_question']
        second, _, _ = self.chat.prepare_question()
        # Older releases saved the previous kit's question alongside the new kit ID.
        state = self.chat.runtime._session(self.session)
        state.pop('question_owners')
        state['pending_build_question'] = old
        self.chat.runtime.construction.save(self.session)
        control = self.restart()
        self.assertIsNone(control.tool_request('clarify', {}, session_id=self.session))
        control.question(self.session, second, old['question_id'], old['choices'])
        control.post_tool('clarify', args, result, self.session, 'late', 'success')
        self.assertFalse(control.builder.plans.read(second)['questions'][0].get('resolution'))
        self.assertIsNone(control.pre_tool('clarify', args, self.session, 'current'))
        control.post_tool('clarify', args, result, self.session, 'current', 'success')
        resolution = control.builder.plans.read(second)['questions'][0]['resolution']
        self.assertEqual(resolution['tool_call_id'], 'current')

    def test_distinct_choices_still_accept_a_legacy_callback(self):
        _, old_args, result = self.chat.prepare_question()
        kit, _, _ = self.chat.prepare_question()
        control = self.chat.runtime.construction
        choices = ['Toy A', 'Toy C']
        call = control.question(self.session, kit, 'toy-file', choices)
        control.post_tool('clarify', old_args, {}, self.session, status='cancelled')
        self.assertTrue(control.read(self.session)['build_active'])
        result['responses'][0]['choices_offered'] = choices
        control.post_tool('clarify', call['arguments'], result, self.session, status='success')
        self.assertEqual(control.builder.plans.read(kit)['questions'][0]['resolution']['answer'], 'Toy A')

    def test_same_kit_resume_preserves_question_and_receipts(self):
        kit, args, result = self.chat.prepare_question()
        control = self.chat.runtime.construction
        before = control.progress(self.session, kit)['observed_tools']
        self.chat.runtime._session(self.session)['profile_bundle'] = {'kit_id': kit}
        control.end_turn(session_id=self.session, interrupted=True)
        control = self.restart()
        control.start(self.session, kit)
        progress = control.progress(self.session, kit)
        self.assertEqual(progress['observed_tools'], before)
        self.assertEqual(progress['profile_bundle'], {'kit_id': kit})
        self.assertEqual(control.tool_request('clarify', {}, session_id=self.session)['args'], args)
        control.post_tool('clarify', args, result, self.session, 'resumed', 'success')
        self.assertEqual(control.builder.plans.read(kit)['questions'][0]['resolution']['answer'], 'Toy A')

    def start_read(self, call=None):
        kit = self.chat.start()
        self.chat.sync_tasks(kit)
        self.assertIsNone(self.chat.runtime.construction.pre_tool(
            'read_file', {'path': 'same-file'}, self.session, call))
        return kit

    def test_blocked_before_task_sync_cannot_release_another_kits_read(self):
        args = {'path': 'same-file'}
        self.start_read()
        second = self.chat.start()
        control = self.chat.runtime.construction
        pending = control.read(self.session)['pending_observations']
        for call in (None, 'blocked-id'):
            with self.subTest(call=call):
                block = control.pre_tool('read_file', args, self.session, call)
                self.assertIn('todo_list', block['message'])
                control.post_tool('read_file', args, block, self.session, call, 'blocked')
                self.assertEqual(control.read(self.session)['pending_observations'], pending)
        self.chat.sync_tasks(second)
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        for result in ('stale', 'new'):
            control.post_tool('read_file', args, result, self.session, status='success')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'fresh', self.session, status='success')
        path, = (self.chat.root / 'build-observations').glob('*.json')
        record = json.loads(path.read_text())
        self.assertEqual((record['kit_id'], record['result']), (second, 'fresh'))
        self.assertEqual(record['package_state']['version'], control.builder.store.load(second).version)

    def test_blocked_call_with_unmatched_id_preserves_ambiguous_result(self):
        args = {'path': 'same-file'}
        self.start_read()
        second = self.start_read()
        control = self.chat.runtime.construction
        control.post_tool('read_file', args, 'first result', self.session, status='success')
        control.start(self.session, second)
        block = control.pre_tool('read_file', args, self.session, 'blocked-retry')
        self.assertIn('todo_list', block['message'])
        control.post_tool('read_file', args, block, self.session, 'blocked-retry', 'blocked')
        control = self.restart()
        self.chat.sync_tasks(second)
        retry = control.pre_tool('read_file', args, self.session)
        self.assertIsNotNone(retry)
        self.assertIn('distinct arguments', retry['message'])
        control.post_tool('read_file', args, 'remaining result', self.session, status='success')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        self.assertIsNone(control.pre_tool('read_file', args, self.session))

    def test_only_a_matching_blocked_call_can_retire_an_identified_read(self):
        args = {'path': 'same-file'}
        kit = self.start_read('original')
        control = self.chat.runtime.construction
        control.post_tool('read_file', args, 'refused', self.session, status='blocked')
        pending = control.read(self.session)['pending_observations']
        self.assertEqual([item['tool_call_id'] for item in pending], ['original'])
        control.post_tool('read_file', args, 'refused', self.session, 'original', 'blocked')
        self.assertEqual(control.read(self.session)['pending_observations'], [])
        item, = control.progress(self.session, kit)['observed_tools']
        with self.assertRaisesRegex(KitError, 'failed tool'):
            control.validate_evidence(self.session, {'tasks': [{'evidence': [
                {'kind': 'host-receipt', 'receipt_id': item['receipt_id']}]}]})

    def test_native_block_preserves_the_revision_of_the_original_call(self):
        kit = self.chat.start()
        self.chat.sync_tasks(kit)
        control = self.chat.runtime.construction
        args = {'command': 'hermes -p toy chat -q "Check the toy CSV."'}
        self.assertIsNone(control.pre_tool('terminal', args, self.session))
        original = control.builder.store.load(kit)
        version = original.version
        original.goal += ' Check another field.'
        self.assertGreater(control.builder.store.save(original).version, version)
        self.chat.runtime._session(self.session)['profile_name'] = 'toy'
        with patch('adapter_hermes.construction.installed', side_effect=KitError('old profile')):
            block = control.pre_tool('terminal', args, self.session)
        self.assertIn('Refresh', block['message'])
        control.post_tool('terminal', args, block, self.session, status='blocked')
        control.post_tool('terminal', args, 'old', self.session, status='success')
        path, = (self.chat.root / 'build-observations').glob('*.json')
        self.assertEqual(json.loads(path.read_text())['package_state']['version'], version)

    def test_refused_clarify_still_pauses_its_own_build(self):
        _, args, _ = self.chat.prepare_question()
        control = self.chat.runtime.construction
        self.assertIsNone(control.pre_tool('clarify', args, self.session, 'question'))
        control.post_tool('clarify', args, {}, self.session, 'question', 'blocked')
        self.assertTrue(control.read(self.session)['build_paused'])

    def test_paused_turn_identified_call_stays_outside_the_resumed_build(self):
        args = {'path': 'same-file'}
        self.start_read()
        control = self.chat.runtime.construction
        control.end_turn(self.session, interrupted=True)
        self.assertIsNone(control.pre_tool('read_file', args, self.session, 'unrelated'))
        control.post_tool('read_file', args, 'late', self.session, status='success')
        control = self.restart()
        second = self.start_read('current')
        control.post_tool('read_file', args, 'unrelated', self.session, 'unrelated', 'success')
        control.post_tool('read_file', args, 'fresh', self.session, 'current', 'success')
        item, = control.progress(self.session, second)['observed_tools']
        path = self.chat.root / 'build-observations' / (item['receipt_id'] + '.json')
        self.assertEqual(json.loads(path.read_text())['result'], 'fresh')
        self.assertIsNone(control.pre_tool('read_file', args, self.session))

    def test_same_kit_retry_with_unresolved_revision_gives_guidance(self):
        args = {'path': 'same-file'}
        kit = self.start_read()
        control = self.restart()
        control.start(self.session, kit)
        self.chat.sync_tasks(kit)
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'ambiguous', self.session, status='success')
        retry = control.pre_tool('read_file', args, self.session)
        self.assertIsNotNone(retry)
        self.assertIn('distinct arguments', retry['message'])
        control.post_tool('read_file', args, 'late', self.session, status='success')
        self.assertIsNone(control.pre_tool('read_file', args, self.session))

    def test_paused_turn_read_cannot_release_an_interrupted_read(self):
        args = {'path': 'same-file'}
        self.start_read()
        control = self.chat.runtime.construction
        control.end_turn(self.session, interrupted=True)
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'unrelated', self.session, status='success')
        control = self.restart()
        second = self.chat.start()
        self.chat.sync_tasks(second)
        retry = control.pre_tool('read_file', args, self.session)
        self.assertIsNotNone(retry)
        self.assertIn('distinct arguments', retry['message'])
        control.post_tool('read_file', args, 'late', self.session, status='success')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'fresh', self.session, status='success')
        path, = (self.chat.root / 'build-observations').glob('*.json')
        self.assertEqual(json.loads(path.read_text())['result'], 'fresh')

    def test_ambiguous_reads_drain_across_restart_and_the_next_read_has_evidence(self):
        args = {'path': 'same-file'}
        self.start_read()
        second = self.start_read()
        control = self.chat.runtime.construction
        for remaining in (1, 0):
            control.post_tool('read_file', args, 'ambiguous', self.session, status='success')
            self.assertEqual(len(control.read(self.session)['pending_observations']), remaining)
            self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
            control = self.restart()
        self.assertFalse(list((self.chat.root / 'build-observations').glob('*.json')))
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'fresh', self.session, status='success')
        observed, = control.progress(self.session, second)['observed_tools']
        receipt = self.chat.root / 'build-observations' / (observed['receipt_id'] + '.json')
        record = json.loads(receipt.read_text())
        self.assertEqual(record['kit_id'], second)
        self.assertEqual(record['result'], 'fresh')
        self.assertEqual(record['package_state']['version'], control.builder.store.load(second).version)
        self.assertEqual(record['package_state']['library_fingerprint'], control.builder.library.fingerprint(second))
        self.assertEqual(control.read(self.session)['pending_observations'], [])

    def test_lost_callback_without_turn_end_gives_retry_guidance_after_restart(self):
        args = {'path': 'same-file'}
        self.start_read()
        second = self.start_read()
        self.chat.runtime.construction.post_tool('read_file', args, 'ambiguous', self.session)
        control = self.restart()
        retry = control.pre_tool('read_file', args, self.session)
        self.assertIsNotNone(retry)
        self.assertEqual(retry['action'], 'block')
        self.assertIn('distinct arguments', retry['message'])
        control.post_tool('read_file', args, 'blocked', self.session, status='blocked')
        self.assertEqual(len(control.read(self.session)['pending_observations']), 1)
        self.assertIsNone(control.pre_tool('read_file', args, self.session, 'retry'))
        control.post_tool('read_file', args, 'fresh', self.session, 'retry', 'success')
        control.post_tool('read_file', args, 'late', self.session, status='success')
        self.assertEqual(control.read(self.session)['pending_observations'], [])
        observed, = control.progress(self.session, second)['observed_tools']
        path = self.chat.root / 'build-observations' / (observed['receipt_id'] + '.json')
        self.assertEqual(json.loads(path.read_text())['result'], 'fresh')

    def test_an_unpaired_result_cannot_claim_a_prior_kits_unfinished_read(self):
        args = {'path': 'same-file'}
        self.start_read()
        second = self.chat.start()
        control = self.restart()
        control.post_tool('read_file', args, 'unpaired', self.session, status='success')
        self.assertEqual(control.read(self.session)['pending_observations'], [])
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        self.assertFalse(list((self.chat.root / 'build-observations').glob('*.json')))

    def test_interrupted_calls_allow_paired_reads_and_release_the_key_after_drain(self):
        args = {'path': 'same-file'}
        first = self.start_read()
        control = self.chat.runtime.construction
        self.assertIsNone(control.pre_tool('read_file', args, self.session, 'known'))
        control.end_turn(self.session, interrupted=True)
        control = self.restart()
        second = self.chat.start()
        self.chat.sync_tasks(second)
        # A post without a new pre-hook cannot supply evidence to the new kit.
        control.post_tool('read_file', args, 'stray', self.session, status='success')
        self.assertFalse(list((self.chat.root / 'build-observations').glob('*.json')))
        # The remaining old call might also return without an ID.
        self.assertEqual(control.pre_tool('read_file', args, self.session)['action'], 'block')
        self.assertIsNone(control.pre_tool('read_file', args, self.session, 'current'))
        control.post_tool('read_file', args, 'new', self.session, 'current', 'success')
        control.post_tool('read_file', args, 'late', self.session, 'known', 'success')
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'again', self.session, status='success')
        records = [json.loads(p.read_text()) for p in (self.chat.root / 'build-observations').glob('*.json')]
        self.assertEqual({r['result']: r['kit_id'] for r in records},
                         {'new': second, 'again': second, 'late': first})
        self.assertEqual(control.read(self.session)['pending_observations'], [])

    def test_interrupted_anonymous_read_requires_distinct_arguments_until_it_returns(self):
        args = {'path': 'same-file'}
        self.start_read()
        self.chat.runtime.construction.end_turn(self.session, interrupted=True)
        control = self.restart()
        second = self.chat.start()
        self.chat.sync_tasks(second)
        blocked = control.pre_tool('read_file', args, self.session)
        self.assertEqual(blocked['action'], 'block')
        self.assertIn('call ID', blocked['message'])
        control.post_tool('read_file', args, 'blocked', self.session, status='blocked')
        control.end_turn(self.session, interrupted=True)
        control = self.restart()
        control.start(self.session, second)
        self.chat.sync_tasks(second)
        different = dict(args, offset=1)
        self.assertIsNone(control.pre_tool('read_file', different, self.session))
        control.post_tool('read_file', different, 'alternate', self.session, status='success')
        self.assertEqual(control.pre_tool('read_file', args, self.session)['action'], 'block')
        control.post_tool('read_file', args, 'stale', self.session, status='success')
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.post_tool('read_file', args, 'fresh', self.session, status='success')
        records = [json.loads(p.read_text()) for p in (self.chat.root / 'build-observations').glob('*.json')]
        self.assertCountEqual([(r['kit_id'], r['result']) for r in records],
                              [(second, 'alternate'), (second, 'fresh')])
        self.assertEqual(control.read(self.session)['pending_observations'], [])

    def test_old_ended_key_snapshot_requires_one_late_result_or_a_paired_retry(self):
        args = {'path': 'same-file'}
        self.start_read()
        control = self.chat.runtime.construction
        control.end_turn(self.session, interrupted=True)
        state = self.chat.runtime._session(self.session)
        state['ended_invocations'] = list(state['ended_invocations'])
        control.save(self.session)
        control = self.restart()
        second = self.start_read('new')
        control.post_tool('read_file', args, 'late', self.session, status='success')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        control.post_tool('read_file', args, 'fresh', self.session, 'new', 'success')
        self.assertEqual(len(control.progress(self.session, second)['observed_tools']), 1)

    def test_late_anonymous_results_cannot_claim_a_new_call_in_either_order(self):
        args = {'path': 'same-file'}
        self.start_read()
        control = self.chat.runtime.construction
        self.assertIsNone(control.pre_tool('read_file', args, self.session))
        control.end_turn(self.session, interrupted=True)
        control = self.restart()
        second = self.start_read('fresh')
        control.post_tool('read_file', args, 'stale-before', self.session, status='success')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        control.post_tool('read_file', args, 'fresh', self.session, 'fresh', 'success')
        self.assertEqual(control.pre_tool('read_file', args, self.session)['action'], 'block')
        control.post_tool('read_file', args, 'stale-after', self.session, status='success')
        path, = (self.chat.root / 'build-observations').glob('*.json')
        record = json.loads(path.read_text())
        self.assertEqual((record['kit_id'], record['result']), (second, 'fresh'))
        self.assertEqual(record['package_state']['version'], control.builder.store.load(second).version)
        self.assertEqual(control.read(self.session)['pending_observations'], [])

    def test_missing_post_id_cannot_make_the_next_late_result_look_identified(self):
        args = {'path': 'same-file'}
        self.start_read()
        control = self.chat.runtime.construction
        control.end_turn(self.session, interrupted=True)
        second = self.start_read('current')
        for result in ('current without ID', 'stale'):
            control.post_tool('read_file', args, result, self.session, status='success')
            self.assertEqual(control.pre_tool('read_file', args, self.session)['action'], 'block')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        self.assertFalse(list((self.chat.root / 'build-observations').glob('*.json')))
        control.post_tool('read_file', args, 'paired', self.session, 'current', 'success')
        self.assertEqual(len(control.progress(self.session, second)['observed_tools']), 1)

    def test_mixed_calls_keep_identified_pending_until_the_matching_callback(self):
        args = {'path': 'same-file'}
        first = self.start_read('known')
        second = self.start_read()
        control = self.restart()
        control.post_tool('read_file', args, 'anonymous', self.session, status='success')
        pending, = control.read(self.session)['pending_observations']
        self.assertEqual(pending['tool_call_id'], 'known')
        control.post_tool('read_file', args, 'unpaired', self.session, status='success')
        self.assertEqual(control.read(self.session)['pending_observations'], [pending])
        control.post_tool('read_file', args, 'late', self.session, 'known', 'success')
        self.assertEqual(control.read(self.session)['pending_observations'], [])
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        path, = (self.chat.root / 'build-observations').glob('*.json')
        record = json.loads(path.read_text())
        self.assertEqual((record['kit_id'], record['result']), (first, 'late'))

    def test_late_observation_stays_with_its_kit_and_current_receipt_retains_revision(self):
        args = {'path': 'same-file'}
        control = self.chat.runtime.construction

        first = self.start_read('first')
        second = self.start_read('second')
        control = self.restart()
        control.post_tool('read_file', args, 'ambiguous', self.session)
        control.post_tool('read_file', args, 'old', self.session, 'first', 'success')
        self.assertEqual(control.progress(self.session, second)['observed_tools'], [])
        self.assertFalse(control.read(self.session).get('observed_tools'))
        control.post_tool('read_file', args, 'current', self.session, 'second', 'success')
        records = {}
        for path in (self.chat.root / 'build-observations').glob('*.json'):
            receipt = json.loads(path.read_text(encoding='utf8'))
            records[receipt['result']] = receipt
        self.assertEqual(set(records), {'old', 'current'})
        self.assertEqual(records['old']['kit_id'], first)
        self.assertEqual(records['current']['kit_id'], second)
        self.assertTrue(records['current']['package_state'])
        control = self.restart()
        observed, = control.progress(self.session, second)['observed_tools']
        self.assertEqual(observed['receipt_id'], records['current']['id'])
        self.assertEqual(control.progress(self.session, first)['observed_tools'], [])
        evidence = {'kind': 'host-receipt', 'receipt_id': observed['receipt_id']}
        control.validate_evidence(self.session, {'tasks': [{'evidence': [evidence]}]})
        evidence['receipt_id'] = records['old']['id']
        with self.assertRaisesRegex(KitError, 'another build'):
            control.validate_evidence(self.session, {'tasks': [{'evidence': [evidence]}]})
