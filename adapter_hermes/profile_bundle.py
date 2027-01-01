"""Prepare and safely upgrade local native-profile distributions."""
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import uuid

from .host_config import read_settings

try:
    from ..core.model import KitError, valid_id
except ImportError:
    from core.model import KitError, valid_id


PLUGIN_TOP_FILES = ('__init__.py', 'plugin.yaml', 'README.md', 'LICENSE')
PLUGIN_CODE_DIRS = ('core', 'adapter_hermes', 'skills', 'docs')
STARTER_PRESERVED_NAMES = ('starter-kit.json', 'starter-authority.json', 'starter-library')


def _bundled_plugin_asset_root():
    """Locate plugin root assets bundled inside an installed wheel."""
    pkg_root = Path(__file__).resolve().parents[1]
    candidates = []
    try:
        dist = importlib.metadata.distribution('adeptory')
        for rel in dist.files or ():
            if rel.name == 'plugin.yaml' and 'adeptory' in rel.parts:
                located = Path(dist.locate_file(rel)).resolve()
                if located.is_file():
                    candidates.append(located.parent)
                    break
    except Exception:
        pass
    for base in (Path(sysconfig.get_path('data')), Path(sys.prefix)):
        candidates.append((base / 'share' / 'adeptory' / 'plugin').resolve())
    for parent in pkg_root.parents:
        candidate = parent / 'share' / 'adeptory' / 'plugin'
        if candidate.is_dir():
            candidates.append(candidate.resolve())
            break
    for candidate in candidates:
        if (candidate / '__init__.py').is_file() and (candidate / 'plugin.yaml').is_file():
            return candidate
    return None


def plugin_version(source_repo=None):
    """Read the plugin version dynamically from plugin.yaml."""
    root = Path(source_repo).resolve() if source_repo is not None else Path(__file__).resolve().parents[1]
    candidates = [root / 'plugin.yaml', root / 'adapter_hermes' / 'plugin.yaml']
    if source_repo is None:
        asset_root = _bundled_plugin_asset_root()
        if asset_root is not None:
            candidates.append(asset_root / 'plugin.yaml')
    for candidate in candidates:
        if candidate.is_file():
            text = candidate.read_text(encoding='utf8')
            try:
                import yaml
                data = yaml.safe_load(text)
                if isinstance(data, dict) and data.get('version') is not None:
                    value = str(data['version']).strip()
                    if value:
                        return value
            except Exception:
                pass
            match = re.search(r'(?m)^version:\s*[\'"]?([^\s\'"]+)[\'"]?\s*$', text)
            if match:
                return match.group(1)
    raise KitError('cannot determine plugin version from plugin.yaml')


def _collect_tree(base_root, folder_names, top_files=()):
    base_root = Path(base_root).resolve()
    pairs = []
    for name in top_files:
        candidate = base_root / name
        if candidate.is_file() or candidate.is_symlink():
            pairs.append((candidate, Path(name)))
    for folder in folder_names:
        directory = base_root / folder
        if directory.is_symlink():
            raise KitError('plugin source contains a symlinked directory')
        if directory.is_dir():
            for path in directory.rglob('*'):
                if '__pycache__' in path.parts or path.suffix == '.pyc':
                    continue
                if path.is_file() or path.is_symlink():
                    pairs.append((path, path.relative_to(base_root)))
    for source, _rel in pairs:
        if source.is_symlink() or not source.resolve().is_relative_to(base_root):
            raise KitError('plugin bundle contains an escaping source path')
    return pairs


def _plugin_code_files(plugin_root):
    plugin_root = Path(plugin_root).resolve()
    for required in ('__init__.py', 'plugin.yaml', 'core', 'adapter_hermes'):
        if not (plugin_root / required).exists():
            raise KitError(f'plugin source is missing required path: {required}')
    return [source for source, _rel in _collect_tree(plugin_root, PLUGIN_CODE_DIRS, PLUGIN_TOP_FILES)]


