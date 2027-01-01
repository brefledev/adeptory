"""Atomic per-session mount, review, decision, and receipt persistence."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from weakref import WeakValueDictionary

from .model import KitError

SESSION_SCHEMA_VERSION = 1
PERSISTED_SESSION_FIELDS = ("kit_id", "subject", "reviewed", "decisions", "receipt")

_SESSION_WRITER_LOCKS = WeakValueDictionary()
_SESSION_WRITER_LOCKS_GUARD = threading.Lock()


class _SessionWriterLock:
    """Process- and thread-safe writer lock for a session store root."""

    def __init__(self, root):
        self.root = root
        self.sessions_dir = root / "sessions"
        self.thread = threading.RLock()
        self.depth = 0
        self.connection = None

    @contextmanager
    def acquire(self, *, timeout=10.0):
        self.thread.acquire()
        entered = False
        try:
            if self.depth == 0:
                if self.sessions_dir.is_symlink():
                    raise KitError("session storage directory cannot be redirected")
                resolved_dir = self.sessions_dir.resolve()
                if not resolved_dir.is_relative_to(self.root):
                    raise KitError("session storage path escapes data root")
                self.sessions_dir.mkdir(parents=True, exist_ok=True)
                database = self.sessions_dir / ".adeptory-session-writer.sqlite"
                if database.is_symlink() or database.resolve() != database:
                    raise KitError("session store writer lock cannot be redirected")
                try:
                    connection = sqlite3.connect(database, timeout=timeout)
                    try:
                        connection.execute("BEGIN IMMEDIATE")
                    except BaseException:
                        connection.close()
                        raise
                except sqlite3.Error as exc:
                    name = getattr(exc, "sqlite_errorname", "")
                    if (name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
                            or str(exc) in ("database is locked", "database table is locked")):
                        raise KitError("another writer holds the session store; retry after it finishes") from exc
                    raise KitError("cannot acquire session store writer lock; check "
                                   ".adeptory-session-writer.sqlite and store permissions") from exc
                self.connection = connection
            self.depth += 1
            entered = True
            yield
        finally:
            if entered:
                self.depth -= 1
                if self.depth == 0 and self.connection is not None:
                    self.connection.close()
                    self.connection = None
            self.thread.release()


def _session_writer_lock(root):
    with _SESSION_WRITER_LOCKS_GUARD:
        lock = _SESSION_WRITER_LOCKS.get(root)
        if lock is None:
            lock = _SessionWriterLock(root)
            _SESSION_WRITER_LOCKS[root] = lock
        return lock


class SessionStore:
    """Persist mounted session state under <root>/sessions/ with atomic JSON writes."""

    def __init__(self, root, *, readonly=False, lock_timeout=10.0):
        self.root = Path(root).resolve()
        self.sessions_dir = self.root / "sessions"
        self.readonly = bool(readonly)
        self.lock_timeout = float(lock_timeout)
        self._lock = threading.RLock()
        self._process_lock = _session_writer_lock(self.root)

    @contextmanager
    def _writer_lock(self):
        if self.readonly:
            raise KitError("session store is open in read-only mode")
        with self._process_lock.acquire(timeout=self.lock_timeout):
            yield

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
        encoded = (json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        fd, temporary = tempfile.mkstemp(prefix=".adeptory-session-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            for attempt in range(6):
                try:
                    os.replace(temporary, path)
                    return encoded
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _read_path_bytes(path):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise KitError(f"cannot load session state: {exc}") from exc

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
            return self._read_path_bytes(path)

    def load_if_changed(self, session_id, last_raw):
        raw = self.read_bytes(session_id)
        if raw == last_raw:
            return False, last_raw, None
        return True, raw, self._decode(raw)

    def load(self, session_id):
        return self._decode(self.read_bytes(session_id))

    def _write_state_locked(self, session_id, path, persisted):
        if not persisted:
            if path.exists():
                path.unlink()
            return None, {}
        payload = {
            "schema_version": SESSION_SCHEMA_VERSION,
            "session_id": session_id,
            **persisted,
        }
        raw = self._atomic_write(path, payload)
        return raw, persisted

    def save(self, session_id, state):
        if self.readonly:
            raise KitError("session store is open in read-only mode")
        if not isinstance(state, dict):
            raise KitError("session state must be an object")
        path = self._path(session_id)
        persisted = {key: deepcopy(state[key]) for key in PERSISTED_SESSION_FIELDS if key in state}
        with self._lock:
            with self._writer_lock():
                _raw, written = self._write_state_locked(session_id, path, persisted)
                return written

    def save_if_matching(self, session_id, expected_kit_id, expected_subject, state):
        """Compare persisted mount and atomically save under one cross-process lock.

        Returns ``(saved, raw_bytes, persisted_dict)``. When the persisted
        ``(kit_id, subject)`` does not match ``(expected_kit_id, expected_subject)``,
        no write occurs and ``(False, current_raw, current_persisted)`` is returned.
        """
        if self.readonly:
            raise KitError("session store is open in read-only mode")
        if not isinstance(state, dict):
            raise KitError("session state must be an object")
        path = self._path(session_id)
        persisted = {key: deepcopy(state[key]) for key in PERSISTED_SESSION_FIELDS if key in state}
        with self._lock:
            with self._writer_lock():
                current_raw = self._read_path_bytes(path)
                current = self._decode(current_raw)
                if (current.get("kit_id"), current.get("subject")) != (expected_kit_id, expected_subject):
                    return False, current_raw, current
                written_raw, written = self._write_state_locked(session_id, path, persisted)
                return True, written_raw, written

    def delete(self, session_id):
        if self.readonly:
            raise KitError("session store is open in read-only mode")
        path = self._path(session_id)
        with self._lock:
            with self._writer_lock():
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
