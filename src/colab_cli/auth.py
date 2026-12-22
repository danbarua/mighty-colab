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

import enum
import json
import logging
from importlib import resources
import os
import warnings
from typing import Optional

import google.auth
import typer
from google.auth.transport import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from colab_cli.private_files import (
    ensure_private_dir,
    open_private_for_write,
    restrict_file_mode,
)

logger = logging.getLogger(__name__)


class AuthenticationError(RuntimeError):
    """Raised when credential resolution fails for a reason the user can
    fix (no valid ADC credentials found, refresh failed, ...).

    Deliberately a plain ``Exception`` subclass, not `SystemExit`/the
    builtin `exit()` this replaced -- callers (including `--json`'s
    top-level catch-all in `cli.py` and `State.sync_sessions`'s
    best-effort probe) need to catch it with ordinary `except` clauses.

    `envelope_reason`/`envelope_hint` are read by `cli.py`'s catch-all to
    populate a `--json` error envelope's `reason`/`hint` fields without an
    isinstance ladder there -- any exception can carry them, not just this
    class, but declaring them here as typed attributes (rather than
    monkey-patching them onto builtin exception instances) keeps type
    checking honest.
    """

    envelope_reason: str = "auth_adc_missing"
    envelope_hint: Optional[str] = None


class AuthConfigNotFoundError(FileNotFoundError):
    """No OAuth client config at the given path, and no bundled fallback."""

    envelope_reason: str = "auth_config_not_found"
    envelope_hint: Optional[str] = (
        "Provide a valid path via -c/--client-oauth-config, or omit it to use "
        "the bundled default."
    )


class AuthConfigInvalidError(ValueError):
    """The OAuth client config file exists but isn't valid JSON."""

    envelope_reason: str = "auth_config_invalid"
    envelope_hint: Optional[str] = None


class AuthProvider(str, enum.Enum):
    """Authentication strategy for talking to the Colab backend.

    Values are the lowercase strings accepted by the global ``--auth`` flag.
    """

    OAUTH2 = "oauth2"
    ADC = "adc"


# Standard Scopes for Colab and Drive (Public Auth)
PUBLIC_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]


TOKEN_CONFIG_PATH = os.path.expanduser("~/.config/colab-cli/token.json")

# Remote copy-paste OAuth flow.
#
# We deliberately do NOT use a localhost redirect (`run_local_server`) or the
# out-of-band (OOB) redirect `urn:ietf:wg:oauth:2.0:oob`. OOB was blocked by
# Google in 2022 ("The out-of-band (OOB) flow has been blocked in order to
# keep users secure") and a localhost server is environment-dependent (fails
# on headless/remote/container hosts, requires an auto-openable browser, etc.).
#
# Instead we use the same mechanism `gcloud auth application-default login`
# uses: a real registered HTTPS landing page that displays the authorization
# code for the user to copy & paste, combined with the `token_usage=remote`
# consent parameter. This works identically in local and remote environments.
#
# The landing page below is registered to Google's cloud-SDK OAuth client
# (`764086051850-...`), which is also the client shipped in
# `colab_cli/oauth_config.json`; reusing another client id with this redirect
# yields `redirect_uri_mismatch`.
REMOTE_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"


def _run_remote_flow(client_config: dict) -> Credentials:
    """Run the remote copy-paste OAuth2 flow.

    Prints an authorization URL, waits for the user to sign in and paste back
    the authorization code shown on Google's landing page, then exchanges the
    code for credentials. See ``REMOTE_REDIRECT_URI`` for why this is preferred
    over a localhost server or the blocked OOB flow.
    """
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    auth_url, _ = flow.authorization_url(prompt="consent", token_usage="remote")

    typer.echo("\nTo authorize colab-cli, visit this URL in any browser:\n", err=True)
    typer.echo("  " + auth_url + "\n", err=True)
    typer.echo("After approving, Google will display an authorization code.", err=True)
    code = input("Enter the authorization code: ").strip()

    flow.fetch_token(code=code)
    return flow.credentials