def _resolve_plugin_bundle_files(source_repo=None):
    """Return (source_path, relative_target_path) pairs from a repo checkout or installed wheel."""
    if source_repo is not None:
        plugin_root = Path(source_repo).resolve()
        if not plugin_root.is_dir():
            raise KitError(f'plugin source directory does not exist: {plugin_root}')
        return [(source, source.relative_to(plugin_root)) for source in _plugin_code_files(plugin_root)]

    pkg_root = Path(__file__).resolve().parents[1]
    if (pkg_root / '__init__.py').is_file() and (pkg_root / 'plugin.yaml').is_file():
        return [(source, source.relative_to(pkg_root)) for source in _plugin_code_files(pkg_root)]

    asset_root = _bundled_plugin_asset_root()
    if asset_root is None:
        raise KitError(
            'plugin bundle assets are unavailable in this installation; '
            'pass --source <repo> or reinstall adeptory with bundled plugin assets'
        )
    for required in ('core', 'adapter_hermes'):
        candidate = pkg_root / required
        if candidate.is_symlink() or not candidate.is_dir():
            raise KitError(f'installed package is missing required directory: {required}')
    asset_files = _collect_tree(asset_root, ('skills', 'docs'), PLUGIN_TOP_FILES)
    code_files = _collect_tree(pkg_root, ('core', 'adapter_hermes'))
    return asset_files + code_files


def _verify_upgraded_plugin(profile_home, target_plugin):
    script = """
import importlib, importlib.util, json, sys, tempfile, types
from pathlib import Path

target = Path(sys.argv[1]).resolve()
profile = Path(sys.argv[2]).resolve()

class _IsolatedPluginImportGuard:
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split('.', 1)[0]
        if top in ('core', 'adapter_hermes'):
            raise ModuleNotFoundError(
                f'blocked non-isolated top-level import during plugin verification: {fullname}'
            )
        return None

for loaded in list(sys.modules):
    if loaded.split('.', 1)[0] in ('core', 'adapter_hermes'):
        sys.modules.pop(loaded, None)
sys.meta_path.insert(0, _IsolatedPluginImportGuard())

spec = importlib.util.spec_from_file_location(
    'adeptory_upgrade_verify',
    target / '__init__.py',
    submodule_search_locations=[str(target)],
)
if spec is None or spec.loader is None:
    raise RuntimeError('cannot load plugin spec')
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
if not callable(getattr(module, 'register', None)):
    raise RuntimeError('upgraded plugin does not expose register()')

for pkg in ('core', 'adapter_hermes'):
    pkg_dir = target / pkg
    if pkg_dir.is_dir():
        for py_file in sorted(pkg_dir.glob('*.py')):
            if py_file.name == '__init__.py':
                importlib.import_module(f'adeptory_upgrade_verify.{pkg}')
            else:
                importlib.import_module(f'adeptory_upgrade_verify.{pkg}.{py_file.stem}')

class SmokeContext:
    def __init__(self):
        self.tools, self.commands, self.hooks, self.skills, self.middleware = {}, {}, {}, {}, {}
    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {'toolset': toolset, 'schema': schema, 'handler': handler}
    def register_command(self, name, handler, **kwargs):
        self.commands[name] = handler
    def register_hook(self, hook_name, callback, **kwargs):
        self.hooks[hook_name] = callback
    def register_skill(self, name, path, **kwargs):
        self.skills[name] = path
    def register_middleware(self, kind, callback):
        self.middleware[kind] = callback

with tempfile.TemporaryDirectory() as smoke_root:
    storage = types.ModuleType('plugins.plugin_storage')
    storage.plugin_data_dir = lambda name: Path(smoke_root) / name
    plugins_pkg = types.ModuleType('plugins')
    plugins_pkg.plugin_storage = storage
    sys.modules['plugins'] = plugins_pkg
    sys.modules['plugins.plugin_storage'] = storage
    ctx = SmokeContext()
    runtime = module.register(ctx)
    expected_tools = {
        'adeptory_build', 'adeptory_library', 'adeptory_propose',
        'adeptory_source', 'adeptory_lookup', 'adeptory_note', 'adeptory_check',
    }
    if set(ctx.tools) != expected_tools:
        raise RuntimeError(f'unexpected tool set: {sorted(ctx.tools)}')
    if 'adeptory' not in ctx.commands:
        raise RuntimeError('missing adeptory command')
    if set(ctx.hooks) != {'pre_llm_call', 'pre_tool_call', 'post_tool_call', 'on_session_end'}:
        raise RuntimeError(f'unexpected hook set: {sorted(ctx.hooks)}')
    if set(ctx.middleware) != {'llm_request', 'tool_request'}:
        raise RuntimeError(f'unexpected middleware set: {sorted(ctx.middleware)}')
    guidance = ctx.hooks['pre_llm_call'](session_id='upgrade-smoke', user_message='hello')
    if not isinstance(guidance, dict) or 'context' not in guidance:
        raise RuntimeError('smoke pre_llm_call did not return context')
    lookup = json.loads(ctx.tools['adeptory_lookup']['handler']({}, session_id='upgrade-smoke'))
    if not isinstance(lookup, list):
        raise RuntimeError('smoke adeptory_lookup did not return a list')

kits_dir = profile / 'plugin-data' / 'adeptory' / 'kits'
if kits_dir.is_dir():
    kitstore_mod = sys.modules.get('adeptory_upgrade_verify.core.kitstore')
    if kitstore_mod is None:
        raise RuntimeError('upgraded core.kitstore failed to import')
    for kit_file in sorted(kits_dir.glob('*/kit.json')):
        data = json.loads(kit_file.read_text(encoding='utf-8'))
        kitstore_mod.kit_from_dict(data)

for mod_name, mod in list(sys.modules.items()):
    top = mod_name.split('.', 1)[0]
    if top in ('core', 'adapter_hermes'):
        raise RuntimeError(f'non-isolated module loaded during verification: {mod_name}')
    if top == 'adeptory_upgrade_verify' and mod is not None:
        mod_file = getattr(mod, '__file__', None)
        if mod_file is not None and not Path(mod_file).resolve().is_relative_to(target):
            raise RuntimeError(f'module {mod_name} resolved outside upgraded plugin: {mod_file}')
"""
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    with tempfile.TemporaryDirectory(prefix='adeptory-upgrade-smoke-') as cwd:
        result = subprocess.run(
            [sys.executable, '-c', script, str(target_plugin), str(profile_home)],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding='utf8',
            errors='replace',
            timeout=60,
        )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or f'exit code {result.returncode}').strip()
        raise KitError(detail)


