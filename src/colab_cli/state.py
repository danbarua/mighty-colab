# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import contextlib
import json
import logging
import os
from datetime import datetime
from typing import Dict, Optional, Tuple, Iterator, IO

import filelock
from pydantic import BaseModel

from colab_cli.private_files import (
    default_config_dir,
    ensure_private_dir,
    open_private,
    restrict_file_mode,
)


class SessionState(BaseModel):
    name: str
    token: str
    url: str
    endpoint: str
    variant: str = "DEFAULT"
    accelerator: str = "NONE"
    machine_shape: str = "STANDARD"
    kernel_id: Optional[str] = None
    session_id: Optional[str] = None
    last_execution: Optional[Tuple[str, Optional[str], str]] = None
    running: Optional[str] = None
    keep_alive_pid: Optional[int] = None
    # ISO8601 UTC timestamp of the last successful keep-alive ping (the
    # synchronous pre-flight one, or a later tick of the daemon loop in
    # session.py's keep_alive()). None until the first one succeeds --
    # deliberately not an estimated "time until idle timeout": nothing in
    # this codebase has ever measured Colab's actual idle-reap threshold,
    # so this field only ever reports what's actually been observed.
    last_keep_alive_ping: Optional[str] = None
    # Reset to zero after every successful ping; incremented for every
    # consecutive HTTP/auth/network failure, regardless of status code.
    keep_alive_consecutive_failures: int = 0
    # True when the session was created with `--no-keepalive`: no daemon was
    # started, and `job status` does not respawn a daemon for the session.
    keep_alive_disabled: bool = False
    exec_pid: Optional[int] = None
    exec_log_path: Optional[str] = None
    # `new`/`run --allocator api`: the Colab API runtime name
    # (`runtimes/mc-<id>`). None for a tunnel allocation.
    api_runtime: Optional[str] = None

    @property
    def is_pending_api_runtime(self) -> bool:
        """A record written before a Colab API create request: it names the
        runtime but has no tunnel endpoint yet."""
        return bool(self.api_runtime) and not self.endpoint


_logger = logging.getLogger(__name__)

# sessions.json key prefix of a pending API runtime record. The record is a
# SessionState with `api_runtime` set and empty `token`, `url` and `endpoint`,
# so a CLI version without this field still loads the file. A separate key
# keeps a pending `new -s foo` from replacing the record of a live `foo`.
# A record is pending only when its key has this prefix and its contents are
# pending (`SessionState.is_pending_api_runtime`); a record with an endpoint
# under such a key is a session whose name has the prefix. `new`, `run` and
# `adopt` refuse session names with the prefix (`is_reserved_session_name`).
PENDING_API_RUNTIME_PREFIX = "pending-api-runtime:"


def is_reserved_session_name(name: str) -> bool:
    """Whether `name` would share a sessions.json key with a pending API
    runtime record."""
    return name.startswith(PENDING_API_RUNTIME_PREFIX)


def _pending_key(name: str) -> str:
    return PENDING_API_RUNTIME_PREFIX + name


def _is_pending_entry(key: str, record: SessionState) -> bool:
    return key.startswith(PENDING_API_RUNTIME_PREFIX) and record.is_pending_api_runtime


class PendingApiRuntimeExists(Exception):
    """The sessions.json key of session `name`'s pending API runtime record
    is taken, so no runtime is created for `name`.

    When the key holds a pending record, `api_runtime` is its runtime, which
    may still exist; the record is not replaced, so `stop -s <name>` can
    still delete that runtime. When the key holds a session whose name has
    the reserved prefix, `api_runtime` is None.
    """

    def __init__(self, name: str, existing: SessionState):
        self.name = name
        self.api_runtime = existing.api_runtime if existing.is_pending_api_runtime else None
        if self.api_runtime is not None:
            message = (
                f"session '{name}' already has a pending API runtime record for "
                f"{self.api_runtime}, which may still exist and be billing; "
                f"`stop -s {name}` deletes it"
            )
        else:
            message = (
                f"the sessions.json key {_pending_key(name)!r} of session '{name}' "
                f"is used by the session '{existing.name}'; stop that session "
                f"or choose another name"
            )
        super().__init__(message)


class Settings(BaseModel):
    update_url: str = "https://pypi.org/pypi/mighty-colab/json"
    last_check: Optional[datetime] = None
    enable_update_check: bool = True
    # Highest version seen on the update source; cached for the banner.
    latest_version: Optional[str] = None
    # Google Cloud project sent as x-goog-user-project to the Colab API
    # (`job apply --allocator api`). GOOGLE_CLOUD_QUOTA_PROJECT overrides it.
    quota_project: Optional[str] = None


