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

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from colab_cli.client import Accelerator, Shape, Variant
from colab_cli.colab_api import (
    API_BASE,
    ApiAllocator,
    ColabApiClient,
    ColabApiError,
    QuotaProjectMissing,
    delete_runtime_confirmed,
    release_api_runtime,
    resolve_quota_project,
)
from colab_cli.job.models import Cleanup, RetryClass
from colab_cli.state import Settings

PROXY_URL = "https://8080-m-s-test-endpoint-c.us-central1.prod.r.colab.dev"
FAKE_PROXY_TOKEN = "FAKE-API-PROXY-TOKEN-sentinel"
FAKE_BEARER = "ya29.a0FAKEACCESSTOKENsentinel"


def _response(status, body):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.headers["Content-Type"] = "application/json"
    r.url = "https://colaboratory.googleapis.com/v1beta/x"
    return r


def _runtime(name="runtimes/mc-abc", accelerator="L4", variant="VARIANT_GPU"):
    return {
        "@type": "type.googleapis.com/google.colab.v1beta.Runtime",
        "name": name,
        "runtimeSpec": {"variant": variant, "accelerator": accelerator, "shape": "SHAPE_STANDARD"},
        "connectionInfo": {
            "url": PROXY_URL,
            "token": FAKE_PROXY_TOKEN,
            "expireTime": "2026-12-22T13:49:12Z",
        },
    }