def upgrade_profile(profile_root, source_repo=None, *, backup_dir=None):
    """Upgrade only versioned plugin code in plugins/adeptory with verified rollback.

    Strictly preserves SOUL.md, config.yaml, profile.yaml, plugin-data/ (including
    kit.json and adoption records), library/, profile-root skills/, starter seed
    artifacts inside plugins/adeptory, and any other plugins or guards.
    """
    raw_profile = Path(profile_root)
    if raw_profile.is_symlink():
        raise KitError('profile root cannot be a symlink')
    profile_home = raw_profile.resolve()
    if not profile_home.is_dir():
        raise KitError(f'profile directory does not exist: {profile_home}')

    plugins_dir = profile_home / 'plugins'
    if plugins_dir.is_symlink() or not plugins_dir.is_dir():
        raise KitError('target profile does not have a regular plugins directory')
    target_plugin = plugins_dir / 'adeptory'
    if target_plugin.is_symlink() or not target_plugin.is_dir():
        raise KitError('target profile does not have an installed plugins/adeptory directory')
    if not target_plugin.resolve().is_relative_to(profile_home):
        raise KitError('target plugin directory escapes profile root')
    for existing in target_plugin.rglob('*'):
        if existing.is_symlink() or not existing.resolve().is_relative_to(target_plugin.resolve()):
            raise KitError('installed plugin directory contains an escaping path')

    source_pairs = _resolve_plugin_bundle_files(source_repo)
    new_version = plugin_version(source_repo)
    previous_version = plugin_version(target_plugin) if (target_plugin / 'plugin.yaml').is_file() else None

    saved_backup = None
    if backup_dir is not None:
        raw_backup = Path(backup_dir)
        if raw_backup.is_symlink():
            raise KitError('backup directory cannot be a symlink')
        saved_backup = raw_backup.resolve()
        if saved_backup.is_relative_to(plugins_dir.resolve()):
            raise KitError('backup directory must stay outside plugins/')
        if saved_backup.exists() and (not saved_backup.is_dir() or any(saved_backup.iterdir())):
            raise KitError('backup directory must be empty')

    with tempfile.TemporaryDirectory(prefix='adeptory-upgrade-') as work:
        work_path = Path(work)
        backup_snapshot = saved_backup if saved_backup is not None else (work_path / 'backup')
        if saved_backup is not None and saved_backup.exists():
            saved_backup.rmdir()
        shutil.copytree(target_plugin, backup_snapshot)

        staged = work_path / 'staged'
        staged.mkdir()
        for source, rel_path in source_pairs:
            copy = staged / rel_path
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, copy)

        preserved_starter = []
        for name in STARTER_PRESERVED_NAMES:
            existing = backup_snapshot / name
            if existing.is_file():
                shutil.copy2(existing, staged / name)
                preserved_starter.append(name)
            elif existing.is_dir():
                shutil.copytree(existing, staged / name)
                preserved_starter.append(name)

        try:
            shutil.rmtree(target_plugin)
            shutil.copytree(staged, target_plugin)
            _verify_upgraded_plugin(profile_home, target_plugin)
        except BaseException as exc:
            if target_plugin.exists():
                shutil.rmtree(target_plugin)
            shutil.copytree(backup_snapshot, target_plugin)
            if isinstance(exc, Exception):
                raise KitError(f'plugin upgrade failed verification and was rolled back: {exc}') from exc
            raise

    return {
        'profile_root': str(profile_home),
        'plugin_dir': str(target_plugin),
        'previous_version': previous_version,
        'version': new_version,
        'upgraded_files': len(source_pairs),
        'preserved_starter': preserved_starter,
        'verified': True,
        'rolled_back': False,
        'backup_path': str(saved_backup) if saved_backup is not None else None,
    }


