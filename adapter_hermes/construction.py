"""Durable build progress, native task projection and same-turn completion control."""
from datetime import datetime, timezone
import hashlib
import json
import uuid

from .native_flow import task_items, force_tool_use, clarify_args, submitted_answer
from .profile_bundle import installed
from .verification import native_profile_name

try:
    from ..core.library import atomic_json
    from ..core.model import KitError
except ImportError:
    from core.library import atomic_json
    from core.model import KitError


KIT_FIELDS = ('pending_build_question', 'observed_tools', 'profile_name', 'profile_bundle',
              'bundle_version', 'host_refusal', 'build_pause_reason')
FIELDS = ('building_id', 'build_active', 'build_turn', 'build_paused', 'build_authorization',
          'native_task_signature', 'finish_requested', 'pending_observations', 'question_owners',
          'ended_invocations') + KIT_FIELDS


def _current_question(state):
    prepared = state.get('pending_build_question')
    if prepared and prepared.get('kit_id') == state.get('building_id'):
        return prepared


def _current_observations(state):
    # A late result still produces a receipt for the kit that invoked the tool.
    kit_id = state.get('building_id')
    return [item for item in state.get('observed_tools', []) if item.get('kit_id', kit_id) == kit_id]


def invocation_key(tool_name, args):
    value = json.dumps({'tool': tool_name, 'args': args}, sort_keys=True,
                       ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(value.encode('utf8')).hexdigest()


def _register_question(state, prepared):
    # A post-only answer is unambiguous while just one kit has asked this question.
    call = clarify_args(prepared['question'], prepared['choices'])
    key = invocation_key('clarify', call)
    owners = state.setdefault('question_owners', {})
    if owners.setdefault(key, prepared['kit_id']) != prepared['kit_id']:
        owners[key] = None
        prepared['requires_call_id'] = True
    return call


def _needs_call_id(state, key):
    ended = state.get('ended_invocations', {})
    if ended.get(key):
        return True
    for item in state.get('pending_observations', ()):
        if item['invocation_key'] != key:
            continue
        # Retrying a still-ambiguous read would lose the new revision too.
        if item.get('ambiguous') or item.get('package_state') is None or key in ended:
            return True
    return False


def _retire_observations(state):
    # A zero count still guards against post-only evidence and missing return IDs.
    ended = state.setdefault('ended_invocations', {})
    pending = state.get('pending_observations', [])
    for item in pending:
        key = item['invocation_key']
        ended.setdefault(key, 0)
        if not item.get('tool_call_id'):
            ended[key] += 1
    state['pending_observations'] = [item for item in pending if item.get('tool_call_id')]


class Construction:
    def __init__(self, root, builder, state):
        self.root, self.builder, self.state = root, builder, state

    def _path(self, session_id):
        key = hashlib.sha256(session_id.encode('utf8')).hexdigest()
        return self.root / 'build-sessions' / (key + '.json')

    def read(self, session_id):
        path = self._path(session_id)
        state = json.loads(path.read_text(encoding='utf8')) if path.is_file() else {}
        if isinstance(state.get('ended_invocations'), list):
            # Older snapshots saved the keys but not the number of missing results.
            state['ended_invocations'] = dict.fromkeys(state['ended_invocations'], 1)
        # A legacy session can still hold the preceding kit's question after a switch.
        old = state.get('pending_build_question')
        if 'question_owners' not in state and isinstance(old, dict) and {'kit_id', 'question', 'choices'} <= old.keys():
            _register_question(state, old)
        return state

    def save(self, session_id):
        state = self.state(session_id) if session_id else {}
        saved = {k: state[k] for k in FIELDS if k in state}
        if 'observed_tools' in saved:
            saved['observed_tools'] = _current_observations(state)
        atomic_json(self._path(session_id), saved)

    def start(self, session_id, kit_id):
        state = self.state(session_id)
        # Runtime has already assigned building_id. Pending calls retain their own kit IDs.
        if self.read(session_id).get('building_id') != kit_id:
            for key in KIT_FIELDS:
                state.pop(key, None)
        state.update(building_id=kit_id, build_active=True, build_paused=False,
                     build_turn=state.get('current_turn'), finish_requested=False)
        state.pop('native_task_signature', None)
        self.save(session_id)

    def progress(self, session_id, kit_id):
        progress = self.builder.plans.progress(kit_id)
        items = task_items(progress)
        state = self.state(session_id) if session_id else {}
        if state.get('building_id') != kit_id:
            state = {}
        return {**progress, 'native_tasks': {'todos': items, 'merge': True},
                'sync_tasks': state.get('native_task_signature') != items,
                'profile_name': state.get('profile_name'), 'profile_bundle': state.get('profile_bundle'),
                'observed_tools': _current_observations(state)[-8:]}

    def llm_request(self, request, session_id=None, turn_id=None, provider='', api_mode='', **kwargs):
        if not session_id:
            return None
        state = self.state(session_id)
        state['current_turn'] = turn_id
        if not state.get('build_active') or state.get('build_paused'):
            return None
        if state.get('build_turn') not in (None, turn_id):
            return None
        state['build_turn'] = turn_id
        self.save(session_id)
        rewritten = force_tool_use(request, provider, api_mode)
        if rewritten == request:
            return None
        return {'request': rewritten, 'source': 'adeptory',
                'reason': 'Finish and verify the specialist before completing this build turn.'}

    def tool_request(self, tool_name, args, session_id=None, **kwargs):
        if tool_name not in {'todo_list', 'clarify'} or not session_id:
            return None
        state = self.state(session_id)
        if not state.get('build_active') or not state.get('building_id'):
            return None
        if tool_name == 'clarify':
            prepared = _current_question(state)
            if prepared:
                return {'args': clarify_args(prepared['question'], prepared['choices']),
                        'source': 'adeptory', 'reason': 'Ask the saved blocking question with native controls.'}
            return None
        progress = self.progress(session_id, state['building_id'])
        return {'args': progress['native_tasks'], 'source': 'adeptory',
                'reason': 'Display the saved build progress in the native Tasks panel.'}

    def pre_tool(self, tool_name, args, session_id, tool_call_id=None):
        state = self.state(session_id)
        if not state.get('build_active') or not state.get('building_id'):
            # Unrelated work can run during a pause, including after a crash
            # without an end-of-turn hook. Wait for both results in either order.
            pending = state.get('pending_observations', ())
            ended = state.get('ended_invocations', {})
            if pending or ended:
                key = invocation_key(tool_name, args)
                if tool_call_id and any(item.get('tool_call_id') == tool_call_id for item in pending):
                    return None
                if ended.get(key) or any(item['invocation_key'] == key for item in pending):
                    _retire_observations(state)
                    if tool_call_id:
                        state['pending_observations'].append({
                            'tool': tool_name, 'invocation_key': key, 'tool_call_id': tool_call_id,
                            'kit_id': None})
                    else:
                        state['ended_invocations'][key] += 1
                    self.save(session_id)
            return None
        progress = self.progress(session_id, state['building_id'])
        allowed = {'todo_list', 'tool_describe', 'tool_search'}
        if tool_name == 'adeptory_build' and args.get('operation') in {'status', 'progress'}:
            allowed.add(tool_name)
        if progress['sync_tasks'] and tool_name not in allowed:
            return {'action': 'block', 'message': 'Update the native Tasks panel first: call todo_list '
                    'with the native_tasks returned by adeptory_build progress. Then continue building.'}
        if tool_name == 'clarify':
            prepared = _current_question(state)
            if not prepared:
                task = progress.get('next_executable_task')
                return {'action': 'block', 'message': ('Continue independent construction: ' + task['description'])
                        if task else 'Prepare the genuinely blocking question with adeptory_build question first.'}
            if args != clarify_args(prepared['question'], prepared['choices']):
                return {'action': 'block', 'message': 'Ask the saved blocking question with its prepared native clarify arguments.'}
            if prepared.get('requires_call_id') and not tool_call_id:
                return {'action': 'block', 'message': 'This question was used for another specialist. '
                        'Use distinct wording or a host that supplies a tool call ID.'}
            if tool_call_id:
                prepared['tool_call_id'] = tool_call_id
                self.save(session_id)
        if tool_name not in {'todo_list', 'clarify', 'adeptory_build', 'tool_describe', 'tool_search'}:
            pending = state.setdefault('pending_observations', [])
            if tool_call_id and any(item.get('tool_call_id') == tool_call_id for item in pending):
                return None
            key = invocation_key(tool_name, args)
            if not tool_call_id and _needs_call_id(state, key):
                return {'action': 'block', 'message': 'An earlier call is still unresolved with '
                        'these arguments. Use distinct arguments or a host with paired tool call IDs.'}
            kit = self.builder.store.load(state['building_id'])
            package_state = {'version': kit.version,
                             'library_fingerprint': self.builder.library.fingerprint(kit.id)}
            target = native_profile_name(args.get('command')) if tool_name == 'terminal' else None
            native_state = None
            if target is not None and target == state.get('profile_name'):
                try:
                    installed(kit.id, target, expected=kit,
                              fingerprint=package_state['library_fingerprint'])
                except KitError as exc:
                    return {'action': 'block', 'message': 'Refresh the generated specialist before its native check: ' + str(exc)}
                native_state = {'name': target, **package_state}
            pending.append({'tool': tool_name, 'invocation_key': key,
                            'tool_call_id': tool_call_id, 'kit_id': kit.id,
                            'package_state': package_state, 'native_profile_state': native_state,
                            'invoked_at': datetime.now(timezone.utc).isoformat()})
            self.save(session_id)
        return None

    def question(self, session_id, kit_id, question_id, choices):
        state = self.state(session_id)
        if state.get('building_id') != kit_id:
            raise KitError('prepare a question for the current build')
        progress = self.progress(session_id, kit_id)
        if progress.get('next_executable_task'):
            raise KitError('Continue independent construction before asking a blocking question: '
                           + progress['next_executable_task']['description'])
        question = next((q for q in progress['user_blockers'] if q['id'] == question_id), None)
        if question is None:
            raise KitError('the question must identify an unresolved user blocker in the saved plan')
        kit = self.builder.store.load(kit_id)
        prepared = {'kit_id': kit_id, 'version': kit.version,
                    'fingerprint': self.builder.library.fingerprint(kit_id),
                    'question_id': question_id, 'question': question['question'], 'choices': choices}
        call = _register_question(state, prepared)
        state['pending_build_question'] = prepared
        self.save(session_id)
        return {'tool': 'clarify', 'arguments': call, 'why': question['why']}

    def post_tool(self, tool_name, args, result, session_id, tool_call_id=None, status=None):
        state = self.state(session_id)
        pending = state.get('pending_observations', [])
        captured = None
        match = next((index for index, item in enumerate(pending)
                      if tool_call_id and item.get('tool_call_id') == tool_call_id
                      and item['tool'] == tool_name), None)
        # A blocked attempt may have stopped before registration. Only an
        # exact call ID can retire a pending operation in that case.
        if match is None and status != 'blocked':
            key = invocation_key(tool_name, args)
            # Never guess which result arrived first. An unanswered anonymous
            # call excludes another anonymous invocation until its result arrives.
            ended = state.get('ended_invocations', {})
            if ended.get(key):
                ended[key] -= 1
                self.save(session_id)
                return
            # Once interrupted, identified calls for this key need both IDs.
            # An unlabelled callback could be the fresh result or a late one.
            candidates = [index for index, item in enumerate(pending)
                          if item['invocation_key'] == key and (not item.get('tool_call_id')
                              or (not tool_call_id and key not in ended))]
            if not candidates and key in ended:
                return
            if any(pending[i]['kit_id'] != state.get('building_id') or pending[i].get('ambiguous')
                   for i in candidates):
                # Arguments alone cannot identify a call across builds. Drop one
                # anonymous result and remember the ambiguity until its peers
                # finish, even after a restart. Exact IDs still match above.
                anonymous = next((i for i in candidates if not pending[i].get('tool_call_id')), None)
                for i in candidates:
                    pending[i]['ambiguous'] = True
                if anonymous is not None:
                    pending.pop(anonymous)
                self.save(session_id)
                return
            if len(candidates) > 1:
                for index in candidates:
                    pending[index]['package_state'] = None
            match = candidates[0] if candidates else None
        if match is not None:
            captured = pending.pop(match)
            self.save(session_id)
            if captured['kit_id'] is None:
                return  # This call started outside the build.
        if not state.get('build_active'):
            return
        try:
            value = json.loads(result) if isinstance(result, str) else result
        except (TypeError, ValueError):
            value = result
        if not state.get('building_id'):
            if status == 'blocked':
                detail = json.dumps(value, sort_keys=True, ensure_ascii=False)
                previous = state.get('host_refusal', {})
                count = previous.get('count', 0) + 1 if previous.get('detail') == detail else 1
                state['host_refusal'] = {'detail': detail, 'count': count}
                if count >= 2:
                    state.update(build_active=False, build_paused=True,
                                 build_pause_reason='The host repeatedly refused tool access. Your request is saved. '
                                 'Resolve the host response before resuming: ' + detail)
            else:
                state.pop('host_refusal', None)
            self.save(session_id)
            return
        kit_id = state['building_id']
        if tool_name == 'todo_list':
            if (status in {'failed', 'error', 'blocked', 'cancelled', 'interrupted'}
                    or (isinstance(value, dict) and value.get('error'))):
                return
            expected = task_items(self.builder.plans.progress(kit_id))
            actual = {item.get('id'): item for item in value.get('todos', [])} if isinstance(value, dict) else {}
            if all(actual.get(item['id']) == item for item in expected):
                state['native_task_signature'] = expected
                if state.get('finish_requested'):
                    state['build_active'] = False
            self.save(session_id)
            return
        if tool_name == 'clarify':
            prepared = _current_question(state)
            if prepared:
                expected = prepared.get('tool_call_id')
                if expected and tool_call_id:
                    if expected != tool_call_id:
                        return
                else:
                    owners = state.get('question_owners', {})
                    if prepared.get('requires_call_id') or owners.get(invocation_key('clarify', args), kit_id) != kit_id:
                        return
                if status in {'failed', 'error', 'blocked', 'cancelled', 'interrupted'}:
                    state.update(build_active=False, build_paused=True)
                    self.save(session_id)
                    return
                kit = self.builder.store.load(kit_id)
                answer = submitted_answer(args, value, prepared['question'], prepared['choices'])
                current_question = next((q for q in self.builder.plans.read(kit_id)['questions']
                                         if q['id'] == prepared['question_id']), {})
                if (answer is not None and kit.version == prepared['version']
                        and current_question.get('question') == prepared['question']
                        and self.builder.library.matches_fingerprint(kit_id, prepared['fingerprint'])):
                    plan = self.builder.plans.read(kit_id)
                    question = next(q for q in plan['questions'] if q['id'] == prepared['question_id'])
                    question['resolution'] = {'answer': answer, 'origin': 'native-user-response',
                                              'tool_call_id': tool_call_id}
                    resolved = {q['id'] for q in plan['questions'] if q.get('resolution')}
                    completed = {task['id'] for task in plan['tasks'] if task['status'] == 'complete'}
                    for task in plan['tasks']:
                        if (task['status'] == 'blocked' and prepared['question_id'] in task.get('blocked_by', [])
                                and all(dep in resolved | completed for dep in task.get('blocked_by', []))):
                            task['status'] = 'pending'
                    self.builder.plans.update(kit_id, {'questions': plan['questions'], 'tasks': plan['tasks']})
                    state.pop('pending_build_question', None)
                else:
                    state.update(build_active=False, build_paused=True)
            self.save(session_id)
            return
        if tool_name in {'adeptory_build', 'tool_describe', 'tool_search'}:
            return
        if status == 'blocked' and captured is None:
            return
        ident = uuid.uuid4().hex
        receipt = {'id': ident, 'kit_id': captured['kit_id'] if captured else kit_id,
                   'session_id': session_id, 'tool': tool_name,
                   'args': args, 'result': value, 'tool_call_id': tool_call_id, 'status': status,
                   'package_state': captured['package_state'] if captured else None,
                   'native_profile_state': captured.get('native_profile_state') if captured else None,
                   'invoked_at': captured['invoked_at'] if captured else None,
                   'observed_at': datetime.now(timezone.utc).isoformat()}
        atomic_json(self.root / 'build-observations' / (ident + '.json'), receipt)
        state.setdefault('observed_tools', []).append({'receipt_id': ident, 'kit_id': receipt['kit_id'],
                                                      'tool': tool_name, 'observed_at': receipt['observed_at']})
        self.save(session_id)

    def validate_evidence(self, session_id, data):
        for task in data.get('tasks', []):
            for evidence in task.get('evidence', []):
                if evidence.get('kind') not in {'host-receipt', 'demonstration'}:
                    continue
                key = 'actual_receipt_id' if evidence['kind'] == 'demonstration' else 'receipt_id'
                ident = evidence.get(key)
                if not isinstance(ident, str) or len(ident) != 32 or any(c not in '0123456789abcdef' for c in ident):
                    raise KitError(key + ' must identify an observed tool receipt from build progress')
                path = self.root / 'build-observations' / (ident + '.json')
                if not path.is_file():
                    raise KitError('the supporting tool observation is missing')
                record = json.loads(path.read_text(encoding='utf8'))
                if record['session_id'] != session_id or record['kit_id'] != self.state(session_id)['building_id']:
                    raise KitError('the supporting observation belongs to another build')
                if record.get('status') in {'failed', 'error', 'blocked', 'cancelled', 'interrupted'}:
                    raise KitError('a failed tool observation cannot complete construction')
                if isinstance(record['result'], dict) and record['result'].get('error'):
                    raise KitError('a failed tool observation cannot complete construction')

    def end_turn(self, session_id=None, turn_id=None, interrupted=False, completed=False, failed=False, **kwargs):
        if not session_id:
            return
        state = self.state(session_id)
        if turn_id and state.get('build_turn') not in (None, turn_id):
            return
        pending = state.get('pending_observations', [])
        if pending:
            _retire_observations(state)
        if state.get('build_active'):
            state.update(build_active=False, build_paused=True)
            state['build_turn'] = None
        elif not pending:
            return
        self.save(session_id)