SPECS = {
    "runtimeSpecs": [
        {"key": {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": "SHAPE_STANDARD"}, "eligible": True},
        {"key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}, "eligible": True},
        {"key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}},
        {"key": {"variant": "VARIANT_TPU", "accelerator": "V5E1", "shape": "SHAPE_STANDARD"}, "eligible": True},
    ]
}


def _listed(endpoint="m-s-test-endpoint", url=PROXY_URL, accelerator=Accelerator.L4):
    return SimpleNamespace(
        endpoint=endpoint,
        accelerator=accelerator,
        runtime_proxy_info=SimpleNamespace(url=url, token="FAKE-LISTED-TOKEN"),
    )


# An `operations.list` page with no operations: no create is unfinished.
_NO_OPERATIONS = _response(200, {"operations": []})


def _operation(name, runtime, done):
    return {"name": name, "metadata": {"@type": "x", "runtime": runtime}, "done": done}


def _api(responses, quota_project="test-quota-project"):
    session = MagicMock()
    session.request.side_effect = responses
    return ColabApiClient(session, quota_project, poll_interval=0), session


# -- quota project -----------------------------------------------------------


def test_the_quota_project_comes_from_the_environment_first(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_QUOTA_PROJECT", "from-env")

    assert resolve_quota_project(Settings(quota_project="from-settings")) == "from-env"


def test_the_quota_project_comes_from_settings_when_the_environment_has_none(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_QUOTA_PROJECT", raising=False)

    assert resolve_quota_project(Settings(quota_project="from-settings")) == "from-settings"


def test_a_missing_quota_project_names_both_sources(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_QUOTA_PROJECT", raising=False)

    with pytest.raises(QuotaProjectMissing) as exc:
        resolve_quota_project(Settings())

    assert "GOOGLE_CLOUD_QUOTA_PROJECT" in str(exc.value)
    assert "quota_project" in str(exc.value)
    assert "settings.json" in str(exc.value)


# -- REST client -------------------------------------------------------------


def test_every_request_sends_the_quota_project_header():
    api, session = _api([_response(200, SPECS)])

    api.list_runtime_specs()

    call = session.request.call_args
    assert call.args[:2] == ("GET", f"{API_BASE}/runtimespecs")
    assert call.kwargs["headers"]["x-goog-user-project"] == "test-quota-project"


def test_create_runtime_polls_the_operation_until_it_is_done():
    key = SPECS["runtimeSpecs"][1]["key"]
    api, session = _api(
        [
            _response(200, {"name": "operations/op-1", "metadata": {}}),
            _response(200, {"name": "operations/op-1", "metadata": {}}),
            _response(200, {"name": "operations/op-1", "done": True, "response": _runtime()}),
        ]
    )

    runtime = api.create_runtime(key, runtime_id="mc-abc", request_id="req-1", read_timeout=30.0, deadline_seconds=60)

    assert runtime["name"] == "runtimes/mc-abc"
    post = session.request.call_args_list[0]
    assert post.args[:2] == ("POST", f"{API_BASE}/runtimes")
    assert post.kwargs["params"] == {"runtimeId": "mc-abc", "requestId": "req-1"}
    assert post.kwargs["json"] == {"runtimeSpec": key}
    assert post.kwargs["timeout"] == (10.0, 30.0)
    assert [c.args[1] for c in session.request.call_args_list[1:]] == [f"{API_BASE}/operations/op-1"] * 2


def test_a_deadline_exceeded_operation_repeats_the_same_create_request():
    key = SPECS["runtimeSpecs"][1]["key"]
    api, session = _api(
        [
            _response(200, {"name": "operations/op-1", "done": True, "error": {"code": 4, "message": "still creating"}}),
            _response(200, {"name": "operations/op-2", "done": True, "response": _runtime()}),
        ]
    )

    api.create_runtime(key, runtime_id="mc-abc", request_id="req-1", read_timeout=30.0, deadline_seconds=60)

    posts = [c for c in session.request.call_args_list if c.args[0] == "POST"]
    assert len(posts) == 2
    assert posts[0].kwargs["params"] == posts[1].kwargs["params"]


@pytest.mark.parametrize(
    "code, status, expected",
    [
        (9, "FAILED_PRECONDITION", RetryClass.RETRY_DIFFERENT),
        (8, "RESOURCE_EXHAUSTED", RetryClass.RETRY_SAME),
        (7, "PERMISSION_DENIED", RetryClass.FIX_HUMAN),
        (3, "INVALID_ARGUMENT", RetryClass.FIX_HUMAN),
        (14, "UNAVAILABLE", RetryClass.RETRY_SAME),
    ],
)
def test_an_operation_error_is_raised_with_its_code_reason_and_retry_class(code, status, expected):
    key = SPECS["runtimeSpecs"][1]["key"]
    error = {
        "code": code,
        "message": "refused",
        "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SOME_REASON"}],
    }
    api, _ = _api([_response(200, {"name": "operations/op-1", "done": True, "error": error})])

    with pytest.raises(ColabApiError) as exc:
        api.create_runtime(key, runtime_id="mc-abc", request_id="req-1", read_timeout=30.0, deadline_seconds=60)

    assert exc.value.status == status
    assert exc.value.reason == "SOME_REASON"
    assert exc.value.retry_class is expected
    assert status in str(exc.value) and "SOME_REASON" in str(exc.value)


def test_an_http_error_response_is_raised_with_its_google_status():
    body = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "API not enabled"}}
    api, _ = _api([_response(403, body)])

    with pytest.raises(ColabApiError) as exc:
        api.list_runtime_specs()

    assert exc.value.http_status == 403
    assert exc.value.status == "PERMISSION_DENIED"
    assert exc.value.retry_class is RetryClass.FIX_HUMAN
    assert "API not enabled" in str(exc.value)


def test_an_operation_that_outlives_the_deadline_raises_deadline_exceeded():
    key = SPECS["runtimeSpecs"][1]["key"]
    pending = _response(200, {"name": "operations/op-1", "metadata": {}})
    api, _ = _api([pending] + [_response(200, {"name": "operations/op-1"}) for _ in range(50)])

    with pytest.raises(ColabApiError) as exc:
        api.create_runtime(key, runtime_id="mc-abc", request_id="req-1", read_timeout=30.0, deadline_seconds=0)

    assert exc.value.status == "DEADLINE_EXCEEDED"
    assert exc.value.retry_class is RetryClass.RETRY_SAME


def test_delete_runtime_allows_a_missing_runtime():
    api, session = _api([_response(200, {})])

    api.delete_runtime("runtimes/mc-abc")

    call = session.request.call_args
    assert call.args[:2] == ("DELETE", f"{API_BASE}/runtimes/mc-abc")
    assert call.kwargs["params"] == {"allowMissing": "true"}


def test_an_error_message_carries_no_proxy_token():
    body = {"error": {"code": 500, "status": "INTERNAL", "message": f"bad credential Bearer {FAKE_BEARER}"}}
    api, _ = _api([_response(500, body)])

    with pytest.raises(ColabApiError) as exc:
        api.list_runtime_specs()

    assert FAKE_BEARER not in str(exc.value)


# -- allocator ---------------------------------------------------------------


def _allocator(responses, listed):
    api, session = _api(responses)
    tunnel = MagicMock()
    tunnel.list_assignments.return_value = listed
    return ApiAllocator(api), api, session, tunnel


def test_the_allocator_returns_the_tunnel_assignment_whose_proxy_url_matches():
    allocator, _, session, tunnel = _allocator(
        [
            _response(200, SPECS),
            _response(200, {"name": "operations/op-1", "done": True, "response": _runtime()}),
        ],
        [_listed("m-other", url="https://8080-m-other-c.example"), _listed()],
    )
    requested = []

    res = allocator.assign(
        tunnel,
        variant=Variant.GPU,
        accelerator=Accelerator.L4,
        shape=Shape.STANDARD,
        read_timeout=30.0,
        on_requested=requested.append,
    )

    assert res.endpoint == "m-s-test-endpoint"
    [name] = requested
    assert name.startswith("runtimes/mc-")
    post = next(c for c in session.request.call_args_list if c.args[0] == "POST")
    assert post.kwargs["json"] == {
        "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}
    }
    assert "runtimes/" + post.kwargs["params"]["runtimeId"] == name


@pytest.mark.parametrize(
    "variant, accelerator, shape, expected",
    [
        (Variant.DEFAULT, Accelerator.NONE, Shape.STANDARD, ("VARIANT_CPU", "NONE", "SHAPE_STANDARD")),
        # resolve_runtime_options returns shape None for the standard shape.
        (Variant.DEFAULT, Accelerator.NONE, None, ("VARIANT_CPU", "NONE", "SHAPE_STANDARD")),
        (Variant.GPU, Accelerator.L4, None, ("VARIANT_GPU", "L4", "SHAPE_STANDARD")),
        (Variant.TPU, Accelerator.V5E1, Shape.STANDARD, ("VARIANT_TPU", "V5E1", "SHAPE_STANDARD")),
    ],
)
def test_the_allocator_maps_cli_runtime_options_to_a_runtime_spec(variant, accelerator, shape, expected):
    listed_accel = Accelerator.NONE if accelerator is Accelerator.NONE else accelerator
    allocator, _, session, tunnel = _allocator(
        [
            _response(200, SPECS),
            _response(200, {"name": "operations/op-1", "done": True, "response": _runtime()}),
        ],
        [_listed(accelerator=listed_accel)],
    )

    allocator.assign(
        tunnel, variant=variant, accelerator=accelerator, shape=shape,
        read_timeout=30.0, on_requested=lambda _n: None,
    )

    post = next(c for c in session.request.call_args_list if c.args[0] == "POST")
    key = post.kwargs["json"]["runtimeSpec"]
    assert (key["variant"], key["accelerator"], key["shape"]) == expected


def test_an_ineligible_spec_fails_without_creating_and_lists_the_eligible_specs():
    allocator, _, session, tunnel = _allocator([_response(200, SPECS)], [])

    with pytest.raises(ColabApiError) as exc:
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.H100,
            shape=Shape.STANDARD, read_timeout=30.0, on_requested=lambda _n: None,
        )

    assert exc.value.retry_class is RetryClass.RETRY_DIFFERENT
    assert "H100" in str(exc.value) and "L4" in str(exc.value)
    assert all(c.args[0] == "GET" for c in session.request.call_args_list)


def test_a_runtime_missing_from_the_tunnel_listing_is_deleted_and_reported():
    allocator, _, session, tunnel = _allocator(
        [
            _response(200, SPECS),
            _response(200, {"name": "operations/op-1", "done": True, "response": _runtime()}),
            _NO_OPERATIONS,
            _response(200, {}),
            _response(404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "gone"}}),
        ],
        [_listed("m-other", url="https://8080-m-other-c.example")],
    )

    with pytest.raises(ColabApiError) as exc:
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.L4,
            shape=Shape.STANDARD, read_timeout=30.0, on_requested=lambda _n: None,
        )

    assert "runtimes/mc-" in str(exc.value)
    assert "was deleted" in str(exc.value)
    assert [c.args[0] for c in session.request.call_args_list[-2:]] == ["DELETE", "GET"]


