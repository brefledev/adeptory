"""Read Hermes settings without including profile contents in errors."""
from pathlib import Path

try:
    from ..core.model import KitError
except ImportError:
    from core.model import KitError


def read_settings(profile_home, settings=None):
    if settings is None:
        import yaml
        try:
            text = (Path(profile_home) / 'config.yaml').read_text(encoding='utf8')
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError):
            raise KitError('Check that Hermes config.yaml is readable as UTF-8.') from None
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
