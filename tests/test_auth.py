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

import logging
import os
import stat
from unittest.mock import MagicMock, mock_open, patch

import pytest

from colab_cli.auth import (
    REMOTE_REDIRECT_URI,
    TOKEN_CONFIG_PATH,
    AuthConfigInvalidError,
    AuthConfigNotFoundError,
    AuthProvider,
    get_credentials,
)


@pytest.fixture
def mock_deps(mocker):
    m_exists = mocker.patch("os.path.exists")
    m_makedirs = mocker.patch("os.makedirs")
    m_creds_cls = mocker.patch("colab_cli.auth.Credentials")
    m_flow_cls = mocker.patch("colab_cli.auth.InstalledAppFlow")
    m_request = mocker.patch("colab_cli.auth.Request")
    m_session = mocker.patch("colab_cli.auth.requests.AuthorizedSession")
    m_resources = mocker.patch("colab_cli.auth.resources")

    # By default, pretend oauth config doesn't exist anywhere
    m_exists.return_value = False
    m_resources.files.return_value.joinpath.return_value.is_file.return_value = False

    return {
        "exists": m_exists,
        "makedirs": m_makedirs,
        "creds_cls": m_creds_cls,
        "flow_cls": m_flow_cls,
        "request": m_request,
        "session": m_session,
        "resources": m_resources,
    }


def test_get_credentials_no_config(mock_deps):
    with pytest.raises(
        FileNotFoundError,
        match="Client OAuth config not found.*and no inlined config available",
    ):
        get_credentials("missing_config.json", provider=AuthProvider.OAUTH2)


def test_get_credentials_no_config_carries_envelope_metadata(mock_deps):
    """`common.py`'s `client` property / `cli.py`'s top-level catch-all read
    `envelope_reason`/`envelope_hint` off the exception to build a --json
    error envelope without an isinstance ladder -- this is the contract
    they rely on."""
    try:
        get_credentials("missing_config.json", provider=AuthProvider.OAUTH2)
        assert False, "expected AuthConfigNotFoundError"
    except AuthConfigNotFoundError as e:
        assert e.envelope_reason == "auth_config_not_found"
        assert "-c/--client-oauth-config" in e.envelope_hint


def test_get_credentials_malformed_config(mock_deps):
    """A config file that exists but isn't valid JSON must fail with a
    clean, catchable error -- not an uncaught `json.JSONDecodeError`
    propagating as a bare traceback under `--json`."""
    mock_deps["exists"].side_effect = lambda path: path == "bad_config.json"

    m_open = mock_open(read_data="not valid json{{{")
    with patch("builtins.open", m_open):
        try:
            get_credentials("bad_config.json", provider=AuthProvider.OAUTH2)
            assert False, "expected AuthConfigInvalidError"
        except AuthConfigInvalidError as e:
            assert "bad_config.json" in str(e)
            assert "not valid JSON" in str(e)
            assert e.envelope_reason == "auth_config_invalid"
            assert "-c/--client-oauth-config" in e.envelope_hint


def test_get_credentials_valid_token(mock_deps):
    # Setup token exists
    def exists_side_effect(path):
        return path in ["dummy_config.json", TOKEN_CONFIG_PATH]

    mock_deps["exists"].side_effect = exists_side_effect

    # Valid creds
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_file.return_value = mock_creds

    # Mock open for config
    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["creds_cls"].from_authorized_user_file.assert_called_once()
    mock_deps["session"].assert_called_once_with(mock_creds)
    assert res == mock_deps["session"].return_value