def test_a_create_that_fails_after_the_request_deletes_the_runtime_it_named():
    allocator, _, session, tunnel = _allocator(
        [
            _response(200, SPECS),
            requests.exceptions.ReadTimeout("stalled create"),
            _NO_OPERATIONS,
            _response(200, {}),
            _response(404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "gone"}}),
        ],
        [],
    )

    with pytest.raises(requests.exceptions.ReadTimeout):
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.L4,
            shape=Shape.STANDARD, read_timeout=30.0, on_requested=lambda _n: None,
        )

    delete, confirm = session.request.call_args_list[-2:]
    assert delete.args[0] == "DELETE" and delete.args[1].startswith(f"{API_BASE}/runtimes/mc-")
    assert confirm.args[0] == "GET" and confirm.args[1] == delete.args[1]


def test_a_repeated_create_answered_already_exists_fetches_the_runtime():
    key = SPECS["runtimeSpecs"][1]["key"]
    api, session = _api(
        [
            _response(200, {"name": "operations/op-1", "done": True, "error": {"code": 4, "message": "still creating"}}),
            _response(200, {"name": "operations/op-2", "done": True, "error": {"code": 6, "message": "exists"}}),
            _response(200, _runtime(name="runtimes/mc-abc")),
        ]
    )

    runtime = api.create_runtime(key, runtime_id="mc-abc", request_id="req-1", read_timeout=30.0, deadline_seconds=60)

    assert runtime["name"] == "runtimes/mc-abc"
    last = session.request.call_args_list[-1]
    assert last.args[:2] == ("GET", f"{API_BASE}/runtimes/mc-abc")


