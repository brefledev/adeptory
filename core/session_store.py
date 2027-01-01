"""Atomic per-session mount, review, decision, and receipt persistence."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from .model import KitError

SESSION_SCHEMA_VERSION = 1
PERSISTED_SESSION_FIELDS = ("kit_id", "subject", "reviewed", "decisions", "receipt")


class SessionStore:
    """Persist mounted session state under <root>/sessions/ with atomic JSON writes."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.sessions_dir = self.root / "sessions"
        self._lock = threading.RLock()

    def _validate_session_id(self, session_id):
        if not isinstance(session_id, str) or not session_id.strip():
            raise KitError("a host session ID is required")
        return session_id

    def _path(self, session_id):
        self._validate_session_id(session_id)
        if self.sessions_dir.is_symlink():
            raise KitError("session storage directory cannot be redirected")
        resolved_dir = self.sessions_dir.resolve()
        if not resolved_dir.is_relative_to(self.root):
            raise KitError("session storage path escapes data root")
        key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        path = self.sessions_dir / (key + ".json")
        if path.is_symlink():
            raise KitError("session record cannot be redirected")
        if not path.resolve().is_relative_to(resolved_dir):
            raise KitError("session record escapes session directory")
        return path

    @staticmethod
    def _atomic_write(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".adeptory-session-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, ensure_ascii=False, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _decode(raw):
        if raw is None:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise KitError(f"cannot load session state: {exc}") from exc
        if not isinstance(data, dict):
            raise KitError("session state must be a JSON object")
        version = data.get("schema_version", SESSION_SCHEMA_VERSION)
        if type(version) is not int or version != SESSION_SCHEMA_VERSION:
            raise KitError(f"unsupported session schema_version: {version}")
        return {key: deepcopy(data[key]) for key in PERSISTED_SESSION_FIELDS if key in data}

    def read_bytes(self, session_id):
        path = self._path(session_id)
        with self._lock:
            try:
                return path.read_bytes()
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise KitError(f"cannot load session state: {exc}") from exc

    def load_if_changed(self, session_id, last_raw):
        raw = self.read_bytes(session_id)
        if raw == last_raw:
            return False, last_raw, None
        return True, raw, self._decode(raw)

    def load(self, session_id):
        return self._decode(self.read_bytes(session_id))

    def save(self, session_id, state):
        if not isinstance(state, dict):
            raise KitError("session state must be an object")
        path = self._path(session_id)
        persisted = {key: deepcopy(state[key]) for key in PERSISTED_SESSION_FIELDS if key in state}
        with self._lock:
            if not persisted:
                if path.exists():
                    path.unlink()
                return {}
            payload = {
                "schema_version": SESSION_SCHEMA_VERSION,
                "session_id": session_id,
                **persisted,
            }
            self._atomic_write(path, payload)
            return persisted

    def delete(self, session_id):
        path = self._path(session_id)
        with self._lock:
            if path.exists():
                path.unlink()
                return True
            return False

    def list_sessions(self):
        with self._lock:
            if self.sessions_dir.is_symlink():
                raise KitError("session storage directory cannot be redirected")
            if not self.sessions_dir.is_dir():
                return []
            resolved_dir = self.sessions_dir.resolve()
            if not resolved_dir.is_relative_to(self.root):
                raise KitError("session storage path escapes data root")
            records = []
            for path in sorted(self.sessions_dir.glob("*.json")):
                if path.is_symlink() or not path.resolve().is_relative_to(resolved_dir):
                    raise KitError("session record escapes session directory")
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise KitError(f"cannot load session state {path.name}: {exc}") from exc
                if not isinstance(data, dict):
                    raise KitError(f"invalid session state in {path.name}")
                entry = {"session_id": data.get("session_id", path.stem)}
                for key in PERSISTED_SESSION_FIELDS:
                    if key in data:
                        entry[key] = deepcopy(data[key])
                records.append(entry)
            return records
