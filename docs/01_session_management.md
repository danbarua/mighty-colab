---
log:
2026-12-26: `new` and `run` accept `--allocator api`, which allocates the VM through the Colab API's create_runtime, as `job apply --allocator api` does (issue #100). Before the create request, the runtime name is written to sessions.json as a pending API runtime record, so a runtime whose allocation was interrupted can be found with `sessions` and deleted with `stop -s <name>`. Commands that connect to the kernel of such a session wait up to 60 s for the kernel websocket to open, instead of 10 s. Covered by `tests/test_allocator_api_sessions.py`, against a real `StateStore` and a fake Colab API client.

2026-12-26: `new` and `run` with `--allocator api` hold a per-session lock file from before the pending record is written until the session record is written. While the lock is held, `stop -s <name>` deletes no runtime and exits 1 with reason `allocation_in_progress`. `stop` reads the session record and the pending record in one read, and removes the session record only if it still has the endpoint that `stop` released. `StateStore` and `SettingsStore` write each file to a temporary file and rename it over the original, so a failed write keeps the previous contents.

2026-12-27: While an API allocation holds the lock, `stop -s <name>` also releases no session record of that name, because the allocation writes its session record before it starts the keep-alive daemon and releases the lock. The lock file is placed next to the file that `sessions.json` resolves to, so a symlinked `sessions.json` and its target share one lock.

2026-12-28: The lock file's name is the SHA-256 of the resolved `sessions.json` path and the session name. Two state files in one directory, selected with `--config`, no longer share the lock of a session name.

2026-12-26: While a Colab API create operation runs, `runtimes.get` returns 404 for its runtime and a delete does nothing; the runtime appears when the operation finishes (`docs/job/chronology.md`, 2026-12-26). A deletion is now confirmed only when `operations.list` has no unfinished create for the runtime. The cleanup after a failed allocation waits up to 120 s for an unfinished create, and `stop -s <name>` exits 1 with reason `api_runtime_create_in_progress` while one runs.