def test_a_first_create_answered_already_exists_is_an_error():
    """Only a repeat of our own request can meet our own runtime id."""
    key = SPECS["runtimeSpecs"][1]["key"]
    api, _ = _api([_response(200, {"name": "operations/op-1", "done": True, "error": {"code": 6, "message": "exists"}})])

    with pytest.raises(ColabApiError) as exc:
        api.create_runtime(key, runtime_id="mc-abc", request_id="req-1", read_timeout=30.0, deadline_seconds=60)

    assert exc.value.status == "ALREADY_EXISTS"


def test_runtime_exists_reads_404_as_absent():
    api, _ = _api([_response(404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "gone"}}), _response(200, _runtime())])

    assert api.runtime_exists("runtimes/mc-abc") is False
    assert api.runtime_exists("runtimes/mc-abc") is True


def test_a_runtime_that_still_exists_after_its_delete_is_reported_as_possibly_billing():
    allocator, _, session, tunnel = _allocator(
        [
            _response(200, SPECS),
            requests.exceptions.ReadTimeout("stalled create"),
            _NO_OPERATIONS,
            _response(200, {}),
            _response(200, _runtime()),
        ],
        [],
    )
    with pytest.raises(requests.exceptions.ReadTimeout) as exc:
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.L4,
            shape=Shape.STANDARD, read_timeout=30.0, on_requested=lambda _n: None,
        )

    assert [c.args[0] for c in session.request.call_args_list[-2:]] == ["DELETE", "GET"]
    assert exc.value.api_runtime.startswith("runtimes/mc-")
    assert exc.value.api_runtime_deleted is False



# -- unfinished create operations ---------------------------------------------


def test_unfinished_create_operation_reads_every_page_and_matches_the_runtime_name():
    api, session = _api(
        [
            _response(200, {
                "operations": [
                    _operation("operations/op-other", "runtimes/mc-other", False),
                    _operation("operations/op-done", "runtimes/mc-abc", True),
                ],
                "nextPageToken": "page-2",
            }),
            _response(200, {"operations": [_operation("operations/op-running", "runtimes/mc-abc", False)]}),
        ]
    )

    assert api.unfinished_create_operation("runtimes/mc-abc") == "operations/op-running"
    first, second = session.request.call_args_list
    assert first.args[:2] == ("GET", f"{API_BASE}/operations") and first.kwargs["params"] == {}
    assert second.kwargs["params"] == {"pageToken": "page-2"}


def test_unfinished_create_operation_is_none_when_every_create_of_the_runtime_is_done():
    api, _ = _api([_response(200, {"operations": [_operation("operations/op-done", "runtimes/mc-abc", True)]})])

    assert api.unfinished_create_operation("runtimes/mc-abc") is None


def test_a_repeated_operations_page_token_raises_instead_of_looping():
    page = {"operations": [], "nextPageToken": "same"}
    api, _ = _api([_response(200, page), _response(200, page)])

    with pytest.raises(ColabApiError) as exc:
        api.unfinished_create_operation("runtimes/mc-abc")

    assert "same" in str(exc.value)


