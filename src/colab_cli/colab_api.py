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
"""Allocate a VM through Google's Colab API (`colaboratory.googleapis.com`).

`job apply --allocator api` uses this module instead of the tunnel endpoint
`/tun/m/assign`. A runtime created through the Colab API also appears in the
tunnel assignment listing (`Client.list_assignments`), with a proxy URL equal
to the runtime's `connectionInfo.url`. `ApiAllocator.assign` returns that
listed assignment, so the job's token refresh, keep-alive, release
(`unassign`) and `job status --poll` work as they do for a tunnel
allocation.

| Request | Method and path |
|---|---|
| List the runtime specs | `GET /v1beta/runtimespecs` |
| Create a runtime | `POST /v1beta/runtimes?runtimeId=&requestId=`, which returns an Operation |
| Poll the create | `GET /v1beta/operations/{id}` |
| Delete a runtime | `DELETE /v1beta/runtimes/{id}?allowMissing=true` |

Every request sends the quota project as `x-goog-user-project`. The project
must have `colaboratory.googleapis.com` enabled. `resolve_quota_project`
reads it from the `GOOGLE_CLOUD_QUOTA_PROJECT` environment variable, then
from `quota_project` in `~/.config/colab-cli/settings.json`.
"""

import logging
import os
import time
import uuid
from enum import Enum
from typing import Any, Callable, Dict, List, NamedTuple, Optional


from colab_cli.client import (
    ASSIGNMENT_CONNECT_TIMEOUT,
    DEFAULT_ASSIGN_READ_TIMEOUT,
    Accelerator,
    Shape,
    Variant,
)
from colab_cli.job.models import Cleanup, RetryClass
from colab_cli.log_redaction import redact_log_text

API_BASE = "https://colaboratory.googleapis.com/v1beta"
QUOTA_PROJECT_ENV = "GOOGLE_CLOUD_QUOTA_PROJECT"
QUOTA_PROJECT_HEADER = "x-goog-user-project"
# The longest wait, in seconds, for one create to finish, across repeats of
# the same request after DEADLINE_EXCEEDED. A runtime that is not ready by
# then is deleted.
CREATE_DEADLINE_SECONDS = 300.0
CREATE_POLL_INTERVAL_SECONDS = 2.0
# While a create operation runs, `runtimes.get` returns 404 for its runtime
# and a delete does nothing; the runtime exists once the operation is done.
# The cleanup after a failed allocation therefore waits this long for an
# unfinished create before it deletes the runtime. A create that is still
# unfinished then leaves the deletion unconfirmed, and the caller keeps its
# record of the runtime.
CLEANUP_CREATE_WAIT_SECONDS = 120.0
# The tunnel listing is read this many times, CREATE_POLL_INTERVAL_SECONDS
# apart, before a created runtime is reported as missing from it.
LISTING_ATTEMPTS = 3

_logger = logging.getLogger(__name__)

# google.rpc.Code numbers, for Operation errors that carry only the number.
_GRPC_STATUS = {
    1: "CANCELLED",
    2: "UNKNOWN",
    3: "INVALID_ARGUMENT",
    4: "DEADLINE_EXCEEDED",
    5: "NOT_FOUND",
    6: "ALREADY_EXISTS",
    7: "PERMISSION_DENIED",
    8: "RESOURCE_EXHAUSTED",
    9: "FAILED_PRECONDITION",
    10: "ABORTED",
    11: "OUT_OF_RANGE",
    12: "UNIMPLEMENTED",
    13: "INTERNAL",
    14: "UNAVAILABLE",
    15: "DATA_LOSS",
    16: "UNAUTHENTICATED",
}

# How `job apply` classes a failed create. FAILED_PRECONDITION is the API's
# answer for no capacity for that accelerator, a used-up usage quota, or too
# many active runtimes; the reasons that tell these apart are not
# documented, so it is classed as capacity and the reason is kept in the
# message.
_RETRY_CLASS = {
    "INVALID_ARGUMENT": RetryClass.FIX_HUMAN,
    "PERMISSION_DENIED": RetryClass.FIX_HUMAN,
    "UNAUTHENTICATED": RetryClass.FIX_HUMAN,
    "FAILED_PRECONDITION": RetryClass.RETRY_DIFFERENT,
    "INTERNAL": RetryClass.RETRY_DIFFERENT,
    "UNKNOWN": RetryClass.RETRY_DIFFERENT,
    "RESOURCE_EXHAUSTED": RetryClass.RETRY_SAME,
    "DEADLINE_EXCEEDED": RetryClass.RETRY_SAME,
    "UNAVAILABLE": RetryClass.RETRY_SAME,
    "ABORTED": RetryClass.RETRY_SAME,
}

