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

"""`setup_logging`: default level is INFO, DEBUG is opt-in via `--debug`.

Third-party libraries (urllib3, jupyter_kernel_client, websocket) set no
level of their own, so they inherit whatever the root logger is set to --
a DEBUG-by-default root meant every invocation's log (and stderr, under
--logtostderr/--json) filled with their internal chatter."""

import json
import logging
import os
import stat
from unittest.mock import MagicMock

import pytest
import requests

from colab_cli.client import Client, Prod
from colab_cli.common import setup_logging

# Fake sentinels; no test writes a real credential.
ACCESS_TOKEN = "ya29.a0FAKEACCESSTOKENsentinel-value_123"
XSRF = "FAKE-XSRF-sentinel-4f2a"


@pytest.fixture
def _isolated_root_logger():
    """`setup_logging` mutates the real root/urllib3 loggers (level +
    handlers) with no reset mechanism of its own -- save and restore both
    so this test's DEBUG/INFO flips can't leak into other tests."""
    root = logging.getLogger()
    urllib3_logger = logging.getLogger("urllib3")
    saved = (root.level, list(root.handlers), urllib3_logger.level)
    yield
    root.level, root.handlers, urllib3_logger.level = saved


@pytest.fixture
def _isolated_home(tmp_path, monkeypatch, _isolated_root_logger):
    """`setup_logging` writes to `~/.config/colab-cli/colab.log`; point HOME
    at a temporary directory and close the handlers it adds afterwards."""
    monkeypatch.setenv("HOME", str(tmp_path))
    before = set(logging.getLogger().handlers)
    yield tmp_path / ".config" / "colab-cli" / "colab.log"
    for handler in set(logging.getLogger().handlers) - before:
        handler.close()


def test_setup_logging_defaults_to_info(mocker, _isolated_home):
    mocker.patch("colab_cli.common.PrivateRotatingFileHandler")
    setup_logging(log_to_stderr=False)
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("urllib3").level == logging.INFO


def test_setup_logging_debug_true_enables_debug(mocker, _isolated_home):
    mocker.patch("colab_cli.common.PrivateRotatingFileHandler")
    setup_logging(log_to_stderr=False, debug=True)
    assert logging.getLogger().level == logging.DEBUG
    assert logging.getLogger("urllib3").level == logging.DEBUG


def test_setup_logging_caps_log_file_size(mocker, _isolated_home):
    """Every CLI invocation is a fresh process that re-runs setup_logging
    and re-opens the same file -- a plain FileHandler has no cap, so it
    grows forever across the tool's lifetime (observed: colab.log at
    192MB from about a week of normal use). Must use a RotatingFileHandler
    with an actual maxBytes/backupCount, not just any handler."""
    mock_handler_cls = mocker.patch("colab_cli.common.PrivateRotatingFileHandler")
    setup_logging(log_to_stderr=False)

    mock_handler_cls.assert_called_once()
    kwargs = mock_handler_cls.call_args.kwargs
    assert kwargs["maxBytes"] > 0
    assert kwargs["backupCount"] > 0


def _flush():
    for handler in logging.getLogger().handlers:
        handler.flush()


def _debug_logged_assign_get(mock_session):
    """Issue the `assign` XSRF GET through `Client._issue_request`, whose
    DEBUG lines log the prepared request's headers and the response body."""
    prepared = requests.Request(
        "GET",
        "https://colab.research.google.com/tun/m/assign?nbh=abc&variant=GPU&authuser=0",
        headers={"authorization": f"Bearer {ACCESS_TOKEN}", "Accept": "application/json"},
    ).prepare()
    response = MagicMock()
    response.ok = True
    response.request = prepared
    response.status_code = 200
    response.reason = "OK"
    response.headers = {"Content-Type": "application/json"}
    response.text = ")]}'\n" + json.dumps({"acc": "A100", "nbh": "abc", "token": XSRF, "variant": "GPU"})
    mock_session.request.return_value = response
    Client(Prod(), mock_session)._issue_request(
        "https://colab.research.google.com/tun/m/assign?nbh=abc&variant=GPU"
    )


