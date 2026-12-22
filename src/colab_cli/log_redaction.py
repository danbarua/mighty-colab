"""Mask credentials in log output.

`setup_logging` installs `RedactingFormatter` on every handler it adds, so
each record, its arguments and any exception traceback pass through
`redact_log_text` before they reach `colab.log` or stderr. That covers the
CLI's own DEBUG lines (`Client._issue_request` logs request headers and
response bodies) and third-party loggers that inherit the root level under
`--debug` (urllib3 logs request lines; the vendored Jupyter client logs the
kernel websocket URL, whose query carries the runtime proxy token).

Only credential values are replaced, with `REDACTED`; header names, query
parameter names and the other fields of a record stay readable.

The credential forms masked are:

| Form | Example | Matched by |
|---|---|---|
| Header value | `'Authorization': 'Bearer …'`, `'X-Goog-Colab-Token': '…'` | header name, case-insensitive, in a dict repr |
| Bearer credential | `Bearer ya29.…` anywhere | the `Bearer` scheme word |
| Google OAuth access token | `ya29.…` anywhere | its `ya29.` prefix |
| JSON or repr field | `"token": "…"` in a response body | field name, exact |
| Query parameter | `?colab-runtime-proxy-token=…`, `&X-Goog-Signature=…` | parameter name, case-insensitive |
| URL userinfo | `https://user:secret@host` | the `user:password@` part, as in job records |

Control-plane query parameters such as `nbh`, `variant`, `accelerator` and
`authuser` are not credentials and stay, so a DEBUG log still shows which
assignment was requested.
"""

from __future__ import annotations

import logging
import re

from colab_cli.job.runtime_payload import redact

REDACTED = "<redacted>"

# Header names whose values are credentials. Matched case-insensitively.
CREDENTIAL_HEADERS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-goog-colab-token",
    "x-colab-runtime-proxy-token",
    "x-goog-api-key",
)

# JSON or Python-repr field names whose values are credentials. Matched
# exactly, so `tokenExpiresInSeconds` is not a credential field.
CREDENTIAL_FIELDS = (
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
)

# Query parameter names whose values are credentials. Matched
# case-insensitively. Covers the runtime proxy token, OAuth tokens and codes,
# API keys, and the signature and credential parameters of GCS (V2 and V4),
# S3 and Azure SAS signed URLs.
CREDENTIAL_QUERY_PARAMS = (
    "colab-runtime-proxy-token",
    "token",
    "access_token",
    "id_token",
    "refresh_token",
    "code",
    "key",
    "sig",
    "signature",
    "x-goog-signature",
    "x-goog-credential",
    "googleaccessid",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
)


def _alternation(names: tuple[str, ...]) -> str:
    return "|".join(re.escape(name) for name in names)


# `'name': 'value'` or `"name": "value"` (a header dict repr or a JSON field).
_QUOTED_PAIR_TEMPLATE = r"""(?P<head>(?P<q>['"])(?:{names})(?P=q)\s*:\s*(?P<vq>['"]))(?P<value>.*?)(?P=vq)"""
_HEADER_PAIR = re.compile(
    _QUOTED_PAIR_TEMPLATE.format(names=_alternation(CREDENTIAL_HEADERS)), re.IGNORECASE
)
_FIELD_PAIR = re.compile(_QUOTED_PAIR_TEMPLATE.format(names=_alternation(CREDENTIAL_FIELDS)))
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s'\",;]+")
_GOOGLE_ACCESS_TOKEN = re.compile(r"\bya29\.[A-Za-z0-9._~+/-]+")
_QUERY_PARAM = re.compile(
    r"(?i)([?&](?:{names})=)[^&\s'\"#<>]*".format(names=_alternation(CREDENTIAL_QUERY_PARAMS))
)


def _mask_pair(match: re.Match) -> str:
    return f"{match.group('head')}{REDACTED}{match.group('vq')}"


def redact_log_text(text: str) -> str:
    """Return `text` with every credential value replaced by `REDACTED`."""
    text = _HEADER_PAIR.sub(_mask_pair, text)
    text = _FIELD_PAIR.sub(_mask_pair, text)
    text = _BEARER.sub(rf"\1{REDACTED}", text)
    text = _GOOGLE_ACCESS_TOKEN.sub(REDACTED, text)
    text = _QUERY_PARAM.sub(rf"\1{REDACTED}", text)
    return redact._USERINFO.sub(r"\1***@", text)


class RedactingFormatter(logging.Formatter):
    """A `logging.Formatter` whose output has passed through `redact_log_text`.

    Redacting the formatted text, not `record.msg`, also covers `%`-style
    arguments, `exc_info` tracebacks and `stack_info`.
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(super().format(record))
