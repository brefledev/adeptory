"""Read Hermes settings without including profile contents in errors."""
from pathlib import Path

try:
    from ..core.model import KitError
except ImportError:
    from core.model import KitError


def read_settings(profile_home, settings=None):
    if settings is None:
        try:
            text = (Path(profile_home) / 'config.yaml').read_text(encoding='utf8')
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError):
            raise KitError('Check that Hermes config.yaml is readable as UTF-8.') from None
        try:
            import yaml
        except ImportError:
            raise KitError('PyYAML is required to read Hermes config.yaml.') from None
        try:
            # An empty stream has no documents. An explicit null is a non-mapping.
            documents = yaml.safe_load_all(text)
            settings = next(documents, {})
            extra = next(documents, ...)
        except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
            raise KitError('Fix the YAML in Hermes config.yaml and try again.') from None
        if extra is not ...:
            raise KitError('Use a single YAML document in Hermes config.yaml.')
    if not isinstance(settings, dict):
        raise KitError('Use a YAML mapping of settings in Hermes config.yaml.')
    return settings


def is_verified_local_dm(*, platform=None, source=None, session_id=None,
                         session_key=None, profile_name=None):
    """Verify that a host event originated from a direct local user session."""
    if not (platform == 'local' and session_key and session_id):
        return False
    if getattr(getattr(source, 'platform', None), 'value', None) != 'local':
        return False
    if getattr(source, 'chat_type', None) != 'dm':
        return False
    if getattr(source, 'chat_id', None) != session_id:
        return False
    if not getattr(source, 'user_id', None) or getattr(source, 'is_bot', True):
        return False
    if profile_name is not None and getattr(source, 'profile', None) not in (None, profile_name):
        return False
    return True