def test_debug_request_logging_writes_no_bearer_token_or_xsrf_token_to_the_log_file(_isolated_home):
    setup_logging(log_to_stderr=False, debug=True)
    _debug_logged_assign_get(MagicMock())
    _flush()

    text = _isolated_home.read_text()
    assert ACCESS_TOKEN not in text
    assert XSRF not in text
    assert "Request Headers:" in text
    assert "'authorization': " in text
    assert '"variant": "GPU"' in text


def test_debug_request_logging_writes_no_bearer_token_to_stderr(_isolated_home, capsys):
    setup_logging(log_to_stderr=True, debug=True)
    _debug_logged_assign_get(MagicMock())
    _flush()

    err = capsys.readouterr().err
    assert ACCESS_TOKEN not in err
    assert XSRF not in err
    assert "Request Headers:" in err


def test_a_logged_exception_traceback_is_redacted(_isolated_home):
    setup_logging(log_to_stderr=False)
    try:
        raise RuntimeError(f"request failed with headers {{'Authorization': 'Bearer {ACCESS_TOKEN}'}}")
    except RuntimeError:
        logging.getLogger("t").exception("tool raised")
    _flush()

    text = _isolated_home.read_text()
    assert ACCESS_TOKEN not in text
    assert "RuntimeError: request failed" in text


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_log_file_is_created_readable_only_by_its_owner(_isolated_home):
    setup_logging(log_to_stderr=False)
    logging.getLogger("t").info("hello")
    _flush()

    assert _mode(_isolated_home) == 0o600


def test_an_existing_group_or_world_readable_log_file_is_restricted_with_a_warning(_isolated_home):
    _isolated_home.parent.mkdir(parents=True)
    _isolated_home.write_text("old line\n")
    os.chmod(_isolated_home, 0o644)

    setup_logging(log_to_stderr=False)
    _flush()

    assert _mode(_isolated_home) == 0o600
    text = _isolated_home.read_text()
    assert "old line" in text
    assert "WARNING" in text and "0o644" in text and "0o600" in text


def test_a_rotated_log_file_is_readable_only_by_its_owner(_isolated_home):
    setup_logging(log_to_stderr=False)
    handler = next(
        h for h in logging.getLogger().handlers if getattr(h, "baseFilename", None) == str(_isolated_home)
    )
    handler.doRollover()
    logging.getLogger("t").info("after rollover")
    _flush()

    assert _mode(_isolated_home) == 0o600
    assert _mode(f"{_isolated_home}.1") == 0o600


def test_a_log_file_whose_mode_cannot_be_changed_is_reported_and_logging_still_starts(
    _isolated_home, mocker
):
    _isolated_home.parent.mkdir(parents=True)
    _isolated_home.write_text("old line\n")
    os.chmod(_isolated_home, 0o644)
    mocker.patch("colab_cli.common.os.chmod", side_effect=PermissionError(1, "Operation not permitted"))

    setup_logging(log_to_stderr=False)
    logging.getLogger("t").info("still logging")
    _flush()

    text = _isolated_home.read_text()
    assert "still logging" in text
    assert "WARNING" in text
    assert str(_isolated_home) in text
    assert "Operation not permitted" in text


def test_the_config_directory_is_created_0700_and_an_existing_0755_one_is_restricted(
    _isolated_home,
):
    config_dir = _isolated_home.parent
    setup_logging(log_to_stderr=False)
    assert stat.S_IMODE(os.stat(config_dir).st_mode) == 0o700

    os.chmod(config_dir, 0o755)
    setup_logging(log_to_stderr=False)
    logging.getLogger("t").info("after restrict")
    _flush()

    assert stat.S_IMODE(os.stat(config_dir).st_mode) == 0o700
    text = _isolated_home.read_text()
    assert f"Changed the mode of {config_dir} from 0o755 to 0o700" in text