def test_a_runtime_whose_create_is_unfinished_is_not_deleted_and_not_confirmed_absent():
    api, session = _api([_response(200, {"operations": [_operation("operations/op-1", "runtimes/mc-abc", False)]})])

    problem = delete_runtime_confirmed(api, "runtimes/mc-abc")

    assert problem.create_operation == "operations/op-1"
    assert [c.args[0] for c in session.request.call_args_list] == ["GET"]


def test_release_api_runtime_confirms_the_delete():
    api, _ = _api([_NO_OPERATIONS, _response(200, {}), _response(200, _runtime())])

    cleanup, detail = release_api_runtime(api, "runtimes/mc-abc")

    assert cleanup is Cleanup.FAILED
    assert "still exists after its delete" in detail


def _unfinished_then_done(unfinished_reads, *, after_create=None):
    """A request handler: the create of runtimes/<id> is unfinished for
    `unfinished_reads` operations.list reads, then done."""
    reads = {"operations": 0}

    def handle(method, url, **kwargs):
        if url.endswith("/runtimespecs"):
            return _response(200, SPECS)
        if method == "POST":
            raise after_create or requests.exceptions.ReadTimeout("stalled create")
        if url.endswith("/operations"):
            reads["operations"] += 1
            done = reads["operations"] > unfinished_reads
            runtime = handle.runtime
            return _response(200, {"operations": [_operation("operations/op-1", runtime, done)]})
        if method == "DELETE":
            return _response(200, {})
        return _response(404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "gone"}})

    handle.reads = reads
    return handle


def _allocator_with_handler(handler):
    session = MagicMock()
    session.request.side_effect = handler
    api = ColabApiClient(session, "test-quota-project", poll_interval=0)
    tunnel = MagicMock()
    tunnel.list_assignments.return_value = []
    return ApiAllocator(api), session, tunnel


def test_the_allocator_cleanup_waits_for_an_unfinished_create_then_deletes_and_confirms():
    handler = _unfinished_then_done(2)
    allocator, session, tunnel = _allocator_with_handler(handler)
    waits = []

    def requested(name):
        handler.runtime = name

    with pytest.raises(requests.exceptions.ReadTimeout) as exc:
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.L4, shape=Shape.STANDARD,
            read_timeout=30.0, on_requested=requested, on_cleanup_wait=waits.append,
        )

    assert exc.value.api_runtime_deleted is True
    runtime_url = f"{API_BASE}/{handler.runtime}"
    operations_url = f"{API_BASE}/operations"
    assert [c.args[:2] for c in session.request.call_args_list[-5:]] == [
        ("GET", operations_url),
        ("GET", operations_url),
        ("GET", operations_url),
        ("DELETE", runtime_url),
        ("GET", runtime_url),
    ]
    assert len(waits) == 1 and "operations/op-1" in waits[0]


def test_the_allocator_cleanup_reports_an_unconfirmed_deletion_when_the_create_does_not_finish(monkeypatch):
    monkeypatch.setattr("colab_cli.colab_api.CLEANUP_CREATE_WAIT_SECONDS", 0.05)
    handler = _unfinished_then_done(10**9)
    allocator, session, tunnel = _allocator_with_handler(handler)

    with pytest.raises(requests.exceptions.ReadTimeout) as exc:
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.L4, shape=Shape.STANDARD,
            read_timeout=30.0, on_requested=lambda name: setattr(handler, "runtime", name),
        )

    assert exc.value.api_runtime_deleted is False
    assert "DELETE" not in [c.args[0] for c in session.request.call_args_list]


def test_an_interrupt_during_the_cleanup_wait_propagates_without_a_delete():
    handler = _unfinished_then_done(10**9)
    reads = handler.reads

    def interrupting(method, url, **kwargs):
        if url.endswith("/operations") and reads["operations"] >= 1:
            raise KeyboardInterrupt()
        return handler(method, url, **kwargs)

    allocator, session, tunnel = _allocator_with_handler(interrupting)

    with pytest.raises(KeyboardInterrupt):
        allocator.assign(
            tunnel, variant=Variant.GPU, accelerator=Accelerator.L4, shape=Shape.STANDARD,
            read_timeout=30.0, on_requested=lambda name: setattr(handler, "runtime", name),
        )

    assert "DELETE" not in [c.args[0] for c in session.request.call_args_list]
