"""`redact_log_text`: credentials are masked in every log record; the
surrounding fields stay readable.

Every value used here is a fake sentinel. No test writes a real credential.
"""

import json

import pytest
from requests.structures import CaseInsensitiveDict

from colab_cli.log_redaction import REDACTED, redact_log_text

ACCESS_TOKEN = "ya29.a0FAKEACCESSTOKENsentinel-value_123"
XSRF = "FAKE-XSRF-sentinel-4f2a"
PROXY = "FAKE-PROXY-sentinel-9c1d"
SIGNATURE = "FAKESIGNATUREsentinel0123456789abcdef"


def test_bearer_token_in_a_request_header_repr_is_masked_and_other_headers_stay():
    headers = CaseInsensitiveDict(
        {
            "User-Agent": "python-requests/2.34.2",
            "authorization": f"Bearer {ACCESS_TOKEN}",
            "Accept": "application/json",
        }
    )
    out = redact_log_text(f"Request Headers: {headers}")

    assert ACCESS_TOKEN not in out
    assert "'authorization': " in out
    assert REDACTED in out
    assert "python-requests/2.34.2" in out
    assert "application/json" in out


@pytest.mark.parametrize(
    "name",
    ["X-Goog-Colab-Token", "x-goog-colab-token", "X-Colab-Runtime-Proxy-Token", "Cookie", "Set-Cookie"],
)
def test_credential_header_values_are_masked_whatever_the_name_case(name):
    out = redact_log_text(f"Request Headers: {{'{name}': '{XSRF}', 'Accept': 'application/json'}}")

    assert XSRF not in out
    assert f"'{name}': '{REDACTED}'" in out
    assert "'Accept': 'application/json'" in out


def test_token_field_in_a_json_response_body_is_masked_and_other_fields_stay():
    body = ")]}'\n" + json.dumps(
        {
            "endpoint": "m-s-abc",
            "runtimeProxyInfo": {"token": PROXY, "tokenExpiresInSeconds": 3600, "url": "https://x.colab.dev"},
        }
    )
    out = redact_log_text(f"Response Body: {body}")

    assert PROXY not in out
    assert f'"token": "{REDACTED}"' in out
    assert '"tokenExpiresInSeconds": 3600' in out
    assert '"endpoint": "m-s-abc"' in out


def test_xsrf_token_in_the_assign_get_body_is_masked():
    body = ")]}'\n" + json.dumps({"acc": "A100", "nbh": "abc", "token": XSRF, "variant": "GPU"})
    out = redact_log_text(body)

    assert XSRF not in out
    assert '"variant": "GPU"' in out


def test_proxy_token_query_parameter_is_masked_and_other_parameters_stay():
    url = f"wss://8080-m-s-abc.colab.dev/api/kernels/k1/channels?authuser=0&colab-runtime-proxy-token={PROXY}&session_id=s1"
    out = redact_log_text(f"kernel socket: {url}")

    assert PROXY not in out
    assert f"colab-runtime-proxy-token={REDACTED}" in out
    assert "authuser=0" in out
    assert "session_id=s1" in out
    assert "/api/kernels/k1/channels" in out


def test_control_plane_query_parameters_are_not_credentials_and_stay():
    line = 'https://colab.research.google.com:443 "GET /tun/m/assign?nbh=abc&variant=GPU&accelerator=A100&authuser=0 HTTP/1.1" 200 None'

    assert redact_log_text(line) == line


@pytest.mark.parametrize(
    "param",
    ["X-Goog-Signature", "X-Goog-Credential", "X-Amz-Signature", "X-Amz-Credential", "X-Amz-Security-Token", "Signature", "sig", "access_token", "key"],
)
def test_signed_url_and_api_key_query_parameters_are_masked(param):
    url = f"https://storage.googleapis.com/b/o.bin?X-Goog-Algorithm=GOOG4-RSA-SHA256&{param}={SIGNATURE}&X-Goog-Expires=600"
    out = redact_log_text(f"GET {url}")

    assert SIGNATURE not in out
    assert f"{param}={REDACTED}" in out
    assert "X-Goog-Algorithm=GOOG4-RSA-SHA256" in out
    assert "/b/o.bin" in out


def test_url_userinfo_is_masked():
    out = redact_log_text(f"index https://user:{XSRF}@pypi.example.com/simple")

    assert XSRF not in out
    assert "pypi.example.com/simple" in out


def test_a_bare_google_access_token_is_masked_wherever_it_appears():
    out = redact_log_text(f"refreshed credentials: {ACCESS_TOKEN} expires 3599")

    assert ACCESS_TOKEN not in out
    assert "expires 3599" in out


def test_text_without_credentials_is_unchanged():
    line = "Response: 200 OK; Params: {'authuser': '0'}; Starting new HTTPS connection (1): colab.research.google.com:443"

    assert redact_log_text(line) == line
