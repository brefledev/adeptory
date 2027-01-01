"""Portable workspace path resolution and package version lookup."""
import importlib.metadata
import os
from pathlib import Path
import re

from .model import KitError


def package_version() -> str:
    """Read the Adeptory version from plugin.yaml, pyproject.toml, or installed wheel metadata."""
    repo_root = Path(__file__).resolve().parents[1]
    for candidate, pattern in (
        (repo_root / "plugin.yaml", r'(?m)^version:\s*[\'"]?([^\s\'"]+)[\'"]?\s*$'),
        (repo_root / "pyproject.toml", r'(?m)^version\s*=\s*"([^"]+)"\s*$'),
    ):
        if candidate.is_file():
            match = re.search(pattern, candidate.read_text(encoding="utf-8"))
            if match:
                return match.group(1)
    try:
        return importlib.metadata.version("adeptory")
    except importlib.metadata.PackageNotFoundError:
        return "0.2.0"


def resolve_workspace(root=None, profile_root=None):
    """Resolve (data_root, library_root, home_root) for standalone or profile layouts.

    Priority: explicit --root/--data -> --profile-root alias -> ADEPTORY_HOME -> ~/.adeptory.
    """
    raw = root or profile_root or os.environ.get("ADEPTORY_HOME")
    if raw:
        candidate = Path(raw).expanduser()
    else:
        candidate = Path.home() / ".adeptory"
    if candidate.is_symlink():
        raise KitError("workspace root cannot be a symlink")
    resolved = candidate.resolve()
    if resolved.parts[-2:] == ("plugin-data", "adeptory"):
        home_root = resolved.parent.parent
        return resolved, home_root / "library", home_root
    plugin_data = resolved / "plugin-data" / "adeptory"
    if plugin_data.is_dir():
        return plugin_data, resolved / "library", resolved
    return resolved, resolved / "library", resolved
