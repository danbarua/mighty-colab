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

"""The `--json` envelope's schema, as Pydantic models.

Single source of truth for the shape `common.build_envelope`/`emit_json`
produce -- validated at emission time (see `common.emit_json`) so a shape
mismatch is a loud `pydantic.ValidationError`, not a silent drift between
what this file says and what actually goes out on stdout.

`content`/`next_offset` live on `EnvelopeBase` rather than a dedicated
subclass: they're cross-cutting metadata `log --tail --json` merges onto
whatever envelope it read (see `commands.utility._tail_log_json`), not
part of any one command's own semantics. That's what lets every
`status="error"` envelope and `log --tail`'s `status="running"` case
validate directly against the base -- no dedicated subclass needed for
either.

`outputs`/`Block.outputs` are deliberately left as `list[dict[str, Any]]`
rather than modeled further: they're nbformat-shaped, and nbformat is
upstream's contract, not this CLI's.

`message`/`hint` also live on `EnvelopeBase`: `message` carries a Click/Typer
parse error's own text (e.g. "Got unexpected extra argument(s) (...)") when
`--json` diverts one of those away from its usual Rich-boxed stderr display
(see `cli.py`'s `_json_aware_rich_format_error`); `hint` is a short,
actionable suggestion, populated only for the handful of parse-error shapes
worth special-casing (not general-purpose inference -- new shapes get added
when a real one shows up, same bar already applied to deferring
input-parameter echoing).

`http_status` also lives on `EnvelopeBase`, for the same reason: whenever
an error envelope wraps a `ColabRequestError`, the raw HTTP status code is
cheap, honest, already-available context (`utils.get_status_code`) worth
passing through alongside our own `reason` -- e.g. `session_lost` collapses
404 and 401 into one reason, even though they mean different things
(session gone vs. auth expired); `http_status` recovers that distinction
without inventing a reason code for something we can't actually tell apart
(see `docs/AGENT_USABILITY_LEARNINGS.md`'s `accelerator_rejected` note: the
backend's 400 body for a rejected accelerator is a generic Google frontend
error page, not structured JSON -- there was never a finer-grained reason
to recover there, but other statuses may carry more).  `None` for errors
with no HTTP response behind them at all (`session_not_found` from a local
store miss, `worker_terminated`, `log_path_collision`).
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict


class EnvelopeBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    cli_version: str
    command: str
    status: str
    exit_code: int
    reason: Optional[str] = None
    content: Optional[str] = None
    next_offset: Optional[int] = None
    http_status: Optional[int] = None
    message: Optional[str] = None
    hint: Optional[str] = None


class Block(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    outputs: List[Dict[str, Any]]
    cell_index: Optional[int] = None
    cell_id: Optional[str] = None


class ExecEnvelope(EnvelopeBase):
    blocks: List[Block]


class RunEnvelope(EnvelopeBase):
    outputs: List[Dict[str, Any]]


class JobPlanEnvelope(EnvelopeBase):
    """`job plan --json`. Carries diagnostics whether or not they are fatal.

    `job_id` is present even when the plan has errors: the plan is still
    written to disk, so a caller can fix the spec and re-plan while keeping
    a stable handle on the attempt.
    """

    job_id: Optional[str] = None
    spec_hash: Optional[str] = None
    plan_path: Optional[str] = None
    diagnostics: List[Dict[str, Any]] = []


class JobApplyRefusedEnvelope(EnvelopeBase):
    """`job apply --json` refusing a plan before assignment: the plan's
    errors or warnings, or the signed URLs that would expire too soon, as
    the same diagnostics `job plan` emits."""

    job_id: Optional[str] = None
    diagnostics: List[Dict[str, Any]] = []


class JobEnvelopeWrapper(EnvelopeBase):
    """`job apply|status|destroy --json`.

    `status` here is the CLI-transaction field -- whether this invocation
    worked -- and is deliberately NOT the job's verdict. A successful
    `job status` reporting a failed run is `status: ok`. The job's own
    outcome lives entirely inside `job`, with `done`/`ok` lifted to the top
    level so a poller does not have to recompute the predicates.
    """

    job: Dict[str, Any]
    done: bool
    ok: bool


class JobListEnvelope(EnvelopeBase):
    jobs: List[Dict[str, Any]]


class JobPruneEnvelope(EnvelopeBase):
    """`jobs prune --json`. `removed` is empty when `dry_run` is true."""

    dry_run: bool
    removed: List[Dict[str, Any]]
    skipped: List[Dict[str, Any]]

class ExecAsyncStarted(EnvelopeBase):
    pid: int
    log_path: str


class JobApplyAsyncStarted(EnvelopeBase):
    """`job apply --async`. `job_id` lets the caller poll `job status
    <job_id> --poll` without parsing it back out of `log_path`."""

    job_id: str
    pid: int
    log_path: str


class NewSessionEnvelope(EnvelopeBase):
    session: str
    endpoint: str
    variant: str
    accelerator: str
    machine_shape: str


class StopEnvelope(EnvelopeBase):
    session: str


class UsageEnvelope(EnvelopeBase):
    """`usage --json`. The envelope omits each accelerator list that
    Colab's response did not contain."""

    current_balance: float
    consumption_rate_hourly: float
    assignments_count: int
    eligible_gpus: Optional[List[str]] = None
    ineligible_gpus: Optional[List[str]] = None
    eligible_tpus: Optional[List[str]] = None


class SessionInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    endpoint: str
    accelerator: str
    variant: str
    # "STANDARD" or "HIGH_RAM" -- always knowable (SessionState defaults it;
    # server-side listed assignments carry machineShape), so required like
    # accelerator/variant rather than omit-when-unset.
    machine_shape: str
    status: Optional[str] = None
    last_execution_file: Optional[str] = None
    last_execution_cell: Optional[str] = None
    last_execution_time: Optional[str] = None
    exec_log_path: Optional[str] = None
    # Both None when there's no local record of a keep-alive daemon for
    # this session at all, or the recorded one is confirmed dead
    # (`pid_alive()`). `keep_alive_pid` set + `last_keep_alive_ping` still
    # None means "daemon is alive, hasn't completed a ping cycle yet".
    # Deliberately not an estimated time-until-idle-timeout -- nothing in
    # this codebase has ever measured Colab's actual idle-reap threshold.
    keep_alive_pid: Optional[int] = None
    last_keep_alive_ping: Optional[str] = None
    keep_alive_health: Optional[str] = None
    keep_alive_consecutive_failures: Optional[int] = None
    keep_alive_last_success_age_seconds: Optional[int] = None
    # Local retention risk only. The backend exposes no reclaim deadline, so
    # this deliberately does not claim that reclamation is imminent.
    keep_alive_retention_risk: Optional[str] = None


class PendingApiRuntimeInfo(BaseModel):
    """A Colab API runtime that `new` or `run --allocator api` recorded before
    its create request and that has no session record. The runtime may still
    exist; `stop -s <name>` deletes it."""

    model_config = ConfigDict(extra="forbid")

    name: str
    api_runtime: str
    accelerator: str
    variant: str
    machine_shape: str


class SessionListEnvelope(EnvelopeBase):
    """`sessions --json`, and `status --json` with no `-s` (the two
    commands' list-all output is structurally identical)."""

    sessions: List[SessionInfo]
    # `sessions --json` only; omitted when there are none.
    pending_api_runtimes: Optional[List[PendingApiRuntimeInfo]] = None


class StatusSingleEnvelope(EnvelopeBase):
    session: SessionInfo