def _profile_home(name):
    from hermes_constants import get_default_hermes_root
    root = (Path(get_default_hermes_root()) / 'profiles').resolve()
    home = (root / name).resolve()
    if not home.is_relative_to(root):
        raise KitError('generated profile must remain inside the host profiles directory')
    return home


def _reload(home):
    sibling = Path(sys.executable).with_name('hermes.exe' if sys.platform == 'win32' else 'hermes')
    executable = str(sibling) if sibling.is_file() else shutil.which('hermes')
    if not executable:
        raise KitError('the host Hermes CLI is required to refresh the generated profile')
    receipts = []
    for action in ('disable', 'enable'):
        command = [executable, '-p', home.name, 'plugins', action, 'adeptory']
        # Enabling can prepare declared dependencies in a cold host environment.
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf8', errors='replace', timeout=600)
        receipts.append({'command': command, 'exit_code': result.returncode,
                         'stdout': result.stdout, 'stderr': result.stderr})
        if result.returncode:
            return {'reloaded': False, 'commands': receipts,
                    'error': 'Resolve the host CLI response and enable Adeptory in the target profile before continuing.'}
    message = ' '.join(result.stdout.lower().split())
    return {'reloaded': 'gateway reloaded plugins' in message, 'commands': receipts}


def complete_delivery(kit_id, profile_name, plan):
    target = installed(kit_id, profile_name)
    path = Path(target['library']) / 'build-plan.json'
    seed = Path(target['home']) / 'plugins' / 'adeptory' / 'starter-library' / kit_id / 'build-plan.json'
    if seed.is_file() and path.is_file() and path.read_bytes() == seed.read_bytes():
        try:
            from ..core.library import atomic_json
        except ImportError:
            from core.library import atomic_json
        atomic_json(path, plan)
    return target


def refresh(kit_id, profile_name):
    """Refresh native tool exposure for an installed distribution of this specialist."""
    profile_name = valid_id(profile_name)
    home = Path(_profile_home(profile_name)).resolve()
    starter = home / 'plugins' / 'adeptory' / 'starter-kit.json'
    if starter.is_file():
        if not starter.resolve().is_relative_to(home):
            raise KitError('target profile starter must stay inside its profile')
        data = json.loads(starter.read_text(encoding='utf8'))
        if data.get('id') != kit_id or data.get('scope', {}).get('import_origin', {}).get('kit_id') != kit_id:
            raise KitError('target profile belongs to a different specialist')
    else:
        installed(kit_id, profile_name)
    answer = _reload(home)
    ready = bool(answer and answer.get('reloaded'))
    next_step = 'Verify tool discovery and a library search/read in a fresh target-profile session.'
    if not answer or answer.get('error'):
        next_step = 'Resolve the host CLI response before opening a fresh target-profile session.'
    return {'profile_name': profile_name, 'kit_id': kit_id, 'profile_home': str(home),
            'status': 'profile-reloaded' if ready else 'reload-pending', 'host_response': answer,
            'next': next_step,
            'scope': 'Public Hermes CLI disable/enable for this generated profile; user adoption and observed task success retain separate evidence.'}


