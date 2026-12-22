"""Exercise portable CLI exports against real, isolated stores."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from core.builder import Builder
from core.cli import main
from core.kitstore import KitStore
from core.library import KnowledgeLibrary
from core.model import Kit


class CliExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root / 'profile'
        self.data = self.profile / 'plugin-data' / 'adeptory'
        self.output = self.root / 'out'

    def export(self, store, kit_id, destination=None, *, success=True):
        destination = destination or self.output
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = main(['export', '--data', str(store.root), '--kit', kit_id,
                         '--destination', str(destination)])
        if success:
            self.assertEqual(code, 0, stderr.getvalue())
            self.assertEqual(json.loads(stdout.getvalue()), {'export': str(destination.resolve())})
            self.assertTrue((destination / 'kit.yaml').is_file())
        else:
            self.assertEqual(code, 2, stdout.getvalue())
            self.assertTrue(json.loads(stderr.getvalue())['error'])
            self.assertFalse(destination.exists())

    def build(self, profile=False):
        builder = (Builder(KitStore(self.data), KnowledgeLibrary(self.profile / 'library'))
                   if profile else Builder(KitStore(self.root / 'data')))
        kit = builder.start('Review grant applications', 'Example charity')
        builder.library.document(kit.id, {
            'id': 'rules', 'title': 'Grant eligibility', 'role': 'technical',
            'url': 'https://example.test/rules', 'text': 'Keep proof of eligibility.',
            'authority': 'Synthetic manual', 'retrieved_at': '2026-01-01', 'retrieval_tool': 'fixture'})
        return builder, kit.id

    def test_standalone_retains_searchable_guidance_and_originals(self):
        builder, kit_id = self.build()
        builder.library.entry(kit_id, {
            'id': 'review', 'kind': 'procedure', 'title': 'Review eligibility',
            'content': 'File the eligibility record.', 'applicability': 'Grant applications',
            'sources': [{'document_id': 'rules', 'locator': 'Rule 1', 'passage': 'Keep proof'}]})
        self.export(builder.store, kit_id)
        copied = KnowledgeLibrary(self.output / 'library')
        self.assertEqual(copied.document_read(kit_id, 'rules')['text'], 'Keep proof of eligibility.')
        self.assertEqual(copied.search(kit_id, 'eligibility')['matches'][0]['id'], 'review')
        procedure = copied.directory(kit_id) / 'procedures/review.md'
        self.assertIn('File the eligibility record.', procedure.read_text(encoding='utf8'))

    def test_profile_matches_direct_export_and_excludes_other_specialists(self):
        builder, kit_id = self.build(profile=True)
        builder.start('Unrelated mission', 'Another charity')
        KnowledgeLibrary(self.data / 'library').initialize(kit_id, 'Unrelated mission', 'Other')
        direct = builder.store.export(kit_id, self.root / 'direct')
        self.export(builder.store, kit_id)

        def files(root):
            return {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}

        actual = files(self.output / 'library')
        self.assertIn(Path(kit_id, 'manifest.json'), actual)
        self.assertIn(Path(kit_id, 'capability-roadmap.md'), actual)
        self.assertEqual(actual, files(direct / 'library'))

    def test_initialized_library_without_documents_keeps_its_plan(self):
        builder = Builder(KitStore(self.root / 'data'))
        kit = builder.start('Review grants', 'Charity')
        self.export(builder.store, kit.id)
        self.assertTrue((self.output / 'library' / kit.id / 'build-plan.json').is_file())

    def test_kit_only_ignores_nearby_libraries_and_creates_none(self):
        store = KitStore(self.profile / 'plugin-data' / 'other')
        kit = store.save(Kit('example', 'Review grants', 'Charity'))
        KnowledgeLibrary(self.profile / 'library').initialize(kit.id, kit.goal, kit.subject)
        self.export(store, kit.id)
        self.assertFalse((self.output / 'library').exists())
        self.assertFalse((store.root / 'library').exists())

    def test_lookup_roadmap_alone_keeps_a_kit_only_export_portable(self):
        from adapter_hermes.runtime import Runtime

        store = KitStore(self.data)
        kit = store.save(Kit('example', 'Review grants', 'Charity'))
        self.export(store, kit.id, self.root / 'before')
        result = json.loads(Runtime(self.data).tool(
            'adeptory_lookup', {'kit_id': kit.id}, session_id='example'))
        self.assertNotIn('error', result)
        directory = self.profile / 'library' / kit.id
        self.assertEqual({p.name for p in directory.iterdir()},
                         {'capability-roadmap.json', 'capability-roadmap.md'})
        self.export(store, kit.id)
        self.assertFalse((self.output / 'library').exists())
        self.assertFalse((directory / 'manifest.json').exists())
        (directory / 'sources').mkdir()
        self.export(store, kit.id, self.root / 'partial', success=False)

    def test_roadmap_alone_cannot_replace_a_bound_library(self):
        builder, kit_id = self.build()
        directory = builder.library.directory(kit_id)
        saved = directory.rename(self.root / 'saved')
        directory.mkdir()
        for name in ('capability-roadmap.json', 'capability-roadmap.md'):
            (saved / name).rename(directory / name)
        self.export(builder.store, kit_id, success=False)

    def test_profile_rejects_destinations_in_library_before_copy(self):
        builder, kit_id = self.build(profile=True)
        root = builder.library.root
        for destination in (root / 'out', root / kit_id / 'nested' / 'out'):
            with self.subTest(destination=destination):
                self.export(builder.store, kit_id, destination, success=False)

    def test_missing_bound_library_cannot_fall_back_to_plugin_data(self):
        builder, kit_id = self.build(profile=True)
        builder.library.root.rename(self.data / 'library')
        self.export(builder.store, kit_id, success=False)
        self.assertFalse(builder.library.root.exists())

    def test_rejects_missing_procedure(self):
        builder, kit_id = self.build()
        builder.library.entry(kit_id, {
            'id': 'review', 'kind': 'procedure', 'title': 'Review eligibility',
            'content': 'File the eligibility record.', 'applicability': 'Grant applications',
            'inference': True})
        (builder.library.directory(kit_id) / 'procedures/review.md').unlink()
        self.export(builder.store, kit_id, success=False)

    def test_rejects_missing_invalid_or_unrelated_manifest(self):
        builder, kit_id = self.build()
        manifest = builder.library.directory(kit_id) / 'manifest.json'
        state = builder.library.state(kit_id)
        manifest.unlink()
        self.export(builder.store, kit_id, success=False)
        for change in ({'kit_id': 'another'}, {'documents': {}}, {'entries': []}):
            with self.subTest(change=change):
                manifest.write_text(json.dumps({**state, **change}), encoding='utf8')
                self.export(builder.store, kit_id, success=False)

    def test_rejects_changed_or_missing_original(self):
        builder, kit_id = self.build()
        blob = next(builder.library.directory(kit_id).glob('sources/blobs/*.txt'))
        blob.write_text('Changed text', encoding='utf8')
        self.export(builder.store, kit_id, success=False)
        blob.unlink()
        self.export(builder.store, kit_id, success=False)

    def test_rejects_redirected_library_before_updating_roadmap(self):
        builder, kit_id = self.build(profile=True)
        original = builder.library.root.rename(self.root / 'other')
        try:
            builder.library.root.symlink_to(original, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        roadmap = original / kit_id / 'capability-roadmap.md'
        roadmap.write_text('Keep unchanged', encoding='utf8')
        self.export(builder.store, kit_id, success=False)
        self.assertEqual(roadmap.read_text(encoding='utf8'), 'Keep unchanged')

    def test_rejects_redirected_roadmap_before_writing_through_it(self):
        builder, kit_id = self.build()
        roadmap = builder.library.directory(kit_id) / 'capability-roadmap.md'
        other = roadmap.rename(self.root / 'other.md')
        other.write_text('Keep unchanged', encoding='utf8')
        try:
            roadmap.symlink_to(other)
        except OSError as error:
            self.skipTest(str(error))
        self.export(builder.store, kit_id, success=False)
        self.assertEqual(other.read_text(encoding='utf8'), 'Keep unchanged')