class _LockedFileStore:
    def __init__(self, path: str):
        self.path = path
        self.lock_path = "%s.lock" % self.path
        # ReadWriteLock gives us shared (concurrent) readers and exclusive
        # writers -- the cross-platform equivalent of fcntl LOCK_SH/LOCK_EX.
        # is_singleton=False keeps each store's lock independent: with the
        # default (True), two StateStore instances for the same path in one
        # process are merged into a single reentrant lock, whose reentrancy
        # guard then raises RuntimeError when two threads contend for the write
        # lock. We want them to actually serialize via the underlying file lock.
        # ReadWriteLock opens its SQLite lock file when it is constructed, so
        # the directory must exist first.
        self._ensure_dir()
        self._rwlock = filelock.ReadWriteLock(self.lock_path, is_singleton=False)

    def _ensure_dir(self):
        # The default config directory holds credentials, so it is kept at
        # 0700. A store placed elsewhere with --config gets a 0600 file, but
        # the mode of the directory the user chose is not changed.
        directory = os.path.dirname(self.path)
        if os.path.abspath(directory) == os.path.abspath(default_config_dir()):
            ensure_private_dir(directory)
        else:
            os.makedirs(directory, exist_ok=True)
        restrict_file_mode(self.path)

    def _write_data(self, f: IO, data: str):
        f.seek(0)
        f.truncate()
        f.write(data)
        f.flush()
        os.fsync(f.fileno())

    @contextlib.contextmanager
    def _lock_shared(self) -> Iterator[Optional[IO]]:
        if not os.path.exists(self.path):
            yield None
            return
        with self._rwlock.read_lock():
            with open(self.path, "r") as f:
                yield f

    @contextlib.contextmanager
    def _lock_exclusive(self) -> Iterator[IO]:
        with self._rwlock.write_lock():
            with open_private(
                self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, "a+"
            ) as f:
                yield f


class SettingsStore(_LockedFileStore):
    def __init__(self, path: Optional[str] = None):
        if not path:
            path = os.path.expanduser("~/.config/colab-cli/settings.json")
        super().__init__(path)

    def load(self) -> Settings:
        with self._lock_shared() as f:
            if f is None:
                return Settings()
            try:
                content = f.read()
                if not content or content.isspace():
                    return Settings()
                data = json.loads(content)
                return Settings.model_validate(data)
            except Exception:
                return Settings()

    def save(self, settings: Settings):
        with self._lock_exclusive() as f:
            self._write_data(f, settings.model_dump_json(indent=2))


class StateStore(_LockedFileStore):
    def __init__(self, path: Optional[str] = None):
        if not path:
            path = os.path.expanduser("~/.config/colab-cli/sessions.json")
        super().__init__(path)

    def _load_raw(self, f) -> Dict[str, SessionState]:
        try:
            f.seek(0)
            content = f.read()
            if not content or content.isspace():
                return {}
            data = json.loads(content)
            return {k: SessionState(**v) for k, v in data.items()}
        except Exception:
            return {}

    def _save_raw(self, f, sessions: Dict[str, SessionState]):
        content = json.dumps({k: v.model_dump() for k, v in sessions.items()}, indent=2)
        self._write_data(f, content)

    def add(self, state: SessionState):
        """Write the session record `state`.

        When the session has an endpoint and an `api_runtime`, and `state.name`
        has a pending API runtime record for the same runtime, the same write
        removes that pending record: the session record now tracks the
        runtime. A pending record for a different runtime is kept.
        """
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            sessions[state.name] = state
            key = _pending_key(state.name)
            pending = sessions.get(key)
            if (
                state.endpoint
                and state.api_runtime
                and pending is not None
                and _is_pending_entry(key, pending)
                and pending.api_runtime == state.api_runtime
            ):
                del sessions[key]
            self._save_raw(f, sessions)

    def get(self, name: str) -> Optional[SessionState]:
        """A session record by name. Pending API runtime records are not
        sessions and are never returned; see `get_pending_api_runtime`."""
        with self._lock_shared() as f:
            if f is None:
                return None
            sessions = self._load_raw(f)
            found = sessions.get(name)
            if found is None or _is_pending_entry(name, found):
                return None
            return found

    def remove(self, name: str):
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            if name in sessions:
                del sessions[name]
                self._save_raw(f, sessions)

    def list(self) -> Dict[str, SessionState]:
        """Session records by name, without pending API runtime records."""
        with self._lock_shared() as f:
            if f is None:
                return {}
            return {k: v for k, v in self._load_raw(f).items() if not _is_pending_entry(k, v)}

    def add_pending_api_runtime(self, name: str, record: SessionState) -> None:
        """Record an API runtime for session `name` before its create request.
        Raises PendingApiRuntimeExists when the record's key is taken, by a
        pending record or by a session whose name has the reserved prefix."""
        if not record.is_pending_api_runtime:
            raise ValueError("a pending API runtime record needs api_runtime and no endpoint")
        key = _pending_key(name)
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            if key in sessions:
                raise PendingApiRuntimeExists(name, sessions[key])
            sessions[key] = record
            self._save_raw(f, sessions)

    def get_pending_api_runtime(self, name: str) -> Optional[SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return None
            key = _pending_key(name)
            found = self._load_raw(f).get(key)
            if found is None or not _is_pending_entry(key, found):
                return None
            return found

    def remove_pending_api_runtime(self, name: str, api_runtime: str) -> bool:
        """Remove session `name`'s pending API runtime record if it still
        names `api_runtime`. Returns whether the record was removed.

        A record that names another runtime was written after the caller read
        it, for example by a later `new -s <name> --allocator api`, and is
        kept, with a WARNING.
        """
        key = _pending_key(name)
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            found = sessions.get(key)
            if found is None or not _is_pending_entry(key, found):
                return False
            if found.api_runtime != api_runtime:
                _logger.warning(
                    "kept the pending API runtime record of session %r: it names %s, not %s",
                    name, found.api_runtime, api_runtime,
                )
                return False
            del sessions[key]
            self._save_raw(f, sessions)
            return True

    def list_pending_api_runtimes(self) -> Dict[str, SessionState]:
        """Pending API runtime records by session name."""
        with self._lock_shared() as f:
            if f is None:
                return {}
            return {
                k[len(PENDING_API_RUNTIME_PREFIX):]: v
                for k, v in self._load_raw(f).items()
                if _is_pending_entry(k, v)
            }
