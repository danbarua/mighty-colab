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
"""Owner-only modes for the local config directory and credential files.

| Path | Mode | Why |
|---|---|---|
| `~/.config/colab-cli/` | 0700 | Holds credentials, history (executed code and `--env` values) and logs. |
| `token.json` | 0600 | OAuth refresh token, access token and client secret. |
| `sessions.json` | 0600 | Each session's runtime proxy token. |
| `settings.json` | 0600 | Written by the same store class as `sessions.json`. |

A directory or file that already exists with group or other access is
changed to the owner-only mode, and a WARNING names the path and the old
mode. A mode that cannot be read or changed produces a WARNING and does not
stop the command. Nothing is checked on platforms other than POSIX, where
these modes have no meaning.
"""

import logging
import os
import stat
from typing import IO, Optional

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
DEFAULT_CONFIG_DIR = "~/.config/colab-cli"

_logger = logging.getLogger(__name__)


def default_config_dir() -> str:
    return os.path.expanduser(DEFAULT_CONFIG_DIR)


def restrict_mode_message(path: str, mode: int, reason: str) -> Optional[str]:
    """Set `mode` on `path` if group or other users have any access.

    Returns a WARNING message when the mode was changed or could not be read
    or changed, and None when `path` does not exist or already has no group
    or other access. Callers that run before logging is configured (such as
    `common.setup_logging`) log the message themselves.
    """
    if os.name != "posix":
        return None
    try:
        current = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"Could not read the mode of {path}: {type(e).__name__}: {e}"
    if not current & 0o077:
        return None
    try:
        os.chmod(path, mode)
    except OSError as e:
        return (
            f"Could not change the mode of {path} from {oct(current)} to "
            f"{oct(mode)}: {type(e).__name__}: {e}"
        )
    return f"Changed the mode of {path} from {oct(current)} to {oct(mode)}: {reason}"


def _warn(message: Optional[str]) -> None:
    if message:
        _logger.warning("%s", message)


def ensure_private_dir(path: str) -> None:
    """Create `path` with mode 0700, or restrict an existing `path` to 0700.

    Missing parent directories are created with the default mode, and the
    mode of an existing parent directory is not changed.
    """
    os.makedirs(path, mode=PRIVATE_DIR_MODE, exist_ok=True)
    _warn(
        restrict_mode_message(
            path, PRIVATE_DIR_MODE, "the directory holds credentials and logs"
        )
    )


def restrict_file_mode(path: str) -> None:
    """Restrict an existing credential file to mode 0600."""
    _warn(restrict_mode_message(path, PRIVATE_FILE_MODE, "the file holds credentials"))


def open_private(path: str, flags: int, mode: str) -> IO:
    """Open `path` with `os.open` flags, creating it with mode 0600.

    An existing file with group or other access is restricted to 0600, with a
    WARNING, before the file object is returned.
    """
    restrict_file_mode(path)
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    return os.fdopen(fd, mode)


def open_private_for_write(path: str) -> IO:
    """Open `path` for writing from the start, as `open(path, "w")` does."""
    return open_private(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, "w")
