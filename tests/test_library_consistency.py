"""Independent writers retain data and dependency changes reach every reader."""
import multiprocessing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.builder import Builder
from core.kitstore import KitStore
from core.library import KnowledgeLibrary


def document(identity, **changes):
    return {'id': identity, 'url': 'https://example.test/' + identity,
            'title': 'Synthetic ' + identity, 'text': 'The source requires recorded approval.',
            'role': 'technical', 'authority': 'Synthetic specification',
            'retrieved_at': '2026-11-11T00:00:00Z', 'retrieval_tool': 'synthetic-reader', **changes}


def write_from_process(root, kit_id, identity, ready, read, release, results):
    class PausedReadLibrary(KnowledgeLibrary):
        paused = False

        def state(self, selected):
            state = super().state(selected)
            if not self.paused:
                self.paused = True
                read.set()
                if not release.wait(15):
                    raise RuntimeError('The test did not release the paused writer.')
            return state

    try:
        library = PausedReadLibrary(Path(root) / 'library')
        Builder(KitStore(Path(root) / 'data'), library)
        ready.set()
        library.document(kit_id, document(identity))
        results.put(None)
    except BaseException as error:
        ready.set()
        results.put(repr(error))


class LibraryConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.library = KnowledgeLibrary(self.root / 'library')
        self.store = KitStore(self.root / 'data')
        self.builder = Builder(self.store, self.library)
        self.kit = self.builder.start('Review synthetic applications', 'Synthetic organization')

    def test_independent_process_writers_serialize_read_modify_index_and_version_binding(self):
        context = multiprocessing.get_context('spawn')
        first_ready, second_ready = context.Event(), context.Event()
        first_read, second_read = context.Event(), context.Event()
        first_release, second_release = context.Event(), context.Event()
        results = context.Queue()
        first = context.Process(target=write_from_process, args=(str(self.root), self.kit.id,
            'alpha', first_ready, first_read, first_release, results))
        second = context.Process(target=write_from_process, args=(str(self.root), self.kit.id,
            'beta', second_ready, second_read, second_release, results))
        first.start()
        second_started = False
        try:
            self.assertTrue(first_ready.wait(15))
            self.assertTrue(first_read.wait(15))
            second.start()
            second_started = True
            self.assertTrue(second_ready.wait(15))
            second_read_while_first_held = second_read.wait(0.5)
            first_release.set()
            first.join(15)
            self.assertFalse(first.is_alive())
            second_release.set()
            second.join(15)
            self.assertFalse(second.is_alive())
            self.assertEqual([results.get(timeout=2), results.get(timeout=2)], [None, None])
            state = self.library.state(self.kit.id)
            self.assertEqual(set(state['documents']), {'alpha', 'beta'})
            found = self.library.search(self.kit.id, 'Synthetic', limit=10)['matches']
            self.assertEqual({item['id'] for item in found}, {'alpha', 'beta'})
            kit = self.store.load(self.kit.id)
            self.assertEqual(kit.version, self.kit.version + 2)
            self.assertEqual(kit.scope['library_fingerprint'], self.library.fingerprint(kit.id))
            self.assertFalse(second_read_while_first_held)
        finally:
            first_release.set()
            second_release.set()
            for process in (first, second) if second_started else (first,):
                process.join(2)
                if process.is_alive():
                    process.terminate()
                    process.join(5)
            results.close()
            results.join_thread()

    def dependency_chain(self, **source_fields):
        source = document('rule', **source_fields)
        self.library.document(self.kit.id, source)
        self.library.entry(self.kit.id, {'id': 'leaf', 'title': 'Leaf procedure', 'kind': 'procedure',
            'content': 'Inspect the recorded approval.', 'applicability': 'Synthetic applications.',
            'sources': [{'document_id': 'rule', 'locator': 'Complete synthetic rule', 'passage': source['text']}]})
        for identity, dependency in [('middle', 'leaf'), ('top', 'middle')]:
            self.library.entry(self.kit.id, {'id': identity, 'title': identity + ' launchgate',
                'kind': 'procedure', 'content': 'Follow the prerequisite procedure before continuing.',
                'applicability': 'Synthetic applications.', 'inference': True,
                'dependencies': [dependency], 'sources': []})
        return source

    def test_independent_instances_allow_nested_writes_and_release_after_failure(self):
        other = KnowledgeLibrary(self.library.root)
        with self.assertRaisesRegex(RuntimeError, 'Synthetic interruption'):
            with self.library.lock:
                other.document(self.kit.id, document('alpha'))
                raise RuntimeError('Synthetic interruption')
        other.document(self.kit.id, document('beta'))
        self.assertEqual(set(self.library.state(self.kit.id)['documents']), {'alpha', 'beta'})

    def test_changed_source_flags_reach_transitive_reads_search_and_readable_files(self):
        source = self.dependency_chain()
        self.assertFalse(self.library.read(self.kit.id, 'top')['review_required'])
        self.library.document(self.kit.id, {**source, 'text': 'The source now requires two approvals.'})
        top = self.library.read(self.kit.id, 'top')
        self.assertTrue(top['review_required'])
        middle = top['dependencies_context'][0]
        self.assertTrue(middle['review_required'])
        self.assertTrue(middle['dependencies_context'][0]['review_required'])
        matches = self.library.search(self.kit.id, 'launchgate')['matches']
        self.assertTrue(all(item['review_required'] for item in matches))
        rendered = self.library.directory(self.kit.id) / 'procedures/top.md'
        self.assertIn('## Review required\n\ntrue', rendered.read_text(encoding='utf8'))

    def test_review_due_source_flags_reach_transitive_dependencies(self):
        self.dependency_chain(review_after='2000-01-01T00:00:00Z')
        top = self.library.read(self.kit.id, 'top')
        self.assertTrue(top['review_required'])
        self.assertTrue(top['dependencies_context'][0]['review_required'])
        self.assertEqual(top['dependencies_context'][0]['dependencies_context'][0]
                         ['source_states'][0]['freshness'], 'review-due')

    def test_manifest_verification_requires_the_current_kit_fingerprint(self):
        kit_id = self.kit.id
        self.assertTrue(self.library.matches_fingerprint(kit_id, None))
        self.library.document(kit_id, document('rule'))
        self.assertFalse(self.library.matches_fingerprint(kit_id, None))
        expected = self.store.load(kit_id).scope['library_fingerprint']
        self.assertTrue(self.library.matches_fingerprint(kit_id, expected))
        self.assertFalse(self.library.matches_fingerprint(kit_id, 'wrong-fingerprint'))
        self.assertFalse(self.library.matches_fingerprint(kit_id, None))
        self.library.document(kit_id, document('rule', retrieved_at='2026-12-01'))
        self.assertTrue(self.library.matches_fingerprint(kit_id, expected))

    def test_concurrent_fingerprint_checks_remain_thread_safe(self):
        kit_id = self.kit.id
        self.library.document(kit_id, document('rule'))
        expected = self.store.load(kit_id).scope['library_fingerprint']
        errors = []
        barrier = threading.Barrier(8)

        def worker(index):
            try:
                barrier.wait(timeout=5)
                for _ in range(20):
                    if index % 2 == 0:
                        if not self.library.matches_fingerprint(kit_id, expected):
                            raise AssertionError('expected fingerprint to match')
                    else:
                        if self.library.matches_fingerprint(kit_id, 'wrong-fingerprint'):
                            raise AssertionError('expected mismatched fingerprint to fail')
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])

    def test_search_reads_one_manifest_for_matches_and_coverage(self):
        self.dependency_chain(review_after='2000-01-01T00:00:00Z')
        kit_id = self.kit.id
        manifest = self.library.directory(kit_id) / 'manifest.json'
        open_file = Path.open
        with patch.object(Path, 'open', autospec=True, side_effect=open_file) as reads:
            result = self.library.search(kit_id, 'procedure', limit=3)

        self.assertEqual({item['id'] for item in result['matches']}, {'leaf', 'middle', 'top'})
        for item in result['matches']:
            identity = item['id']
            self.assertEqual(item, {**self.library.read(kit_id, identity), 'result_kind': 'entry',
                                    'read_parameters': {'operation': 'read', 'entry_id': identity}})
            self.assertTrue(item['review_required'])
        self.assertEqual(result['coverage'], self.library.status(kit_id))
        self.assertEqual(result['coverage']['review_due'], ['rule'])
        self.assertEqual(sum(call.args[0] == manifest for call in reads.call_args_list), 1)

    def test_alternating_independent_library_writers_keep_root_index_in_sync(self):
        import os

        lib1 = KnowledgeLibrary(self.library.root)
        lib2 = KnowledgeLibrary(self.library.root)
        index_path = self.library.root / '_index.md'

        # Alternating First -> Second -> First across two independent instances
        lib1.initialize(self.kit.id, 'First', 'Synthetic organization')
        self.assertIn('[First](', index_path.read_text(encoding='utf8'))
        lib2.initialize(self.kit.id, 'Second', 'Synthetic organization')
        self.assertIn('[Second](', index_path.read_text(encoding='utf8'))
        lib1.initialize(self.kit.id, 'First', 'Synthetic organization')
        self.assertEqual(lib1.state(self.kit.id)['goal'], 'First')
        root_text = index_path.read_text(encoding='utf8')
        self.assertIn('[First](', root_text)
        self.assertNotIn('[Second](', root_text)

        # Sibling manifest changed by independent writer with identical size and mtime
        sibling = self.builder.start('Alpha', 'Sibling subject')
        lib1.document(self.kit.id, document('warm-sibling'))
        self.assertIn('[Alpha](', index_path.read_text(encoding='utf8'))
        sib_manifest = lib2.directory(sibling.id) / 'manifest.json'
        before_stat = sib_manifest.stat()
        lib2.initialize(sibling.id, 'Bravo', 'Sibling subject')
        os.utime(sib_manifest, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
        self.assertEqual(sib_manifest.stat().st_size, before_stat.st_size)

        lib1.document(self.kit.id, document('after-sibling', text='Trigger root index refresh'))
        refreshed = index_path.read_text(encoding='utf8')
        self.assertIn('[Bravo](', refreshed)
        self.assertNotIn('[Alpha](', refreshed)


if __name__ == '__main__':
    unittest.main()