2026-10-06: `new`, `run` and `job apply` accept `--no-keepalive`, which sends no pre-flight ping and starts no keep-alive daemon; the session records `keep_alive_disabled`, and `sessions`/`status` report its keep-alive as `disabled`. Upstream removed its keep-alive pings on 2026-09-25 (googlecolab/google-colab-cli#144). Three CPU jobs with a 180-minute idle workload kept their VMs for the whole run: one with keep-alive off and nothing reading the VM, one with keep-alive off and `apply` polling, and one with the daemon running (`integration/soak_job_keep_alive`). GPU VMs were not tested. `mighty-colab usage` (a port of upstream's `colab usage`) shows the account's compute-unit balance and hourly rate.

2026-09-13: Fixed [#10](https://github.com/danbarua/mighty-colab/issues/10): `sessions` and `status` now expose per-session keep-alive health in human and JSON output. The persisted consecutive-failure count increments for every failed pre-flight or daemon ping and resets after success; the summary reports last-success age and a local retention risk. It deliberately does not emit a reclamation-imminent claim because Colab exposes no deadline and the repository has not measured one. One live OAuth CPU session reported `healthy`, zero failures, and `normal` risk in both output modes; after terminating that session's daemon, JSON reported `stopped` and `elevated`, and the assignment was then released.

2026-09-13: All assignment control-plane requests now have explicit connect/read deadlines. The GET and POST phases of `assign` and `unassign`, plus `list_assignments`, use the shared `(10, 30)` second Requests timeout. Timeout exceptions propagate instead of being translated into assignment loss. Known-answer tests cover both successful wire calls and stalled mutation POSTs; a live ADC CPU `new` and `stop` both completed successfully, after which no assignment remained.

2026-09-13: A proxy 401/404 no longer deletes a local session binding without server confirmation. `State.prune_session()` lists current assignments, refreshes the saved proxy token and URL when the endpoint still exists, retains the binding when the confirmation request fails, and removes local state only when absence is confirmed. `sync_sessions()` passes its existing absence proof instead of issuing a duplicate list request. Human output distinguishes confirmed loss from retained state; JSON uses `session_access_failed` when the binding remains. `run --keep` and `console` also track reconciliation through their `finally` blocks: confirmed pruning is never resurrected, while retained sessions clear `running` on the freshly stored object instead of overw…

2026-09-13: `status` now labels its busy/idle value `LAST-KNOWN-LOCAL`. The value comes from the local `SessionState.running` marker after backend assignment reconciliation; it does not query the VM and must not be interpreted as current kernel activity. Both plain-text and `--json` output use the same explicit label. Verified against a live CPU session in both output modes.

2026-08-12: `new`/`run`'s `assign()` failure now logs an `assign_error` history event (`status_code`/`error_type`/`error`/`response_body`/`variant`/`accelerator`) -- previously it left zero trace in session history, unlike keep-alive's own error path (`keep_alive_error`), which always logged. New shared helper `client.response_body_if_json(e)`: `response_body` is only ever included when `Content-Type` actually says JSON. Colab's error surfaces turned out to be genuinely inconsistent by endpoint -- confirmed live: `assign`'s 400 rejection is Google's generic frontend HTML error page, verbatim `<b>400.</b> That's an error. That's all we know.`, while keep-alive's scope-missing 403 carries an XSSI-prefixed JSON array with a real `google.rpc.Status`/`DebugInfo` payload (see existing test fixture in `test_keep_alive.py`). The two facts together settle the "should assign failure carry a capacity-vs-quota reason" question raised after today's earlier `accelerator_rejected` investigation: no, the body genuinely carries zero diagnostic content for that specific error, re-confirmed by a fresh live probe rather than trusting the old note -- but the fix wasn't "give up," it was "stop assuming logging is worthless everywhere just because it's worthless *here*," which is what `assign_error`'s history logging (and the content-type gate now protecting keep-alive's own long-standing unconditional body logging too) actually does: real detail kept when it's genuinely there, HTML never written into a JSONL file. `tests/test_response_body_if_json.py` (7 cases, incl. XSSI-prefix stripping, malformed-headers fail-closed), `tests/test_new_json.py`, `tests/test_run_json.py`. Verified live: a real H100 `new` rejection produced a matching `assign_error` history record with `response_body: null`.

2026-08-12: `sessions --json`/`status --json` now surface keep-alive status per session: `keep_alive_pid` (the daemon's pid, only when currently confirmed alive via the existing `pid_alive()` probe -- not just "was one ever spawned", since a crashed daemon's stale pid was never reaped from local state) and `last_keep_alive_ping` (ISO8601 UTC timestamp of the last successful ping). Both are omitted, not `null`, when unset -- matching every other optional field in this interface (`reason`, `exec_log_path`, `last_execution_*`). Deliberately does NOT report an estimated time-until-idle-timeout: nothing in this codebase has ever measured Colab's actual idle-reap threshold (the "~90 minutes" figure a few paragraphs below is undocumented prose, not something this CLI has verified), so only what's actually been observed is surfaced. `SessionState` gained one new field, `last_keep_alive_ping`, written at both places a ping can succeed -- the synchronous pre-flight in `new`/`run` (so the first data point exists immediately at session creation, not after waiting up to 60s for the daemon's own first tick) and each successful tick of the daemon loop itself, which previously reset two in-memory counters on success and left no trace anywhere that it was still working. Plain-text `sessions`/`status` output is untouched (an upstream merge touching the same display code was imminent, so this was deliberately scoped to `--json` only -- the harder, devops-y audience that wants the detail). Live-verified against a real, independently-running keep-alive daemon (`bonsai-2026`'s `gauge2a-gpu`): the reported `keep_alive_pid` matched the daemon's actual pid from its own `keep_alive_started` history event exactly.

2026-08-12: Extended `--json` (see `docs/02_execution_and_interactive.md`'s 2026-08-12 entry for the flag's original design) to `new`/`stop`/`sessions`/`status`. `new --json` returns `session`/`endpoint`/`variant`/`accelerator` on success, plus three failure reasons: `accelerator_rejected` (400 + accelerator requested -- confirmed live the response body is Google's generic frontend error page, not structured JSON, so one honest reason code rather than a guessed quota-vs-entitlement split), `auth_scope_missing` (403 during the keep-alive preflight), and `new_failed` as a catch-all. `stop --json` on an absent session stays `status="ok", reason="already_stopped"` (idempotent by design, matching the exact example the consumer agent behind this design gave); a genuine unassign failure is `status="error", reason="unassign_failed"`. `sessions --json` and `status --json` (with no `-s`) return a `sessions: [...]` list; empty is `ok`, not an error. The one deliberate behavior divergence: `status --json -s <missing>` now reports `status="error", reason="session_not_found"` and exits non-zero, diverging from the plain-text path's exit-0 no-op -- `status` is a query command, and this opts into the design principle already recorded in `docs/AGENT_USABILITY_LEARNINGS.md` ("query commands should error on 'not found'; desired-state commands like `stop` should not"), without changing the non-`--json` behavior anything might already depend on. Every error envelope also carries `http_status: Optional[int]`, an honest pass-through of the backend's raw HTTP status code alongside `reason` -- threaded into the existing `exec`/`run` `session_lost` reason too, which collapses 404 and 401 (session gone vs. auth expired) into one reason. New live integration test: `integration/repro_json_jq_lifecycle/`, a full session lifecycle composed entirely with `jq` against real `--json` output.

2026-08-09: [upstream] Added `--high-mem` to `colab new`, `colab run`, and `colab ssh` (auto-create). Assign requests now send `shape=hm` when high-RAM is requested; `colab sessions` and `colab status` display machine shape.
2026-06-15: Switched the keep-alive daemon from the `colab.pa.googleapis.com` `RuntimeService/KeepAliveAssignment` RPC to a Tunnel Frontend HTTP ping (`GET /tun/m/<endpoint>/keep-alive/` with `X-Colab-Tunnel: Google`) on `colab.research.google.com`. The RPC required `serviceusage` consumer access to Colab's internal project `1014160490159`, which ordinary user accounts lack, so every external user hit HTTP 403 `USER_PROJECT_DENIED` and their CLI sessions were idle-pruned within minutes (issue #14). Reproduced live with a third-party account; verified the tunnel ping is accepted by the same bearer-token credential that already works for `assign`. A `ReadTimeout` on the ping is treated as success (TFE records activity before forwarding to the often-non-responding VM). Generalized the pre-flight remediation messaging away from the now-irrelevant `colaboratory`/`pa.googleapis.com` framing, and removed the dead grpc-web client-registry/API-key code.
2026-06-10: Replaced the POSIX-only `fcntl.flock` file locking in `_LockedFileStore` with the cross-platform `filelock` library (reported broken on Windows). Reads use `ReadWriteLock.read_lock()` (shared) and writes use `write_lock()` (exclusive), preserving the original `LOCK_SH`/`LOCK_EX` semantics. The lock is constructed with `is_singleton=False` so two `StateStore` instances for the same path in one process don't collapse into a single reentrant lock (which would raise `RuntimeError` on multi-threaded write contention). Added shared-read, cross-process exclusion, and multi-thread/multi-process regression tests.
---

# Design: Session Management (`new`, `status`, `stop`, `sessions`)

## Overview
Session management involves interacting with the Colab backend to allocate, monitor, and terminate runtimes.

## Runtime Parameters

The `colab new` command supports selecting specific hardware and runtime environments. Based on the `tpu-v5e1.har` trace and `colab-agent` source code, the following parameters and values are identified:

### 1. Variants (`variant`)
Defines the general class of hardware requested.
- `DEFAULT`: Standard CPU-based runtime.
- `GPU`: Request a GPU-accelerated runtime.
- `TPU`: Request a TPU-accelerated runtime.

### 2. Accelerators (`accelerator`)
Defines the specific hardware model.
- **None**: For `DEFAULT` variant.
- **GPU Accelerators**:
    - `T4`: NVIDIA T4 (standard free-tier GPU).
    - `L4`: NVIDIA L4 (cost-effective modern GPU).
    - `A100`: NVIDIA A100 (high-performance GPU).
    - `H100`: NVIDIA H100 (latest-gen performance GPU).
- **TPU Accelerators**:
    - `V2-8`: TPU v2 (8 cores).
    - `V5E1`: TPU v5e (1 core, optimized for inference/efficient training).
    - `V6E1`: TPU v6e (1 core, high performance).

### 3. Machine shape (`shape`)
Defines the RAM profile for runtimes that support a choice (CPU, T4, A100, etc.).
- `STANDARD` (default): omit the `shape` query param on assign.
- `HIGH_RAM`: send `shape=hm` on assign (requires Colab Pro/Pro+ entitlement).

Accelerators with only one shape (L4, v5e1, v6e1) ignore `--high-mem`.

### 4. CLI Mapping
The CLI maps user flags to these backend parameters:
- `colab new my-session` -> `variant=DEFAULT`, `accelerator=NONE`
- `colab new my-session --gpu=L4` -> `variant=GPU`, `accelerator=L4`
- `colab new my-session --tpu=v5e1` -> `variant=TPU`, `accelerator=V5E1`
- `colab new my-session --high-mem` -> adds `shape=hm` (when supported)
- `colab new my-session --gpu A100 --high-mem` -> `variant=GPU`, `accelerator=A100`, `shape=hm`

## Approach

### 1. New Session (`colab new`)
- **API**: `GET https://colab.sandbox.google.com/tun/m/assign` (based on HAR).
- **Parameters**:
    - `nbh`: Notebook hash. Generated from a unique UUID per CLI session/client instance, transformed to web-safe base64 with specific padding (44 characters total).
    - `nsa`: 1 (Standard flag observed in browser traces, typically for "next-gen session architecture").
    - `variant`: Selected from the list above.
    - `accelerator`: Selected from the list above.
- **Timeouts**: the assign GET and POST each have a 10 s connect timeout and a read timeout that `--assign-timeout SECONDS` sets on `new`, `run` and `job apply`:
    - The default is 30 s; the minimum is 1 s.
    - The read timeout is the longest wait for the server's response to one request, so one assign can take up to twice the value.
    - `unassign`, `list_assignments` and `get_ccu_info` keep `(10, 30)`. The keep-alive ping keeps its 10 s timeout, because there a `ReadTimeout` counts as success.
    - A `ReadTimeout` is recorded in the `assign_error` history event with the `assign_timeout` that was used. In `job apply`, a provision phase with a timed-out assign adds a hint to raise `--assign-timeout`.
- **State Persistence**: The response contains a `token` and potentially a backend URL or identifier. We will store this in a local JSON file (default `~/.config/colab-cli/sessions.json`).
    - Format: `{ "session_name": { "token": "...", "backend_url": "...", "hardware": "..." } }`

### 1a. Allocating through the Colab API (`new --allocator api`, `run --allocator api`)
`--allocator` chooses how `new` and `run` allocate the VM. The values and the quota project are the same as for `job apply` (see `docs/job/usage.md`):

| Value | Request |
|---|---|
| `tunnel` (default) | `POST /tun/m/assign`, as described above |
| `api` | `POST /v1beta/runtimes` on colaboratory.googleapis.com, the Colab API's create_runtime |

`new`, `run` and `adopt` refuse a session name that starts with `pending-api-runtime:`, with either allocator. The command exits 1 with reason `invalid_session_name` before any request, because such a name would share its `sessions.json` key with a pending record (step 4 below).

With `api`, `new` and `run` do the following:

1. They resolve the quota project from `GOOGLE_CLOUD_QUOTA_PROJECT` or `"quota_project"` in `settings.json`. Without one, the command exits 1 with reason `quota_project_missing` before any request.
2. They take the session's API allocation lock (`StateStore.api_allocation_lock`), a file in the `api-allocation-locks` directory whose name is the SHA-256 of the resolved `sessions.json` path and the session name, so two state files in one directory (`--config`) have separate locks. The directory is next to the file that the `sessions.json` path resolves to, so a symlinked `sessions.json` and its target give the same lock file. They wait up to 2 s for it. When another process still holds the lock after that wait, the command exits 1 with reason `allocation_in_progress` before any request. The lock is held until step 6 is done, or until the allocation has failed and the cleanup below is done. The operating system releases the lock when the process exits.
3. They look up the runtime spec in `GET /v1beta/runtimespecs`. An accelerator the account is not eligible for exits 1 with reason `accelerator_rejected`, and the envelope's `message` lists the eligible specs. Nothing is created.
4. They write a pending API runtime record to `sessions.json`, then send the create request. The record is a `SessionState` with `api_runtime` set to the runtime name (`runtimes/mc-<id>`) and an empty token, URL and endpoint. It is stored under the key `pending-api-runtime:<session name>`, so a pending record for `new -s foo` does not replace an existing session `foo`. If the session name already has a pending record, the command exits 1 with reason `pending_api_runtime_exists` and creates nothing; the existing record is kept, so `stop -s <name>` can still delete its runtime.
5. They find the runtime in the tunnel assignment listing by its proxy URL. The pending record stays through the keep-alive pre-flight ping, so an interrupt there leaves a record that `stop -s <name>` can use.
6. They write the session record, which stores `api_runtime`. The same write removes the pending record (`StateStore.add` removes a pending record of the same session name only when it names the same runtime). Unless `--no-keepalive` is given, they then start the keep-alive daemon and write its PID to the session record. Then they release the lock. From here the session behaves as a tunnel allocation: `exec`, keep-alive and `stop` use the tunnel endpoint.

If the keep-alive pre-flight fails with a missing OAuth scope (reason `auth_scope_missing`), the VM is unassigned. The pending record is removed only when the unassign succeeds. Otherwise the record is kept and stderr names the runtime and `stop -s <name>`. A tunnel allocation in the same case reports a failed unassign on stderr and names `adopt <endpoint>`.

If the create request or the listing lookup fails, the runtime is deleted. While a create operation runs, `runtimes.get` returns 404 for its runtime and a delete does nothing; the runtime exists once the operation is done. The cleanup therefore reads `operations.list` first. When it lists an unfinished create for the runtime (the operation's `metadata.runtime` is the runtime name), the cleanup waits up to 120 s (`colab_api.CLEANUP_CREATE_WAIT_SECONDS`) for the create to finish, and stderr says so. Then it deletes the runtime, and a `runtimes.get` that returns 404 confirms that it is gone:

- When the delete is confirmed, the pending record is removed if it still names this runtime. A record that names another runtime, written by a later allocation of the same session name, is kept with a WARNING. The command exits 1 with reason `new_failed` (`new`) or `assign_failed` (`run`); for a Colab API error, the envelope's `message` carries the google.rpc status and ErrorInfo reason.
- When the delete is not confirmed, the pending record is kept, and stderr names the runtime and `stop -s <name>`. A create that is still unfinished after the 120 s wait leaves the delete unconfirmed.
- An interrupt (Ctrl-C) during the create starts the same cleanup, and the pending record is removed only when the delete is confirmed. A second interrupt during the 120 s wait ends the wait; the pending record is then kept.

The `assign_error` history event of a failed API allocation records `allocator`, `api_status`, `api_reason`, `api_runtime` and `api_runtime_deleted`, in addition to the tunnel fields.

Every command that connects to the kernel of a session whose record has `api_runtime` set waits up to 60 s for the kernel websocket to open (`runtime.KERNEL_CONNECT_TIMEOUT`, chosen by `runtime.kernel_connect_timeout`). These commands are `run`, `exec`, `exec-async` (through its child `exec`), `repl`, `restart-kernel`, `install`, `reinstall`, `drivemount` and `sync`. Websockets on API-created VMs have taken 14.9 to 38.5 s to open (issue #102). The session record of a job allocated with `job apply --allocator api` (`job-<id>`) also stores `api_runtime`. A session allocated through the tunnel keeps the vendored client's 10 s wait, and so does a session attached with `adopt`, because its record has no `api_runtime`.

A record is a pending record only when its key starts with `pending-api-runtime:` and it has `api_runtime` and no endpoint. A record with an endpoint under such a key is a session whose name has the prefix, which a CLI version before this change could create. `StateStore.get` and `StateStore.list` do not return pending records, so `sync_sessions` never prunes them and session resolution never selects them. `stop` without `-s` therefore cannot find a pending record; pass the session name. A CLI version older than this change loads a pending record as a session with an empty endpoint: its `sync_sessions` can prune the record, and a write by that version drops `api_runtime` from every record.

### 2. Session Status (`colab status`)
- **Source**: The local `SessionState.running` marker, after `sync_sessions()` reconciles whether the assignment still exists on the backend. The command does not query the VM or kernel for activity.
- **Output Contract**: Plain-text and `--json` status values are prefixed `LAST-KNOWN-LOCAL` (for example, `LAST-KNOWN-LOCAL IDLE` or `LAST-KNOWN-LOCAL BUSY (exec.py)`). `BUSY` means a CLI-started command recorded itself locally; `IDLE` means no such local marker exists. Neither value claims current remote execution state.

### 3. Stop Session (`colab stop`)
- **API**: `POST https://colab.sandbox.google.com/tun/m/unassign/<endpoint>` (based on `tpu-v5e1-unassign.har`).
- **Flow**:
    1.  Perform a `GET` request to the unassign URL to obtain a fresh XSRF token.
    2.  Perform a `POST` request to the same URL with the `X-Goog-Colab-Token` header.
- **Parameters**:
    - `authuser`: 0.
    - `<endpoint>`: The unique session identifier returned during assignment (e.g., `tpu-v5e1-s-kkb-...`).
- **Cleanup**: Remove the session from the local state file upon successful 204 response.
- **Reading the records**: `stop` takes the session's API allocation lock (section 1a, step 2), waiting up to 2 s, and reads the session record and the pending API runtime record in one read (`StateStore.session_and_pending`). It releases the lock before it releases the VM. A `new` or `run --allocator api` holds the lock for its whole allocation, so a held lock means that the pending record names a runtime whose create request may not have been sent yet. In that case `stop` releases no VM, deletes no runtime, and exits 1 with reason `allocation_in_progress`. A session record of the same name is not released either, because it can be the record that the allocation has just written. Retry `stop -s <name>` after the allocating command exits.
- **Removing the session record**: after the unassign, the session record is removed only if it still has the endpoint that `stop` released (`StateStore.remove(name, endpoint=...)`). A record with another endpoint, written by a `new -s <name>` that finished during the unassign, is kept with a WARNING, and stderr says that `sessions` lists it.
- **Pending API runtime record**: when `sessions.json` holds a pending API runtime record for the session name (section 1a), `stop -s <name>` deletes that runtime with the Colab API and confirms with `runtimes.get` that it is gone. When a session record of the same name also exists, `stop` releases that session first, so a failed delete of the pending runtime does not keep the session's VM allocated. The outcomes of the delete:
    - Confirmed: the record is removed if it still names the deleted runtime, and an `api_runtime_deleted` history event is logged with `record_removal`: `removed`, `absent` (another `stop` removed the record first) or `replaced`. A record that a later allocation replaced while the delete ran is kept, and stderr says so. With no session record of that name, the command exits 0 with reason `api_runtime_deleted`.
    - Not confirmed: the record is kept and the command exits 1 with reason `api_runtime_delete_failed`.
    - Create still running: when `operations.list` has an unfinished create for the runtime, `stop` deletes nothing, keeps the record and exits 1 with reason `api_runtime_create_in_progress`. This happens when the allocating process exited after it sent the create request: the lock is free, but Colab is still creating the runtime. Retry `stop -s <name>` after the create finishes.
    - No quota project: the record is kept and the command exits 1 with reason `quota_project_missing`.

### 4. Session Listing (`colab sessions`)
- **API**: `GET https://colab.research.google.com/tun/m/assignments` (based on `colab-agent` implementation).
- **Function**: Lists all active VM assignments for the user. This is useful for synchronizing local state with actual backend sessions.
- **Pending API runtimes**: `sessions` also lists the pending API runtime records (section 1a) on stderr. With `--json`, the envelope's `pending_api_runtimes` array has one object per record with `name`, `api_runtime`, `accelerator`, `variant` and `machine_shape`. The field is omitted when there are no pending records.

### 5. Keep-Alive Protocol
Colab can delete inactive VMs, so the CLI implements a background keep-alive mechanism. Colab does not expose a reclamation deadline, and this repository has not measured one.
- **Daemon Process**: Since the CLI is a fire-and-forget tool, `colab new` spawns a detached background process running a hidden `keep-alive` command.
- **Tunnel ping**: Every 60 seconds, the daemon issues `GET https://colab.research.google.com/tun/m/<endpoint>/keep-alive/` with the header `X-Colab-Tunnel: Google`, authenticated with the user's own Gaia bearer token (the same credential and host used for `/tun/m/assign`). The Tunnel Frontend (TFE) records `LastActiveTime` before forwarding the request, which refreshes the idle timer. This matches the official `colab-vscode` extension's `sendKeepAlive`. TFE notes the activity on arrival and then forwards to the VM, which often does not answer on this path — so the request commonly read-times-out even though the keep-alive succeeded; a `ReadTimeout` is therefore treated as success, while genuine HTTP errors (e.g. 404 for a deleted assignment) propagate.
  - **Why not the RuntimeService RPC**: The previous implementation called `google.internal.colab.v1.RuntimeService/KeepAliveAssignment` at `colab.pa.googleapis.com` with `X-Goog-User-Project: 1014160490159`. That path requires the caller to be a `serviceusage` consumer of Colab's internal project `1014160490159`, which no ordinary user account is — so it returned HTTP 403 `USER_PROJECT_DENIED` for every external user, causing CLI sessions to be idle-pruned within minutes (issue #14). Dropping the header instead produced HTTP 400 `CONSUMER_INVALID` (public API-key project ≠ bearer-token quota project). The browser only succeeds because it rides the user's `google.com` cookie through an internal cookie-proxy (`colab.clients6.google.com`), which a headless bearer-token client cannot use. The TFE tunnel ping needs no project entitlement and works for any account that can assign a VM.
- **Pre-flight (`colab new`, `colab run`, `colab adopt --keep-alive`, and `colab job apply`)**: Each workflow pings once before spawning its daemon. A 403 `SCOPE_NOT_PERMITTED` aborts; workflows that created the assignment unassign it, while `adopt` leaves its pre-existing assignment intact. Other failures are tolerated, persisted as the first consecutive failure, and retried by the daemon. A success records the first `last_keep_alive_ping` and resets the counter.
- **Switching it off (`--no-keepalive`)**: `new`, `run` and `job apply` accept `--no-keepalive` (alias `--no-keep-alive`). No pre-flight ping is sent and no daemon is started; the session records `keep_alive_disabled`, `sessions` and `status` report it as `disabled`, and `job status` does not respawn a daemon for such a job. Upstream google-colab-cli removed its keep-alive pings on 2026-09-25 (googlecolab/google-colab-cli#144), saying the `/keep-alive` ping is now a no-op and "runtimes are automatically kept alive by the backend based on kernel activities and active connections". `integration/soak_job_keep_alive` measures whether an idle job's VM stays assigned without it.
- **Health summary**: `sessions` and `status` show the same human/JSON state derived from local facts: `healthy` (alive daemon, last ping succeeded, no failures), `starting` (alive, no completed ping), `transient_failure` (one or two failures), `degraded` (three or more failures), `stopped` (configured daemon is dead), or `disabled` (no daemon configured, including a session created with `--no-keepalive`). JSON fields are `keep_alive_health`, `keep_alive_consecutive_failures`, optional `keep_alive_last_success_age_seconds`, and `keep_alive_retention_risk` (`normal`, `elevated`, or `unknown`). `normal` requires an observed prior success. Orphaned server assignments omit these local-only fields. `elevated` means the local mechanism needs attention; it does not mean reclamation is known to be imminent.
- **Structured logging**: The daemon emits `keep_alive_started` (with `pid`, `endpoint`), one `keep_alive_error` per failed iteration (with `status_code`, `error_type`, truncated `error`, `response_body`, `iteration`, `consecutive_4xx`, and `consecutive_failures`), and `keep_alive_stopped` (with `reason`, `iterations`, `duration_seconds`, optional `last_error`, optional `expected_endpoint`/`actual_endpoint`). All three are rendered specially by `colab log` so users get diagnostic context without parsing JSONL by hand.
- **Termination**:
    - **Explicit**: `colab stop` terminates the daemon using its stored PID.
    - **Implicit**: If a session is pruned (e.g., during `sync_sessions`), its daemon is also terminated.
    - **Safety Fallback**: The daemon automatically terminates after 24 hours to prevent permanent zombie processes.
    - **State Check**: The daemon periodically verifies that its session still exists in the local state store; if missing, it exits.
    - **Repeated 4xx**: After two consecutive 4xx responses, the daemon exits with `reason=consecutive_4xx_errors`. With the TFE tunnel ping, a normal read-timeout is not counted as a 4xx (it is treated as success), so this branch is now reached only by genuine HTTP errors such as a 404 for a deleted/expired assignment.

## Assignment Reconciliation and Proxy Credentials

`sync_sessions()` lists server assignments and prunes local entries whose endpoints are confirmed absent. Proxy 401/404 responses are not independent proof of assignment loss because `RuntimeProxyInfo.token` expires. Terminal-error handlers therefore call the same guarded `State.prune_session()` path: it lists assignments, replaces the persisted token and URL when the endpoint survives, and retains the binding when the list request is inconclusive. Only a successful list response that omits the endpoint permits deletion. A retained JSON failure uses `reason="session_access_failed"`; `reason="session_lost"` is reserved for confirmed absence.

## TODO / Future Work
- **Resource Usage**: Add real-time resource usage (CPU/RAM/GPU) to the `status` output by executing a diagnostic snippet on the VM.

## Implementation Details
- **Authentication**: Uses `google-auth-oauthlib` to perform a local server OAuth flow.
- **Global Flags**:
    - `-c`, `--client-oauth-config`: Path to the client secrets JSON file (default: `~/.colab-cli-oauth-config.json`).
    - `--config`: Path to the session state JSON file (default: `~/.config/colab-cli/sessions.json`).
- **Token Storage**: Credentials are persisted to `~/.config/colab-cli/token.json` after the initial flow. The file is written with mode 0600, in a directory kept at 0700. An existing `token.json` with group or other access is changed to 0600 each time it is loaded, and a WARNING names the old mode.
- Use `requests` for robust HTTP interactions and `pydantic` for schema validation.
- Handle authentication headers (likely `Authorization: Bearer <token>` or cookies).

### State Persistence & File Locking
- **Stores**: `StateStore` (`sessions.json`) and `SettingsStore` (`settings.json`) both derive from `_LockedFileStore`, which guards concurrent access across independent `colab` invocations and the detached keep-alive daemon.
- **Cross-platform locking**: Locking uses the [`filelock`](https://pypi.org/project/filelock/) library rather than `fcntl.flock`. `fcntl` is POSIX-only and is unavailable on Windows, so the original implementation crashed on import there. `filelock` provides the same advisory cross-process locking on Linux, macOS, and Windows.
- **Shared vs. exclusive**: Each store owns a `filelock.ReadWriteLock` bound to a sidecar file (`<path>.lock`). Reads acquire `read_lock()` (shared — multiple concurrent readers allowed) and writes acquire `write_lock()` (exclusive). This preserves the `LOCK_SH`/`LOCK_EX` distinction of the previous `fcntl` implementation.
- **`is_singleton=False`**: The `ReadWriteLock` is created with `is_singleton=False`. With `filelock`'s default (`True`), two `ReadWriteLock` objects for the same path *within a single process* are deduplicated into one reentrant lock; its reentrancy guard then raises `RuntimeError` when two threads each construct their own `StateStore` and contend for the write lock. Disabling the singleton registry makes each store's lock independent so they serialize via the underlying file lock instead.

## Testing Strategy
TDD is mandatory for all session management features.

### 1. Mock Assignment API
- **Test Case**: Verify `colab new` correctly parses a `PostAssignmentResponse` and stores it in the local `StateStore`.
- **Test Case**: Verify `colab stop` sends a `POST` request with the correct XSRF token to the unassign endpoint.
- **Test Case**: Verify that the path provided via `-c` is correctly passed to the authentication flow.
- **Mocking**: Use `unittest.mock` to intercept `requests.Session.request` and return simulated XSSI-prefixed JSON payloads matching the HAR traces.

### 2. State Store Validation
- **Test Case**: Verify `StateStore` correctly handles file locking and multiple concurrent reads/writes.
- **Test Case**: Verify `--config` override correctly directs all operations to the specified file path.
- **Test Case (cross-platform locking)**: Verify the store locks via `filelock.ReadWriteLock` on the `<path>.lock` sidecar and does not import the POSIX-only `fcntl`.
- **Test Case (shared/exclusive semantics)**: Verify reads go through `read_lock()` and writes through `write_lock()`.
- **Test Case (cross-process exclusion)**: Hold the write lock from a separate process and confirm the store's in-process write blocks until release.
- **Test Case (concurrent readers)**: Hold a read lock from a separate process and confirm the store can still complete a read concurrently.
- **Test Case (multi-thread regression)**: Two `StateStore` instances writing from different threads must serialize without raising `RuntimeError` (guards the `is_singleton=False` choice).