_VARIANT = {
    Variant.DEFAULT: "VARIANT_CPU",
    Variant.GPU: "VARIANT_GPU",
    Variant.TPU: "VARIANT_TPU",
}
# `resolve_runtime_options` returns shape None unless high RAM was asked for;
# the tunnel then sends no shape parameter, which is the standard shape.
_SHAPE = {None: "SHAPE_STANDARD", Shape.STANDARD: "SHAPE_STANDARD", Shape.HIGH_RAM: "SHAPE_HIGHMEM"}


class Allocator(str, Enum):
    """How `new`, `run` and `job apply` allocate a VM."""

    TUNNEL = "tunnel"  # /tun/m/assign, the endpoint the Colab web UI uses
    API = "api"  # the Colab API, colaboratory.googleapis.com


class QuotaProjectMissing(Exception):
    """No quota project is configured for the Colab API."""


class ColabApiError(Exception):
    """A failed Colab API request or create operation.

    `status` is the google.rpc status name (for example FAILED_PRECONDITION),
    `reason` the ErrorInfo reason when the error carries one, and
    `http_status` the HTTP status of an error response (None for an error
    inside a completed Operation).
    """

    def __init__(
        self,
        message: str,
        *,
        status: Optional[str] = None,
        reason: Optional[str] = None,
        http_status: Optional[int] = None,
        retry_class: Optional[RetryClass] = None,
    ):
        self.status = status
        self.reason = reason
        self.http_status = http_status
        self.response_body = None
        self.retry_class = retry_class or _RETRY_CLASS.get(status or "", RetryClass.DO_NOT_RETRY)
        detail = ", ".join(
            part
            for part in (
                f"HTTP {http_status}" if http_status is not None else None,
                status,
                f"reason {reason}" if reason else None,
            )
            if part
        )
        super().__init__(redact_log_text(f"{message} ({detail})" if detail else message))


class RuntimeSpecIneligible(ColabApiError):
    """The account has no eligible runtime spec for the requested variant,
    accelerator and shape. Raised before any runtime is created."""


def resolve_quota_project(settings) -> str:
    """The quota project for the Colab API, from the environment, then settings."""
    value = os.environ.get(QUOTA_PROJECT_ENV) or getattr(settings, "quota_project", None)
    if not value:
        raise QuotaProjectMissing(
            "The Colab API needs a quota project: a Google Cloud project with "
            f"colaboratory.googleapis.com enabled. Set {QUOTA_PROJECT_ENV}, or "
            '"quota_project" in ~/.config/colab-cli/settings.json.'
        )
    return value


def _error_from_status(status: Dict[str, Any], http_status: Optional[int], context: str) -> ColabApiError:
    """A ColabApiError from a google.rpc.Status (an Operation error or the
    `error` object of an HTTP error response)."""
    name = status.get("status")
    code = status.get("code")
    if not name and isinstance(code, int) and http_status is None:
        name = _GRPC_STATUS.get(code)
    reason = next(
        (
            d.get("reason")
            for d in status.get("details") or []
            if isinstance(d, dict) and d.get("reason")
        ),
        None,
    )
    return ColabApiError(
        f"{context}: {status.get('message') or 'no message'}",
        status=name,
        reason=reason,
        http_status=http_status,
    )


