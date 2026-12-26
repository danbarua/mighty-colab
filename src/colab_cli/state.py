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


# sessions.json key prefix of a pending API runtime record. The record is a
# SessionState with `api_runtime` set and empty `token`, `url` and `endpoint`,
# so a CLI version without this field still loads the file. A separate key
# keeps a pending `new -s foo` from replacing the record of a live `foo`.
PENDING_API_RUNTIME_PREFIX = "pending-api-runtime:"


class PendingApiRuntimeExists(Exception):
    """Session `name` already has a pending API runtime record, whose
    runtime `api_runtime` may still exist. The record is not replaced, so
    the runtime it names stays deletable with `stop -s <name>`."""

    def __init__(self, name: str, api_runtime: Optional[str]):
        self.name = name
        self.api_runtime = api_runtime
        super().__init__(
            f"session '{name}' already has a pending API runtime record for "
            f"{api_runtime}, which may still exist and be billing; "
            f"`stop -s {name}` deletes it"
        )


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
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            sessions[state.name] = state
            self._save_raw(f, sessions)

    def get(self, name: str) -> Optional[SessionState]:
        """A session record by name. Pending API runtime records are not
        sessions and are never returned; see `get_pending_api_runtime`."""
        with self._lock_shared() as f:
            if f is None:
                return None
            sessions = self._load_raw(f)
            found = sessions.get(name)
            if found is None or found.is_pending_api_runtime:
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
            return {
                k: v
                for k, v in self._load_raw(f).items()
                if not k.startswith(PENDING_API_RUNTIME_PREFIX) and not v.is_pending_api_runtime
            }

    def add_pending_api_runtime(self, name: str, record: SessionState) -> None:
        """Record an API runtime for session `name` before its create request.
        Raises PendingApiRuntimeExists when `name` already has a pending
        record."""
        if not record.is_pending_api_runtime:
            raise ValueError("a pending API runtime record needs api_runtime and no endpoint")
        key = PENDING_API_RUNTIME_PREFIX + name
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            if key in sessions:
                raise PendingApiRuntimeExists(name, sessions[key].api_runtime)
            sessions[key] = record
            self._save_raw(f, sessions)

    def get_pending_api_runtime(self, name: str) -> Optional[SessionState]:
        with self._lock_shared() as f:
            if f is None:
                return None
            return self._load_raw(f).get(PENDING_API_RUNTIME_PREFIX + name)

    def remove_pending_api_runtime(self, name: str) -> None:
        self.remove(PENDING_API_RUNTIME_PREFIX + name)

    def list_pending_api_runtimes(self) -> Dict[str, SessionState]:
        """Pending API runtime records by session name."""
        with self._lock_shared() as f:
            if f is None:
                return {}
            return {
                k[len(PENDING_API_RUNTIME_PREFIX):]: v
                for k, v in self._load_raw(f).items()
                if k.startswith(PENDING_API_RUNTIME_PREFIX)
            }
