"""Run with python -m tests.benchmark_runtime from the repository root."""
from hashlib import sha256
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from adapter_hermes.runtime import Runtime
from tests.test_library_consistency import document
from tests.unit.test_provenance import researched_kit


def mounted_runtime(root, count):
    runtime = Runtime(root, fixture_harness=True)
    kit = researched_kit()
    for i in range(24):
        sample = researched_kit()
        source, claim, step = sample.sources[0], sample.claims[0], sample.workflow[0]
        source.id, claim.id, step.id = f'source-{i}', f'claim-{i}', f'step-{i}'
        claim.source_ids = [source.id]
        claim.review['passage_checks'][0]['source_id'] = source.id
        step.claim_ids = [claim.id]
        kit.sources.append(source)
        kit.claims.append(claim)
        kit.workflow.append(step)
    runtime.store.save(kit)

    # Build the synthetic library in one pass outside the timed section.
    library = runtime.library
    state = library.state(kit.id)
    state.update(goal=kit.goal, subject=kit.subject)
    base = library.directory(kit.id)
    (base / 'sources/blobs').mkdir(parents=True)
    for i in range(count):
        passage = f'Section {i}. Keep a record of the decision for an appeal. Include the award amount and review date.'
        source = document(f'rule-{i}', text=passage + '\n' +
                          'The applicant must submit a grant application before the stated deadline. ' * 200)
        raw = source.pop('text').encode()
        digest = sha256(raw).hexdigest()
        source.update(sha256=digest, text_path=f'sources/blobs/{digest}.txt', capture_status='host-reported',
                      captured_at=source['retrieved_at'], revision=1)
        (base / source['text_path']).write_bytes(raw)
        state['documents'][source['id']] = source
        for j in range(4):
            identity = f'step-{i}-{j}'
            state['entries'][identity] = {
                'id': identity, 'title': f'Application step {i} part {j}', 'kind': 'procedure',
                'applicability': 'Synthetic application reports', 'aliases': ['audit', 'filing'],
                'content': 'Inspect the review before filing the form. ' + passage,
                'sources': [{'document_id': source['id'], 'locator': f'Section {i}',
                             'passage': passage, 'source_sha256': digest}],
                'support_status': 'authored-passages-linked', 'updated_at': source['retrieved_at']}
    with library.lock:
        library._save(kit.id, state)
        runtime.builder.bind_library(kit.id)
    runtime.store.adopt(kit.id, origin='fixture-harness', actor='benchmark', fixture_harness=True)
    runtime.mount_fixture(kit.id, kit.subject, 'session')
    return runtime


def measure(operation):
    samples = []
    for _ in range(26):
        start = perf_counter()
        operation()
        samples.append((perf_counter() - start) * 1000)
    return f'first {samples[0]:.2f} ms, median of 25 repeats {median(samples[1:]):.2f} ms'


def benchmark(runtime):
    def hooks():
        args = {'path': 'form.txt'}
        control = runtime.pre_tool_call('read_file', args, 'session')
        runtime.post_tool_call('read_file', args, {'content': 'text'}, 'session')
        if control or 'observation_gap' in runtime.sessions['session']:
            raise RuntimeError('Mounted read failed')

    def context():
        result = runtime.pre_llm_call('session', 'Review this application before filing it.')
        if 'Relevant profile-library knowledge' not in result['context']:
            raise RuntimeError('Expected library context')

    print('  pre + post tool hooks', measure(hooks))
    print('  pre-LLM context', measure(context))


if __name__ == '__main__':
    for count in (10, 100, 250):
        with TemporaryDirectory() as root:
            print(f'{count} documents, {4 * count} entries')
            benchmark(mounted_runtime(root, count))