class ColabApiClient:
    """REST calls to the Colab API. `session` is an authorized
    `requests.Session` with the `colaboratory` OAuth scope."""

    def __init__(self, session, quota_project: str, *, poll_interval: float = CREATE_POLL_INTERVAL_SECONDS):
        self.session = session
        self.quota_project = quota_project
        self.poll_interval = poll_interval

    def _request(self, method: str, path: str, *, read_timeout: float, **kwargs) -> Dict[str, Any]:
        response = self.session.request(
            method,
            f"{API_BASE}/{path}",
            headers={QUOTA_PROJECT_HEADER: self.quota_project},
            timeout=(ASSIGNMENT_CONNECT_TIMEOUT, read_timeout),
            **kwargs,
        )
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if not response.ok:
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                raise _error_from_status(error, response.status_code, f"{method} {path}")
            raise ColabApiError(
                f"{method} {path}: {response.reason or 'error'}", http_status=response.status_code
            )
        return body

    def list_runtime_specs(self, read_timeout: float = DEFAULT_ASSIGN_READ_TIMEOUT) -> List[Dict[str, Any]]:
        return self._request("GET", "runtimespecs", read_timeout=read_timeout).get("runtimeSpecs", [])

    def create_runtime(
        self,
        spec_key: Dict[str, str],
        *,
        runtime_id: str,
        request_id: str,
        read_timeout: float,
        deadline_seconds: float = CREATE_DEADLINE_SECONDS,
    ) -> Dict[str, Any]:
        """Create a runtime and wait until it is ready; return the Runtime.

        A DEADLINE_EXCEEDED operation error means the runtime is still being
        created: the same request (same `runtime_id` and `request_id`) is sent
        again, which waits for the same runtime. Past `deadline_seconds` this
        raises DEADLINE_EXCEEDED.

        The API answers a create for an existing `runtime_id` with
        ALREADY_EXISTS. `runtime_id` is random and used for one runtime only,
        so on a repeated request ALREADY_EXISTS means the first request
        created it, and the runtime is fetched with `runtimes.get`. On the
        first request it is an error.
        """
        deadline = time.monotonic() + deadline_seconds
        params = {"runtimeId": runtime_id, "requestId": request_id}
        name = f"runtimes/{runtime_id}"
        posts = 0
        while True:
            posts += 1
            try:
                op = self._request(
                    "POST", "runtimes", read_timeout=read_timeout, params=params,
                    json={"runtimeSpec": spec_key},
                )
            except ColabApiError as error:
                if posts > 1 and error.status == "ALREADY_EXISTS":
                    return self._request("GET", name, read_timeout=read_timeout)
                raise
            while not op.get("done"):
                if time.monotonic() >= deadline:
                    raise ColabApiError(
                        f"{name} was not ready within {deadline_seconds:g} s",
                        status="DEADLINE_EXCEEDED",
                    )
                time.sleep(self.poll_interval)
                op = self._request("GET", op["name"], read_timeout=read_timeout)
            error = op.get("error")
            if not error:
                return op["response"]
            failure = _error_from_status(error, None, f"create {name}")
            if posts > 1 and failure.status == "ALREADY_EXISTS":
                return self._request("GET", name, read_timeout=read_timeout)
            if failure.status == "DEADLINE_EXCEEDED" and time.monotonic() < deadline:
                _logger.info(
                    "create %s returned DEADLINE_EXCEEDED; sending the same request again", name
                )
                continue
            raise failure

    def runtime_exists(self, name: str, read_timeout: float = DEFAULT_ASSIGN_READ_TIMEOUT) -> bool:
        """Whether `runtimes.get` finds `name`; a 404 is False, any other
        error raises."""
        try:
            self._request("GET", name, read_timeout=read_timeout)
        except ColabApiError as error:
            if error.http_status == 404:
                return False
            raise
        return True

    def delete_runtime(self, name: str, read_timeout: float = DEFAULT_ASSIGN_READ_TIMEOUT) -> None:
        self._request("DELETE", name, read_timeout=read_timeout, params={"allowMissing": "true"})

    def unfinished_create_operation(
        self, name: str, read_timeout: float = DEFAULT_ASSIGN_READ_TIMEOUT
    ) -> Optional[str]:
        """The name of an unfinished create operation for the runtime `name`,
        or None when `operations.list` has none. Every page is read.

        Each operation's `metadata.runtime` is the runtime name. While the
        create runs, `runtimes.get` returns 404 for the runtime and a delete
        does nothing, so a 404 shows that the runtime is absent only when
        this returns None.
        """
        page_token = None
        while True:
            params = {"pageToken": page_token} if page_token else {}
            body = self._request("GET", "operations", read_timeout=read_timeout, params=params)
            for operation in body.get("operations", []):
                metadata = operation.get("metadata") or {}
                if metadata.get("runtime") == name and not operation.get("done"):
                    return operation.get("name")
            next_token = body.get("nextPageToken")
            if not next_token:
                return None
            if next_token == page_token:
                raise ColabApiError(
                    f"operations.list returned the page token {next_token!r} twice"
                )
            page_token = next_token


