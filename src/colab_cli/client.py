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

import abc
from dataclasses import dataclass
from enum import Enum
import json
import logging
from typing import Dict, List, Optional, Union
from urllib.parse import urljoin, urlparse
import uuid

from colab_cli.utils import get_status_code
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
import requests

# Standard Colab Headers
ACCEPT_JSON_HEADER = {"key": "Accept", "value": "application/json"}
COLAB_CLIENT_AGENT_HEADER = {
    "key": "X-Colab-Client-Agent",
    "value": "colab-cli",
}
COLAB_XSRF_TOKEN_HEADER = {"key": "X-Goog-Colab-Token", "value": ""}
# Marks a request as one that should be resolved through the Colab tunnel
# (Tunnel Frontend). Required by TFE-intercepted paths such as the keep-alive
# ping; without it the front-door rejects the request with HTTP 400.
COLAB_TUNNEL_HEADER = {"key": "X-Colab-Tunnel", "value": "Google"}

# Per-request timeout (seconds) for the keep-alive tunnel ping. TFE records the
# activity as soon as the request arrives, so we do not need to wait long for
# the (often non-responding) VM. A short timeout keeps the keep-alive daemon
# responsive on its 60s cadence.
KEEP_ALIVE_TIMEOUT = 10

# Connect and read deadlines for assignment control-plane requests. Keep this
# scoped to assign/list/unassign rather than changing unrelated endpoints.
ASSIGNMENT_CONNECT_TIMEOUT = 10.0
# The read timeout of the assign GET and POST. `--assign-timeout` on `new`,
# `run` and `job apply` overrides it: allocating an accelerator can take
# longer than 30 s.
DEFAULT_ASSIGN_READ_TIMEOUT = 30.0
ASSIGNMENT_REQUEST_TIMEOUT = (ASSIGNMENT_CONNECT_TIMEOUT, DEFAULT_ASSIGN_READ_TIMEOUT)


@dataclass
class ColabEnvironment(abc.ABC):
    domain: str
    api: str


@dataclass
class Prod(ColabEnvironment):
    domain: str = "https://colab.research.google.com"
    api: str = "https://colab.pa.googleapis.com"


def uuid_to_web_safe_base64(uuid_val: uuid.UUID) -> str:
    uuid_str = str(uuid_val)
    transformed = uuid_str.replace("-", "_")
    padding = "." * (44 - len(uuid_str))
    return transformed + padding


class Accelerator(str, Enum):
    NONE = "NONE"
    G4 = "G4"
    T4 = "T4"
    L4 = "L4"
    A100 = "A100"
    H100 = "H100"
    V5E1 = "V5E1"
    V6E1 = "V6E1"


class Variant(str, Enum):
    DEFAULT = "DEFAULT"
    GPU = "GPU"
    TPU = "TPU"


class AssignmentVariant(int, Enum):
    DEFAULT = 0
    GPU = 1
    TPU = 2


class Shape(int, Enum):
    STANDARD = 0
    HIGH_RAM = 1


# Accelerators that only exist in a single (high-memory) shape; the assign
# endpoint ignores shape=hm for these (colab-vscode forces STANDARD).
HIGH_MEM_ONLY_ACCELERATORS = frozenset(
    {Accelerator.L4, Accelerator.V5E1, Accelerator.V6E1}
)


def resolve_assign_shape(
    accelerator: Optional[Accelerator],
    *,
    high_mem: bool = False,
) -> Optional[Shape]:
    """Map CLI intent to the shape query param for /tun/m/assign.

    Returns ``Shape.HIGH_RAM`` when high memory was requested and the
    accelerator supports a choice; otherwise ``None`` (omit the URL param).
    """
    if not high_mem:
        return None
    if accelerator in HIGH_MEM_ONLY_ACCELERATORS:
        return None
    return Shape.HIGH_RAM


def shape_display_label(shape: Union[Shape, str, int, None]) -> str:
    """Human-friendly label for sessions/status output."""
    if shape in (Shape.HIGH_RAM, "HIGH_RAM", 1):
        return "High-RAM"
    return "Standard"


class RuntimeProxyInfo(BaseModel):
    token: str
    token_expires_in_seconds: int = Field(..., alias="tokenExpiresInSeconds")
    url: str


class ListedAssignment(BaseModel):
    accelerator: Accelerator
    endpoint: str
    variant: AssignmentVariant
    machine_shape: Shape = Field(..., alias="machineShape")
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")


class ListedAssignments(BaseModel):
    assignments: List[ListedAssignment]


class PostAssignmentResponse(BaseModel):
    accelerator: Accelerator
    endpoint: str
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")
    variant: AssignmentVariant


