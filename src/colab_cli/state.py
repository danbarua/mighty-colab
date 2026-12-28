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
import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime
from enum import Enum
from typing import Dict, Optional, Tuple, Iterator, IO

import filelock
from pydantic import BaseModel, ValidationError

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


class RecordRemoval(str, Enum):
    """The outcome of removing a sessions.json record that the caller read
    earlier."""

    REMOVED = "removed"
    # No such record: another command removed it after the caller read it.
    ABSENT = "absent"
    # The record changed after the caller read it, and was kept.
    REPLACED = "replaced"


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


def _fsync_directory(directory: str) -> None:
    """Flush a rename in `directory` to disk, so the new store contents
    survive a power loss. POSIX only: Windows cannot open a directory for
    fsync. A failure is logged as a WARNING and not raised, because the new
    contents are already in place."""
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        _logger.warning("could not fsync directory %s after a rename in it: %s", directory, error)


def _describe_parse_error(error: Exception) -> str:
    """A description of why a store file could not be parsed. A pydantic
    error is reduced to the field locations, because its message includes
    the field values, which can be proxy tokens."""
    if isinstance(error, json.JSONDecodeError):
        return f"JSONDecodeError: {error.msg} at line {error.lineno} column {error.colno}"
    if isinstance(error, ValidationError):
        fields = ", ".join(".".join(str(part) for part in e["loc"]) for e in error.errors())
        return f"ValidationError in the fields {fields}"
    return f"{type(error).__name__}: {error}"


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
        """Replace the store file's contents with `data` in one rename.

        `data` is written to a temporary file in the store file's directory,
        created with mode 0600, then flushed and fsynced. `os.replace` then
        renames it over the store file. A failure before the rename, such as
        a full disk, keeps the previous contents and deletes the temporary
        file. A reader therefore sees either the previous contents or `data`,
        never a partial file.

        `f`, the handle opened by `_lock_exclusive`, is closed before the
        rename, because Windows cannot replace an open file. The caller must
        not use `f` afterwards. A symlinked store file keeps its symlink: the
        rename replaces the file that the symlink points to.
        """
        target = os.path.realpath(self.path)
        directory = os.path.dirname(target)
        fd, temp_path = tempfile.mkstemp(
            dir=directory, prefix=f".{os.path.basename(target)}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            f.close()
            os.replace(temp_path, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
            raise
        _fsync_directory(directory)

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
        except Exception as error:
            _logger.warning(
                "could not parse %s (%s); it is read as having no records, and "
                "the next write replaces it",
                self.path, _describe_parse_error(error),
            )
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

    def remove(self, name: str, *, endpoint: Optional[str] = None) -> RecordRemoval:
        """Remove the session record `name`. A pending API runtime record is
        never removed here; see `remove_pending_api_runtime`.

        With `endpoint`, the record is removed only if it still has that
        endpoint. A record with another endpoint was written after the caller
        read it, for example by a `new -s <name>` that finished while `stop`
        released the previous VM, and is kept, with a WARNING.
        """
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            found = sessions.get(name)
            if found is None or _is_pending_entry(name, found):
                return RecordRemoval.ABSENT
            if endpoint is not None and found.endpoint != endpoint:
                _logger.warning(
                    "kept the session record %r: it has endpoint %s, not %s",
                    name, found.endpoint, endpoint,
                )
                return RecordRemoval.REPLACED
            del sessions[name]
            self._save_raw(f, sessions)
            return RecordRemoval.REMOVED

    def session_and_pending(
        self, name: str
    ) -> Tuple[Optional[SessionState], Optional[SessionState]]:
        """Session `name`'s session record and pending API runtime record,
        from one read of the file. Either is None when absent.

        Separate `get` and `get_pending_api_runtime` calls read the file
        twice. The write in `add` that replaces the pending record with the
        session record can then fall between the reads, and both return None.
        """
        with self._lock_shared() as f:
            if f is None:
                return None, None
            sessions = self._load_raw(f)
        key = _pending_key(name)
        session = sessions.get(name)
        pending = sessions.get(key)
        return (
            None if session is None or _is_pending_entry(name, session) else session,
            pending if pending is not None and _is_pending_entry(key, pending) else None,
        )

    def api_allocation_lock(self, name: str) -> filelock.FileLock:
        """The lock for allocating session `name` through the Colab API.

        `new` and `run` with `--allocator api` hold the lock from before the
        pending API runtime record is written until the session record is
        written or the allocation has failed. `stop -s <name>` takes the lock
        before it reads the records, so it does not delete a runtime whose
        create request is still in progress.

        The lock file is in the `api-allocation-locks` directory next to the
        file that the store path resolves to. A symlinked store file and its
        target therefore give the same lock file. The lock file's name is the
        SHA-256 of the resolved store path and the session name, so two store
        files in one directory have separate locks, and every session name
        gives a valid file name. The operating system releases the lock when
        the holding process exits.
        """
        store_file = os.path.realpath(self.path)
        digest = hashlib.sha256(f"{store_file}\0{name}".encode("utf-8")).hexdigest()
        path = os.path.join(os.path.dirname(store_file), "api-allocation-locks", f"{digest}.lock")
        return filelock.FileLock(path, is_singleton=False)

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

    def remove_pending_api_runtime(self, name: str, api_runtime: str) -> RecordRemoval:
        """Remove session `name`'s pending API runtime record if it still
        names `api_runtime`.

        A record that names another runtime was written after the caller read
        it, for example by a later `new -s <name> --allocator api`, and is
        kept, with a WARNING. No record (ABSENT) means another command
        removed it, or `add` replaced it with the session record.
        """
        key = _pending_key(name)
        with self._lock_exclusive() as f:
            sessions = self._load_raw(f)
            found = sessions.get(key)
            if found is None or not _is_pending_entry(key, found):
                return RecordRemoval.ABSENT
            if found.api_runtime != api_runtime:
                _logger.warning(
                    "kept the pending API runtime record of session %r: it names %s, not %s",
                    name, found.api_runtime, api_runtime,
                )
                return RecordRemoval.REPLACED
            del sessions[key]
            self._save_raw(f, sessions)
            return RecordRemoval.REMOVED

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