def _spec_label(key: Dict[str, str]) -> str:
    return f"{key.get('accelerator')}/{key.get('variant')}/{key.get('shape')}"


class ApiAllocator:
    """Allocate a VM with `ColabApiClient.create_runtime` and return its
    tunnel assignment."""

    def __init__(self, api: ColabApiClient, *, poll_interval: Optional[float] = None):
        self.api = api
        self.poll_interval = api.poll_interval if poll_interval is None else poll_interval

    def _spec_key(
        self, variant: Variant, accelerator: Accelerator, shape: Optional[Shape], read_timeout: float
    ) -> Dict[str, str]:
        wanted = {
            "variant": _VARIANT[variant],
            "accelerator": accelerator.value,
            "shape": _SHAPE[shape],
        }
        specs = self.api.list_runtime_specs(read_timeout=read_timeout)
        for spec in specs:
            if spec.get("key") == wanted and spec.get("eligible"):
                return wanted
        eligible = ", ".join(_spec_label(s["key"]) for s in specs if s.get("eligible") and "key" in s)
        raise RuntimeSpecIneligible(
            f"the account is not eligible for the runtime spec {_spec_label(wanted)}; "
            f"eligible specs: {eligible or 'none'}",
            retry_class=RetryClass.RETRY_DIFFERENT,
        )

    def _listed_assignment(self, tunnel_client, proxy_url: str):
        target = proxy_url.rstrip("/")
        for attempt in range(1, LISTING_ATTEMPTS + 1):
            for assignment in tunnel_client.list_assignments():
                if assignment.runtime_proxy_info.url.rstrip("/") == target:
                    return assignment
            if attempt < LISTING_ATTEMPTS:
                _logger.info(
                    "no tunnel assignment has proxy URL %s yet (listing %d of %d)",
                    target, attempt, LISTING_ATTEMPTS,
                )
                time.sleep(self.poll_interval)
        return None

    def assign(
        self,
        tunnel_client,
        *,
        variant: Variant,
        accelerator: Accelerator,
        shape: Optional[Shape],
        read_timeout: float,
        on_requested: Callable[[str], None],
        on_cleanup_wait: Optional[Callable[[str], None]] = None,
    ):
        """Create a runtime for the spec and return its tunnel assignment.

        `on_requested` receives the runtime name before the create request is
        sent, so the caller can record it. A failure after that point
        deletes the runtime before the error propagates, and sets
        `api_runtime_deleted` on the error to whether the deletion is
        confirmed. A create that has not finished is waited for first, up to
        CLEANUP_CREATE_WAIT_SECONDS; `on_cleanup_wait` receives a message
        when that wait starts. An interrupt during the wait propagates, and
        the deletion is then unconfirmed.
        """
        key = self._spec_key(variant, accelerator, shape, read_timeout)
        runtime_id = f"mc-{uuid.uuid4().hex[:20]}"
        name = f"runtimes/{runtime_id}"
        on_requested(name)
        try:
            runtime = self.api.create_runtime(
                key, runtime_id=runtime_id, request_id=str(uuid.uuid4()), read_timeout=read_timeout
            )
            proxy_url = runtime["connectionInfo"]["url"]
            assignment = self._listed_assignment(tunnel_client, proxy_url)
        except BaseException as error:
            error.api_runtime = name
            error.api_runtime_deleted = self._delete_after_failure(name, on_cleanup_wait)
            raise
        if assignment is None:
            deleted = self._delete_after_failure(name, on_cleanup_wait)
            failure = ColabApiError(
                f"{name} was created, but no tunnel assignment has its proxy URL; "
                + ("the runtime was deleted" if deleted else "the runtime may still exist and be billing"),
                retry_class=RetryClass.DO_NOT_RETRY,
            )
            failure.api_runtime = name
            failure.api_runtime_deleted = deleted
            raise failure
        return assignment

    def _delete_after_failure(
        self, name: str, on_cleanup_wait: Optional[Callable[[str], None]] = None
    ) -> bool:
        """Delete `name` after a failed allocation, waiting up to
        CLEANUP_CREATE_WAIT_SECONDS for an unfinished create. Returns True
        only when the runtime is confirmed absent."""
        problem = delete_runtime_confirmed(
            self.api, name, wait_for_create=CLEANUP_CREATE_WAIT_SECONDS,
            poll_interval=self.poll_interval, on_wait=on_cleanup_wait,
        )
        if problem is None:
            _logger.warning("deleted %s after its allocation failed", name)
            return True
        _logger.warning("after a failed allocation, %s; the runtime may be billing", problem.message)
        return False


