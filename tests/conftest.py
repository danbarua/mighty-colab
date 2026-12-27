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

import ipaddress
import os
import socket
import tempfile

# Point HOME at a temporary directory before any test module imports
# colab_cli: several paths (for example auth.TOKEN_CONFIG_PATH) are expanded
# from HOME at import time, and the code under test creates, writes and
# changes the mode of files under ~/.config/colab-cli.
_TEST_HOME = tempfile.mkdtemp(prefix="colab-cli-test-home-")
os.environ["HOME"] = _TEST_HOME

import shutil  # noqa: E402

import pytest  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TEST_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def public_job_dns(monkeypatch):
    """Job URL checks resolve hostnames. Tests use fake hosts; keep them public."""

    def fake_getaddrinfo(host, port, *args, **kwargs):
        del args, kwargs
        host = str(host)
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            ipaddress.ip_address(host)
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            return [(family, socket.SOCK_STREAM, 0, "", (host, port or 0))]
        except ValueError:
            pass
        if host in {"localhost", "private.test"}:
            ip = "127.0.0.1" if host == "localhost" else "10.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port or 443))]
        if host == "mixed.test":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", port or 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.1", port or 443)),
            ]
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", port or 443))
        ]

    monkeypatch.setattr("socket.getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        "colab_cli.job.runtime_payload.netpolicy.socket.getaddrinfo",
        fake_getaddrinfo,
    )


@pytest.fixture(autouse=True)
def no_real_log_setup(mocker):
    """The root CLI callback calls `setup_logging`, which writes to the real
    `~/.config/colab-cli/colab.log` and changes the mode of existing log
    files. Tests that invoke the CLI must not touch the user's files;
    `tests/test_setup_logging.py` calls `colab_cli.common.setup_logging`
    directly, with HOME set to a temporary directory."""
    mocker.patch("colab_cli.cli.setup_logging")


@pytest.fixture(autouse=True)
def mock_common_state(mocker, tmp_path):
    # Patch the state singleton in common.py
    mock_state = mocker.patch("colab_cli.common.state")

    # Same auto-vivify hazard as `json_output` below, but with a worse
    # symptom: `config_path` is fed to `Path()`, and a MagicMock satisfies
    # `os.fspath`, so anything deriving a directory from it silently
    # creates a literal `MagicMock/state.config_path/` tree in the repo
    # root -- and one test's leftovers become the next test's input.
    # Pin a real per-test path.
    mock_state.config_path = str(tmp_path / "colab-cli" / "sessions.json")

    # Setup standard mocks for properties
    mock_state.store = MagicMock()
    # A MagicMock method returns a truthy MagicMock, which `stop` and
    # `sessions` would read as a pending API runtime record. Pin the store's
    # real answer for a file with no pending records.
    mock_state.store.get_pending_api_runtime.return_value = None
    mock_state.store.list_pending_api_runtimes.return_value = {}
    # `stop` reads both records with one `session_and_pending` call. Derive
    # it from the `get` and `get_pending_api_runtime` mocks, so a test that
    # sets either one still controls what `stop` reads.
    store = mock_state.store
    store.session_and_pending.side_effect = lambda name: (
        store.get(name),
        store.get_pending_api_runtime(name),
    )
    mock_state.client = MagicMock()
    mock_state.history = MagicMock()

    # Default behavior for sync_sessions
    mock_state.sync_sessions.return_value = ({}, [])

    # `state` is a MagicMock, so an unset `json_output` would auto-vivify as
    # a truthy MagicMock and silently flip every `--json`-gated branch on.
    # Pin the real default here; tests that want `--json` behavior override
    # it explicitly.
    mock_state.json_output = False
    # Same auto-vivify hazard for `no_strip_ansi` -- pin its real default
    # (stripping ANSI) so tests not exercising `--no-strip-ansi` don't
    # silently get raw tracebacks.
    mock_state.no_strip_ansi = False
    # Same hazard for `debug` -- pin it off so no test's uncaught-exception
    # path silently re-raises instead of exercising the --json/plain-text
    # error envelope `_handle_uncaught_exception` builds.
    mock_state.debug = False

    # Global patch for ColabRuntime to prevent network calls
    # We patch it in the modules where it is imported and used
    mocker.patch("colab_cli.commands.session.ColabRuntime")
    # `commands/job.py` imports ColabRuntime *inside* `apply()`, so a patch
    # on that module's namespace would be re-resolved away on every call.
    # Patch the source module: this is the last line of defence stopping a
    # CLI test from provisioning a real VM (it has happened).
    mocker.patch("colab_cli.runtime.ColabRuntime")
    mocker.patch("colab_cli.commands.execution.ColabRuntime")
    mocker.patch("colab_cli.commands.automation.ColabRuntime")
    mocker.patch("colab_cli.commands.run.ColabRuntime")

    return mock_state