class GetAssignmentResponse(BaseModel):
    acc: str = Field(..., alias="acc")
    nbh: str = Field(..., alias="nbh")
    token: str = Field(..., alias="token")
    variant: Variant = Field(..., alias="variant")


class GetUnassignRequest(BaseModel):
    token: str


class Assignment(BaseModel):
    endpoint: str
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")


class CcuInfo(BaseModel):
    """`GET /tun/m/ccu-info`: the account's compute-unit balance, what its
    assignments consume per hour, and which accelerators it may request.

    Each accelerator list is None when Colab's response omits that list,
    which keeps an omitted list distinct from an empty list.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    current_balance: float = Field(..., alias="currentBalance")
    consumption_rate_hourly: float = Field(..., alias="consumptionRateHourly")
    assignments_count: int = Field(..., alias="assignmentsCount")
    eligible_gpus: Optional[List[str]] = Field(None, alias="eligibleGpus")
    ineligible_gpus: Optional[List[str]] = Field(None, alias="ineligibleGpus")
    eligible_tpus: Optional[List[str]] = Field(None, alias="eligibleTpus")


XSSI_PREFIX = ")]}'\n"
TUN_ENDPOINT = "/tun/m"


class ColabRequestError(Exception):
    def __init__(self, message, request, response, response_body=None):
        super().__init__(message)
        self.request = request
        self.response = response
        self.response_body = response_body


class TooManyAssignmentsError(Exception):
    """Colab's 412: the account is at its concurrent-assignment limit. Keeps
    the response, like ColabRequestError, so its body can be reported."""

    def __init__(self, message, response=None, response_body=None):
        super().__init__(message)
        self.response = response
        self.response_body = response_body


def response_body_if_json(e: Exception, limit: int = 1000) -> Optional[str]:
    """`e.response_body`, but only when `Content-Type` actually says JSON.

    Colab's error surfaces are inconsistent by endpoint: `assign`'s 400
    rejection (no accelerator quota/entitlement) is Google's generic
    frontend HTML error page -- confirmed live, `<b>400.</b> That's an
    error. That's all we know.`, verbatim, zero diagnostic content, the
    same boilerplate every time -- while other endpoints (e.g.
    keep-alive's scope-missing 403) return an XSSI-prefixed JSON array
    with a real `google.rpc.Status`/`DebugInfo` payload worth keeping.
    Never worth writing an HTML page into a JSONL history file; always
    worth keeping real structured content when it's actually there.
    Fails closed (returns `None`) on anything unexpected -- a missing
    `response`, missing headers, whatever -- rather than risk logging
    garbage.
    """
    body = getattr(e, "response_body", None)
    if not body:
        return None
    try:
        content_type = e.response.headers.get("Content-Type", "")
        if "json" not in content_type.lower():
            return None
    except Exception:
        return None
    if body.startswith(XSSI_PREFIX):
        body = body[len(XSSI_PREFIX) :]
    return body[:limit]


class Client:
    def __init__(self, env: ColabEnvironment, session, logger=None):
        self.colab_domain = env.domain
        self.colab_api_domain = env.api
        self.session = session
        self.logger = logger or logging.getLogger(__name__)

    def _strip_xssi_prefix(self, v: str) -> str:
        if not v.startswith(XSSI_PREFIX):
            return v
        return v[len(XSSI_PREFIX) :]

    def _issue_request(
        self,
        endpoint: str,
        method: str = "GET",
        headers: Dict[str, str] = None,
        params: Dict[str, str] = None,
        schema: Optional[BaseModel] = None,
        **kwargs,
    ):
        parsed_endpoint = urlparse(endpoint)
        if parsed_endpoint.hostname in urlparse(self.colab_domain).hostname:
            if params is None:
                params = {}
            params["authuser"] = "0"

        request_headers = headers.copy() if headers else {}
        request_headers[ACCEPT_JSON_HEADER["key"]] = ACCEPT_JSON_HEADER["value"]
        request_headers[COLAB_CLIENT_AGENT_HEADER["key"]] = COLAB_CLIENT_AGENT_HEADER[
            "value"
        ]

        self.logger.debug(f"Request: {method} {endpoint}")
        self.logger.debug(f"Params: {params}")

        response = self.session.request(
            method, endpoint, headers=request_headers, params=params, **kwargs
        )

        self.logger.debug(f"Request Headers: {response.request.headers}")
        self.logger.debug(f"Response: {response.status_code} {response.reason}")
        self.logger.debug(f"Response Headers: {response.headers}")
        self.logger.debug(f"Response Body: {response.text}")
        if not response.ok:
            raise ColabRequestError(
                f"Failed to issue request {method} {endpoint}: {response.reason}",
                request=response.request,
                response=response,
                response_body=response.text,
            )

        body = self._strip_xssi_prefix(response.text)
        if not body:
            return
        # Some endpoints (e.g. KeepAliveAssignment) return a non-empty body
        # but the caller doesn't care about the response content — skip
        # pydantic validation entirely when no schema was supplied.
        if schema is None:
            return
        return TypeAdapter(schema).validate_python(json.loads(body))

    def list_assignments(
        self,
        timeout: tuple[float, float] | float | None = ASSIGNMENT_REQUEST_TIMEOUT,
    ) -> List[ListedAssignment]:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/assignments")
        kwargs = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        assignments = self._issue_request(url, schema=ListedAssignments, **kwargs)
        return assignments.assignments

    def get_ccu_info(
        self,
        timeout: tuple[float, float] | float = ASSIGNMENT_REQUEST_TIMEOUT,
    ) -> CcuInfo:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/ccu-info")
        return self._issue_request(url, schema=CcuInfo, timeout=timeout)

    def unassign(self, endpoint: str):
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/unassign/{endpoint}")
        resp = self._issue_request(
            url, schema=GetUnassignRequest, timeout=ASSIGNMENT_REQUEST_TIMEOUT
        )
        headers = {COLAB_XSRF_TOKEN_HEADER["key"]: resp.token}
        return self._issue_request(
            url,
            method="POST",
            headers=headers,
            schema=BaseModel,
            timeout=ASSIGNMENT_REQUEST_TIMEOUT,
        )

    def assign(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
        read_timeout: float = DEFAULT_ASSIGN_READ_TIMEOUT,
    ) -> Union[PostAssignmentResponse, Assignment]:
        """Get an existing assignment for `notebook_hash` or create one.

        `read_timeout` is the longest wait, in seconds, for the server's
        response to each of the two requests (the GET and the POST); the
        connect timeout stays `ASSIGNMENT_CONNECT_TIMEOUT`.
        """
        timeout = (ASSIGNMENT_CONNECT_TIMEOUT, read_timeout)
        assignment = self._get_assignment(
            notebook_hash, variant, accelerator, shape, timeout=timeout
        )
        if isinstance(assignment, Assignment):
            return assignment

        try:
            res = self._post_assignment(
                notebook_hash,
                assignment.token,
                variant,
                accelerator,
                shape,
                timeout=timeout,
            )
        except ColabRequestError as e:
            if get_status_code(e) == 412:
                raise TooManyAssignmentsError(
                    str(e), response=e.response, response_body=e.response_body
                ) from e
            raise e

        return res

    def _build_assign_url(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
    ) -> str:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/assign")
        params = {"nbh": uuid_to_web_safe_base64(notebook_hash)}
        if variant:
            params["variant"] = variant.value
        if accelerator:
            params["accelerator"] = accelerator.value
        if shape == Shape.HIGH_RAM:
            params["shape"] = "hm"

        req = requests.Request("GET", url, params=params)
        prep = req.prepare()
        return prep.url

    def _get_assignment(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
        timeout: tuple[float, float] = ASSIGNMENT_REQUEST_TIMEOUT,
    ) -> Union[GetAssignmentResponse, Assignment]:
        url = self._build_assign_url(notebook_hash, variant, accelerator, shape)
        return self._issue_request(
            url,
            schema=Union[GetAssignmentResponse, Assignment],
            timeout=timeout,
        )

    def _post_assignment(
        self,
        notebook_hash: uuid.UUID,
        xsrf_token: str,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
        timeout: tuple[float, float] = ASSIGNMENT_REQUEST_TIMEOUT,
    ) -> PostAssignmentResponse:
        url = self._build_assign_url(notebook_hash, variant, accelerator, shape)
        headers = {COLAB_XSRF_TOKEN_HEADER["key"]: xsrf_token}
        return self._issue_request(
            url,
            method="POST",
            headers=headers,
            schema=PostAssignmentResponse,
            timeout=timeout,
        )

    def keep_alive_assignment(self, endpoint: str):
        """Refreshes the idle timer for the given assignment endpoint.

        TFE notes the activity as soon as the request arrives, then forwards it
        to the VM, which does not always respond on this path — so the request
        commonly read-times-out even though the keep-alive succeeded. A read
        timeout is therefore treated as success; only an actual HTTP error
        response (4xx/5xx, e.g. 404 for a deleted assignment) is surfaced.
        """
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/{endpoint}/keep-alive/")
        headers = {COLAB_TUNNEL_HEADER["key"]: COLAB_TUNNEL_HEADER["value"]}
        try:
            return self._issue_request(
                url, method="GET", headers=headers, timeout=KEEP_ALIVE_TIMEOUT
            )
        except requests.exceptions.ReadTimeout:
            # The activity was recorded by TFE before the request was forwarded;
            # the VM simply didn't answer in time. This is the normal,
            # successful case for this path.
            return None