class UnconfirmedDeletion(NamedTuple):
    """Why `delete_runtime_confirmed` could not confirm that a runtime is
    gone."""

    message: str
    # The runtime's unfinished create operation, when that is the reason. The
    # runtime cannot be deleted until the create finishes.
    create_operation: Optional[str] = None


def delete_runtime_confirmed(
    api: ColabApiClient,
    name: str,
    *,
    wait_for_create: float = 0.0,
    poll_interval: Optional[float] = None,
    on_wait: Optional[Callable[[str], None]] = None,
) -> Optional[UnconfirmedDeletion]:
    """Delete the runtime `name` and confirm with `runtimes.get` that it is
    gone. Returns None when the runtime is confirmed absent, otherwise an
    UnconfirmedDeletion.

    The runtime is not deleted while `operations.list` has an unfinished
    create for it, because `runtimes.get` returns 404 and a delete does
    nothing until the create finishes. With `wait_for_create`, the create is
    waited for up to that many seconds, polling every `poll_interval`
    seconds (default `api.poll_interval`), and `on_wait` receives a message
    when the wait starts. Errors are returned, not raised; an interrupt
    (KeyboardInterrupt) propagates.
    """
    try:
        operation = api.unfinished_create_operation(name)
        if operation is not None and wait_for_create > 0:
            message = (
                f"the create of {name} has not finished (operation {operation}); waiting up "
                f"to {wait_for_create:g} s for it, because the runtime cannot be deleted before"
            )
            _logger.warning("%s", message)
            if on_wait is not None:
                on_wait(message)
            interval = api.poll_interval if poll_interval is None else poll_interval
            deadline = time.monotonic() + wait_for_create
            while operation is not None and time.monotonic() < deadline:
                time.sleep(interval)
                operation = api.unfinished_create_operation(name)
        if operation is not None:
            return UnconfirmedDeletion(
                f"the create of {name} has not finished (operation {operation}), so the "
                f"runtime could not be deleted yet",
                create_operation=operation,
            )
        api.delete_runtime(name)
        if api.runtime_exists(name):
            return UnconfirmedDeletion(f"{name} still exists after its delete")
        return None
    except Exception as error:  # noqa: BLE001 - every caller records the outcome
        return UnconfirmedDeletion(f"deleting {name} failed: {type(error).__name__}: {error}")


def release_api_runtime(api: ColabApiClient, name: str):
    """Delete the runtime `name` and confirm that it is gone, without waiting
    for an unfinished create (see `delete_runtime_confirmed`). Returns
    `(Cleanup.RELEASED, None)` when the runtime is confirmed absent, or
    `(Cleanup.FAILED, description)`; never raises. Used when a job recorded
    an API runtime but no tunnel endpoint, for example after `job apply` was
    killed during the create; a FAILED release is retried by `job destroy`."""
    problem = delete_runtime_confirmed(api, name)
    if problem is None:
        return Cleanup.RELEASED, None
    return Cleanup.FAILED, problem.message


def api_client_for(state) -> ColabApiClient:
    """A ColabApiClient on the CLI's authorized session and configured
    quota project. Raises QuotaProjectMissing."""
    return ColabApiClient(state.client.session, resolve_quota_project(state.settings_store.load()))