def test_get_credentials_expired_token_refresh(mock_deps, tmp_path, monkeypatch):
    # A real token file, so the test checks what is written and its mode.
    token_path = tmp_path / "colab-cli" / "token.json"
    token_path.parent.mkdir()
    token_path.write_text('{"token":"old"}')
    os.chmod(token_path, 0o644)
    monkeypatch.setattr("colab_cli.auth.TOKEN_CONFIG_PATH", str(token_path))

    def exists_side_effect(path):
        return path in ["dummy_config.json", str(token_path)]

    mock_deps["exists"].side_effect = exists_side_effect

    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.expired = True
    mock_creds.refresh_token = "some_token"
    mock_creds.to_json.return_value = '{"token":"refreshed"}'
    mock_deps["creds_cls"].from_authorized_user_file.return_value = mock_creds

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        res = get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_creds.refresh.assert_called_once()
    assert token_path.read_text() == '{"token":"refreshed"}'
    assert stat.S_IMODE(os.stat(token_path).st_mode) == 0o600
    assert res == mock_deps["session"].return_value


def test_an_existing_0644_token_file_is_restricted_when_it_is_loaded(
    mock_deps, tmp_path, monkeypatch, caplog
):
    token_path = tmp_path / "colab-cli" / "token.json"
    token_path.parent.mkdir()
    token_path.write_text('{"token":"FAKE"}')
    os.chmod(token_path, 0o644)
    monkeypatch.setattr("colab_cli.auth.TOKEN_CONFIG_PATH", str(token_path))
    mock_deps["exists"].side_effect = lambda path: path in [
        "dummy_config.json",
        str(token_path),
    ]
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_file.return_value = mock_creds

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with caplog.at_level(logging.WARNING), patch("builtins.open", m_open):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    assert stat.S_IMODE(os.stat(token_path).st_mode) == 0o600
    assert str(token_path) in caplog.text and "0o644" in caplog.text


def test_get_credentials_no_token(mock_deps, mocker):
    """With no cached token, the remote copy-paste flow runs and exchanges code."""
    mock_deps["exists"].side_effect = lambda path: path == "dummy_config.json"

    mock_flow = MagicMock()
    mock_creds_new = MagicMock()
    mock_creds_new.to_json.return_value = '{"token":"new"}'
    mock_flow.authorization_url.return_value = ("https://auth.example/url", "state")
    mock_flow.credentials = mock_creds_new
    mock_deps["flow_cls"].from_client_config.return_value = mock_flow

    # User pastes the authorization code at the prompt.
    mocker.patch("colab_cli.auth.input", create=True, return_value="pasted-code")

    m_open = mock_open(read_data='{"web":{"client_id":"id"}}')
    with patch("builtins.open", m_open):
        get_credentials("dummy_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["flow_cls"].from_client_config.assert_called_once()
    # No localhost server should ever be started.
    mock_flow.run_local_server.assert_not_called()
    # Remote flow: OOB-free redirect + token_usage=remote consent param.
    assert mock_flow.redirect_uri == REMOTE_REDIRECT_URI
    _, kwargs = mock_flow.authorization_url.call_args
    assert kwargs.get("token_usage") == "remote"
    # The pasted code is exchanged for a token.
    mock_flow.fetch_token.assert_called_once_with(code="pasted-code")


def test_remote_redirect_is_not_oob():
    """Guard against regressing to the dead OOB redirect URI."""
    assert REMOTE_REDIRECT_URI.startswith("https://")
    assert "oob" not in REMOTE_REDIRECT_URI


def test_get_credentials_fallback_config(mock_deps):
    # Setup: config_path doesn't exist, but fallback file does
    mock_deps["exists"].return_value = False
    m_file = mock_deps["resources"].files.return_value.joinpath.return_value
    m_file.is_file.return_value = True
    m_file.read_text.return_value = '{"installed":{"client_id":"fallback_id"}}'

    # Valid creds in token
    mock_deps["exists"].side_effect = lambda path: path == TOKEN_CONFIG_PATH
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_deps["creds_cls"].from_authorized_user_file.return_value = mock_creds

    res = get_credentials("missing_config.json", provider=AuthProvider.OAUTH2)

    mock_deps["resources"].files.assert_called_once_with("colab_cli")
    m_file.is_file.assert_called_once()
    m_file.read_text.assert_called_once()
    mock_deps["creds_cls"].from_authorized_user_file.assert_called_once()
    assert res == mock_deps["session"].return_value