def installed(kit_id, profile_name, expected=None, fingerprint=None):
    profile_name = valid_id(profile_name)
    home = _profile_home(profile_name)
    starter = home / 'plugins' / 'adeptory' / 'starter-kit.json'
    seed = json.loads(starter.read_text(encoding='utf8')) if starter.is_file() else None
    if seed is not None and seed.get('id') != kit_id:
        raise KitError('install the generated specialist in its final Hermes profile first')
    active = home / 'plugin-data' / 'adeptory' / 'kits' / kit_id / 'kit.json'
    library = home / 'library' / kit_id / 'manifest.json'
    if not active.is_file() or not library.is_file():
        raise KitError('verify that the installed profile loads its specialist and own library')
    saved = json.loads(active.read_text(encoding='utf8'))
    if saved.get('scope', {}).get('import_origin', {}).get('kit_id') != kit_id:
        raise KitError('target profile must contain the generated specialist identity')
    if saved.get('adoption', {}).get('origin') != 'verified-user-build-request':
        raise KitError('the installed profile must load the completed, request-authorized specialist')
    if expected is not None:
        snapshot = seed if seed is not None else saved
        origin = snapshot.get('scope', {}).get('import_origin', {})
        def content(data):
            data = json.loads(json.dumps(data))
            data.pop('version', None)
            data.pop('adoption', None)
            data.get('scope', {}).pop('import_origin', None)
            return data
        if (origin.get('version') != expected.version
                or content(snapshot) != content(expected.to_dict())
                or content(saved) != content(snapshot)):
            raise KitError('the installed specialist differs from the current package; prepare and install a refreshed distribution')
        if fingerprint is not None:
            try:
                from ..core.library import KnowledgeLibrary
            except ImportError:
                from core.library import KnowledgeLibrary
            if KnowledgeLibrary(home / 'library').fingerprint(kit_id) != fingerprint:
                raise KitError('the installed library differs from the current package; refresh the distribution')
    return {'name': profile_name, 'home': str(home), 'library': str(library.parent), 'kit_id': kit_id}


def prepare(store, library, kit_id, profile_name, host_settings=None):
    import yaml
    profile_name = valid_id(profile_name)
    kit = store.load(kit_id)
    host_settings = read_settings(library.root.parent, host_settings)
    destination = library.root / '_profile-bundles' / (profile_name + '-' + uuid.uuid4().hex[:8])
    store.export(kit_id, destination)
    shutil.copy2(destination / 'runtime' / 'SOUL.md', destination / 'SOUL.md')
    target = destination / 'plugins' / 'adeptory'
    for source, rel_path in _resolve_plugin_bundle_files():
        copy = target / rel_path
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, copy)
    starter = kit.to_dict()
    starter['version'] = 1
    starter['scope']['import_origin'] = {'kit_id': kit.id, 'version': kit.version}
    starter['adoption'] = {'status': 'proposed', 'origin': 'none', 'choices': {}}
    (target / 'starter-kit.json').write_text(json.dumps(starter, ensure_ascii=False, indent=2), encoding='utf8')
    if kit.adoption.origin == 'verified-user-build-request':
        authority = {'origin': kit.adoption.origin, 'actor': kit.adoption.actor,
                     'choices': kit.adoption.choices,
                     'starter_sha256': hashlib.sha256((target / 'starter-kit.json').read_bytes()).hexdigest()}
        (target / 'starter-authority.json').write_text(json.dumps(authority, ensure_ascii=False, indent=2), encoding='utf8')
    if (destination / 'library').exists():
        shutil.copytree(destination / 'library', target / 'starter-library')
    config = {'plugins': {'enabled': ['adeptory']},
              'platform_toolsets': {'cli': ['hermes-cli', 'adeptory']}}
    if type(host_settings.get('_config_version')) is int:
        config['_config_version'] = host_settings['_config_version']
    model = host_settings.get('model', {})
    if isinstance(model, dict):
        selection = {key: model[key] for key in ('provider', 'default')
                     if isinstance(model.get(key), str) and model[key].strip()}
        if selection:
            config['model'] = selection
    (destination / 'config.yaml').write_text(yaml.safe_dump(config), encoding='utf8')
    manifest = {'name': profile_name, 'version': plugin_version(), 'description': kit.goal,
                'hermes_requires': '>=0.23.1',
                'distribution_owned': ['SOUL.md', 'config.yaml', 'plugins']}
    (destination / 'distribution.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf8')
    sibling = Path(sys.executable).with_name('hermes.exe' if sys.platform == 'win32' else 'hermes')
    executable = str(sibling) if sibling.is_file() else (shutil.which('hermes') or 'hermes')
    return {'profile_name': profile_name, 'directory': str(destination), 'kit_id': kit_id,
            'installation': [executable, 'profile', 'install', str(destination), '--name', profile_name],
            'verification_cli': [executable, '-p', profile_name, 'chat', '--oneshot', '--format', 'stream-json'],
            'after_install': {'tool': 'adeptory_build', 'operation': 'refresh_profile',
                              'kit_id': kit_id, 'profile_name': profile_name},
            'status': 'prepared-local-distribution',
            'remaining': ['Host profile installation', 'Provider/credential setup through the host',
                          'Host instruction and protection-policy setup and verification',
                          'Native plugin loading and any required host reload',
                          'Original-request authorization in the installed profile', 'Native task verification']}