def _get_google_auth_credentials(config_path: str) -> Credentials:
    """
    Retrieves credentials using standard public OAuth2 flow.
    """
    client_config = None
    if os.path.exists(config_path):
        with open(config_path, "r") as f:
            try:
                client_config = json.load(f)
            except json.JSONDecodeError as e:
                err = AuthConfigInvalidError(
                    f"Client OAuth config at {config_path} is not valid JSON: {e}"
                )
                err.envelope_hint = (
                    "Fix the file's JSON syntax, or provide a different path via "
                    "-c/--client-oauth-config."
                )
                raise err from e
    else:
        # Last resort: try inlined config
        try:
            config_resource = resources.files("colab_cli").joinpath("oauth_config.json")
            if config_resource.is_file():
                client_config = json.loads(config_resource.read_text())
        except Exception as e:
            logger.debug(f"Failed to load inlined config: {e}")

    if not client_config:
        raise AuthConfigNotFoundError(
            f"Client OAuth config not found at {config_path} and no inlined config available. "
            "Please provide a valid path via -c/--client-oauth-config."
        )

    creds = None

    # token.json holds the refresh token and client secret: keep its
    # directory at 0700 and the file at 0600. An existing file is restricted
    # here, on every load, because it is rewritten only when the token is
    # refreshed or a new sign-in runs.
    ensure_private_dir(os.path.dirname(TOKEN_CONFIG_PATH))
    restrict_file_mode(TOKEN_CONFIG_PATH)

    if os.path.exists(TOKEN_CONFIG_PATH):
        try:
            creds = Credentials.from_authorized_user_file(
                TOKEN_CONFIG_PATH, PUBLIC_SCOPES
            )
        except Exception as e:
            logger.warning(f"Failed to load token from {TOKEN_CONFIG_PATH}: {e}")

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:
                logger.warning(f"Failed to refresh token: {e}")
                creds = None

        if not creds:
            creds = _run_remote_flow(client_config)

        # Save the credentials for the next run
        try:
            with open_private_for_write(TOKEN_CONFIG_PATH) as token_file:
                token_file.write(creds.to_json())
        except Exception as e:
            logger.error(f"Failed to save token to {TOKEN_CONFIG_PATH}: {e}")

    return creds


def _get_adc_credentials() -> Credentials:
    """Retrieves credentials using Google Application Default Credentials.

    Honors the standard ADC discovery chain (``GOOGLE_APPLICATION_CREDENTIALS``,
    ``gcloud auth application-default login``, GCE/GKE metadata server, etc.).

    The RuntimeService at colab.pa.googleapis.com requires the
    `colaboratory` scope (otherwise keep-alive returns 403 SCOPE_NOT_PERMITTED).
    Most ADC credential types (service accounts, GCE/GKE, impersonated)
    support `with_scopes`; user credentials minted by
    `gcloud auth application-default login` do not. For the latter, the user
    must re-run `gcloud auth application-default login` with
    `--scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory`
    (`openid` and `cloud-platform` are required by `gcloud` itself; `userinfo.email`
    is required by the session backend; `colaboratory` is required by this RPC).
    """
    # `google.auth._default` emits a UserWarning when ADC user credentials
    # don't have a quota project pinned ("Your application has authenticated
    # using end user credentials from Google Cloud SDK without a quota
    # project. You might receive a 'quota exceeded' or 'API not enabled'
    # error.").
    #
    # That heuristic does not apply to this CLI: every call we make to
    # `colab.pa.googleapis.com` carries `X-Goog-User-Project: 1014160490159`
    # (Colab's project id) — see AGENTS.md item 18 — so the user's
    # quota-project setting is irrelevant. The warning shows up on every
    # single `colab` invocation under ADC, which is pure noise. Filter it,
    # but keep the scope as tight as possible: only this exact message,
    # only during this one call.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"Your application has authenticated using end user credentials.*",
            category=UserWarning,
        )
        creds, _ = google.auth.default(scopes=list(PUBLIC_SCOPES))

    if not creds.valid:
        from google.auth import compute_engine

        if isinstance(creds, compute_engine.Credentials):
            creds = None
        else:
            logger.warning("Failed to obtain valid ADC credentials.")
            try:
                logger.warning("Trying to refresh ADC credentials")
                creds.refresh(Request())
            except Exception as e:
                logger.warning(f"Failed to refresh token: {e}")
                creds = None

    if not creds:
        gcloud_cmd = (
            "gcloud auth application-default login "
            "--scopes=openid,"
            "https://www.googleapis.com/auth/cloud-platform,"
            "https://www.googleapis.com/auth/userinfo.email,"
            "https://www.googleapis.com/auth/colaboratory"
        )
        err = AuthenticationError(
            f"No valid default credentials found. To authenticate, run:\n\n  {gcloud_cmd}\n"
        )
        err.envelope_hint = f"Run: {gcloud_cmd}"
        raise err

    # Some credential subclasses ignore the `scopes=` kwarg in `default()`
    # (e.g. user creds), so re-apply via `with_scopes` when supported.
    if getattr(creds, "requires_scopes", False):
        try:
            creds = creds.with_scopes(list(PUBLIC_SCOPES))
        except Exception as e:  # NotImplementedError for non-scopable creds.
            logger.debug(f"Could not augment ADC scopes via with_scopes: {e}")
    return creds


def get_credentials(
    config_path: Optional[str] = None,
    provider: AuthProvider = AuthProvider.OAUTH2,
) -> requests.AuthorizedSession:
    """Unified entry point for retrieving an authorized session.

    Args:
      config_path: Path to the OAuth2 client config JSON. Only consulted when
        ``provider`` is ``OAUTH2``.
      provider: Which authentication strategy to use.
    """
    if provider == AuthProvider.OAUTH2:
        if not config_path:
            config_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
        creds = _get_google_auth_credentials(config_path)
    elif provider == AuthProvider.ADC:
        creds = _get_adc_credentials()
    else:
        raise ValueError(f"Unknown auth provider: {provider!r}")

    return requests.AuthorizedSession(creds)
