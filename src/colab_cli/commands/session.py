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

import datetime
import os
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, Optional
import typer
from typing_extensions import Annotated

from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    HIGH_MEM_ONLY_ACCELERATORS,
    Shape,
    Variant,
    resolve_assign_shape,
    response_body_if_json,
    shape_display_label,
)
from colab_cli.colab_api import Allocator
from colab_cli.commands.allocation import (
    API_ALLOCATION_LOCK_WAIT_SECONDS,
    allocate_vm,
    api_allocator_for,
    exit_allocation_in_progress,
    exit_if_reserved_session_name,
    holding_api_allocation_lock,
    release_after_failed_preflight,
)
from colab_cli.commands.options import (
    AllocatorOption,
    AssignTimeoutOption,
    DEFAULT_ASSIGN_TIMEOUT,
)
from colab_cli.utils import get_status_code
from colab_cli.state import RecordRemoval, SessionState
from colab_cli.runtime import ColabRuntime, kernel_connect_timeout


# Three consecutive local ping failures are enough to make a daemon
# actionable without pretending to know Colab's server-side idle deadline.
KEEP_ALIVE_DEGRADED_AFTER_FAILURES = 3

def _is_scope_error(e: Exception) -> bool:
    """True if a ColabRequestError's response body indicates a missing OAuth scope.

    The frontend returns a `google.rpc.Status` with `code=7` (PERMISSION_DENIED)
    and a `DebugInfo` payload mentioning `SCOPE_NOT_PERMITTED` /
    "insufficient authentication scopes". Match on either substring so we
    don't depend on the exact wording of one of them.
    """
    body = getattr(e, "response_body", None) or ""
    body_str = str(body)
    return (
        "SCOPE_NOT_PERMITTED" in body_str
        or "insufficient authentication scopes" in body_str
    )


def _scope_remediation_message(provider) -> str:
    """User-facing remediation hint, tailored per auth provider.

    Keep-alive is a Tunnel Frontend ping against the Colab session backend
    (colab.research.google.com), authenticated with the user's own Gaia bearer
    token — the same credential and host used to assign the VM. A missing-scope
    error here is rare (assignment would normally have failed first), but if it
    happens the fix is to re-authenticate with the standard Colab scopes.
    """
    # Importing locally to avoid a circular import at module load time.
    from colab_cli.auth import AuthProvider

    common = (
        "Keeping the session alive requires valid Colab credentials for "
        "colab.research.google.com."
    )
    if provider == AuthProvider.ADC:
        return (
            f"{common}\n"
            "Re-authenticate ADC with the standard Colab scopes (the "
            "cloud-platform and openid scopes are required by gcloud itself):\n"
            "  gcloud auth application-default login \\\n"
            "      --scopes=openid,"
            "https://www.googleapis.com/auth/cloud-platform,"
            "https://www.googleapis.com/auth/userinfo.email,"
            "https://www.googleapis.com/auth/colaboratory\n"
            "Then re-run `colab new`."
        )
    # OAuth2 (and any future provider) fallback.
    return (
        f"{common}\n"
        "Delete the cached token at ~/.config/colab-cli/token.json and "
        "re-run `colab new` to trigger a fresh consent flow."
    )


def _hardware_label(accelerator: str) -> str:
    """`NONE` -> `CPU`; everything else passes through."""
    return "CPU" if accelerator == "NONE" else accelerator


def _format_session_line(
    name: str,
    endpoint: str,
    accelerator: str,
    variant: str,
    status: Optional[str] = None,
    machine_shape: Optional[str] = None,
) -> str:
    """Single source of truth for session display lines.

    Format: ``[name] endpoint | Hardware: X | Shape: Y | Variant: Z[ | Status: W]``.
    Use ``"?"`` as the name for orphaned server-side assignments with no local
    state.
    """
    parts = [
        f"[{name}] {endpoint}",
        f"Hardware: {_hardware_label(accelerator)}",
        f"Shape: {shape_display_label(machine_shape)}",
        f"Variant: {variant}",
    ]
    if status is not None:
        parts.append(f"Status: {status}")
    return " | ".join(parts)


def _record_keep_alive_success(session: SessionState) -> None:
    session.keep_alive_consecutive_failures = 0
    session.last_keep_alive_ping = datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat()


def _record_keep_alive_failure(session: SessionState) -> None:
    session.keep_alive_consecutive_failures += 1


def _keep_alive_summary(
    session: SessionState,
    *,
    daemon_alive: Optional[bool] = None,
    now: Optional[datetime.datetime] = None,
) -> dict[str, object]:
    """Return local keep-alive health without guessing a reclaim deadline."""
    from colab_cli.common import pid_alive

    recorded_failures = session.keep_alive_consecutive_failures
    failures = (
        max(0, recorded_failures) if isinstance(recorded_failures, int) else 0
    )
    if daemon_alive is None:
        daemon_alive = bool(
            session.keep_alive_pid and pid_alive(session.keep_alive_pid)
        )

    if session.keep_alive_pid is None:
        health, retention_risk = "disabled", "elevated"
    elif not daemon_alive:
        health, retention_risk = "stopped", "elevated"
    elif failures >= KEEP_ALIVE_DEGRADED_AFTER_FAILURES:
        health, retention_risk = "degraded", "elevated"
    elif failures:
        retention_risk = (
            "normal" if session.last_keep_alive_ping is not None else "unknown"
        )
        health = "transient_failure"
    elif session.last_keep_alive_ping is None:
        health, retention_risk = "starting", "unknown"
    else:
        health, retention_risk = "healthy", "normal"

    summary: dict[str, object] = {
        "keep_alive_health": health,
        "keep_alive_consecutive_failures": failures,
        "keep_alive_retention_risk": retention_risk,
    }
    if session.last_keep_alive_ping is not None:
        try:
            last_success = datetime.datetime.fromisoformat(
                session.last_keep_alive_ping
            )
            if last_success.tzinfo is None:
                last_success = last_success.replace(tzinfo=datetime.timezone.utc)
            current_time = now or datetime.datetime.now(datetime.timezone.utc)
            summary["keep_alive_last_success_age_seconds"] = max(
                0, int((current_time - last_success).total_seconds())
            )
        except (TypeError, ValueError):
            pass
    return summary


def _format_keep_alive_summary(summary: dict[str, object]) -> str:
    health = str(summary["keep_alive_health"]).upper()
    failures = summary["keep_alive_consecutive_failures"]
    risk = str(summary["keep_alive_retention_risk"]).upper()
    parts = [
        f"Keep-alive: {health}",
        f"Consecutive failures: {failures}",
    ]
    age = summary.get("keep_alive_last_success_age_seconds")
    if age is not None:
        parts.append(f"Last success: {age}s ago")
    parts.append(f"Retention risk: {risk}")
    return "  " + " | ".join(parts)


def resolve_runtime_options(
    gpu: Optional[str] = None,
    tpu: Optional[str] = None,
    *,
    high_mem: bool = False,
) -> tuple[Variant, Accelerator, Optional[Shape]]:
    """Map CLI flags to backend variant, accelerator, and optional shape."""
    if tpu:
        variant = Variant.TPU
        accelerator = Accelerator.V5E1 if tpu.lower() == "v5e1" else Accelerator.V6E1
    elif gpu:
        variant = Variant.GPU
        mapping = {
            "a100": Accelerator.A100,
            "h100": Accelerator.H100,
            "l4": Accelerator.L4,
            "t4": Accelerator.T4,
            "g4": Accelerator.G4,
        }
        accelerator = mapping.get(gpu.lower(), Accelerator.A100)
    else:
        variant = Variant.DEFAULT
        accelerator = Accelerator.NONE

    shape = resolve_assign_shape(accelerator, high_mem=high_mem)
    return variant, accelerator, shape


def new(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    tpu: Annotated[
        Optional[str],
        typer.Option(
            help="TPU accelerator variant. Supported: v5e1, v6e1.",
        ),
    ] = None,
    gpu: Annotated[
        Optional[str],
        typer.Option(
            help=(
                "GPU accelerator variant. Supported: T4, L4, G4, H100, A100."
                "\n\nIf omitted (along with --tpu), a CPU runtime is created."
                "\n\nAvailability varies by Colab subscription tier."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help=(
                "Request a high-RAM machine shape (CPU, T4, A100, etc.). "
                "Requires Colab Pro or Pro+ entitlement. Ignored for "
                "accelerators that only offer a single shape (L4, v5e1, v6e1)."
            ),
        ),
    ] = False,
    no_keepalive: Annotated[
        bool,
        typer.Option(
            "--no-keepalive",
            "--no-keep-alive",
            help=(
                "Start no keep-alive daemon for the session's VM. Recorded on "
                "the session; `sessions --json` reports keep_alive_health "
                "disabled."
            ),
        ),
    ] = False,
    assign_timeout: AssignTimeoutOption = DEFAULT_ASSIGN_TIMEOUT,
    allocator: AllocatorOption = Allocator.TUNNEL,
):
    """Create a new session"""
    from colab_cli.common import build_envelope, emit_json, state
    from colab_cli.envelopes import NewSessionEnvelope

    name = session or uuid.uuid4().hex[:6]
    exit_if_reserved_session_name("new", name)
    variant, accelerator, shape = resolve_runtime_options(gpu, tpu, high_mem=high_mem)

    if high_mem and accelerator in HIGH_MEM_ONLY_ACCELERATORS:
        typer.echo(
            "[colab] --high-mem ignored: this accelerator only offers one "
            "machine shape.",
            err=True,
        )

    api_allocator = api_allocator_for("new", allocator)

    typer.echo(f"[colab] Creating session '{name}'...")
    with holding_api_allocation_lock("new", name, api_allocator):
        vm = allocate_vm(
            command="new",
            name=name,
            variant=variant,
            accelerator=accelerator,
            shape=shape,
            assign_timeout=assign_timeout,
            api_allocator=api_allocator,
            failure_reason="new_failed",
        )
        token, url, endpoint = vm.token, vm.url, vm.endpoint

        s = SessionState(
            name=name,
            token=token,
            url=url,
            endpoint=endpoint,
            variant=variant.value,
            accelerator=accelerator.value,
            machine_shape=vm.machine_shape,
            api_runtime=vm.api_runtime,
        )

        if no_keepalive:
            # With `--no-keepalive`, `new` sends no pre-flight ping and starts no daemon.
            s.keep_alive_disabled = True
            state.store.add(s)
        else:
            # Pre-flight the keep-alive ping once. If it returns a 403 caused by
            # missing OAuth scopes we know the daemon will fail and the VM would be
            # idle-pruned. Catch it now so we (a) never leak a billable assignment,
            # (b) surface an actionable remediation instead of a session that quietly
            # disappears a few minutes later.
            try:
                state.client.keep_alive_assignment(endpoint)
            except ColabRequestError as e:
                if get_status_code(e) == 403 and _is_scope_error(e):
                    if state.json_output:
                        emit_json(
                            build_envelope(
                                "error",
                                "new",
                                exit_code=1,
                                reason="auth_scope_missing",
                                http_status=403,
                            )
                        )
                    typer.echo(
                        "[colab] Keep-alive pre-flight failed: your credentials "
                        "are missing an OAuth scope required by Colab.\n",
                        err=True,
                    )
                    typer.echo(_scope_remediation_message(state.auth_provider), err=True)
                    # Don't leak the assignment we just created.
                    release_after_failed_preflight(name, vm)
                    raise typer.Exit(code=1)
                # Other failures: don't block session creation — the daemon will
                # retry and log via the existing keep_alive_error event path.
                _record_keep_alive_failure(s)
            else:
                # `else`, not just falling through past `except` -- must only run
                # when the ping genuinely succeeded, not on a tolerated non-scope
                # failure above.
                _record_keep_alive_success(s)

            # Persist the session BEFORE spawning the daemon so the daemon's
            # initial `state.store.get(session_name)` check doesn't race and
            # exit with `reason=session_not_found`. We re-persist below to also
            # capture the daemon PID.
            state.store.add(s)
            s.keep_alive_pid = spawn_keep_alive(
                endpoint,
                name,
                auth_provider=state.auth_provider,
                config_path=state.config_path,
            )

            state.store.add(s)

    state.history.log_event(
        name,
        "session_created",
        {
            "endpoint": endpoint,
            "variant": variant.value,
            "accelerator": accelerator.value,
            "machine_shape": s.machine_shape,
            "keep_alive_disabled": no_keepalive,
        },
    )
    typer.echo("[colab] Session READY.")
    if state.json_output:
        emit_json(
            build_envelope(
                "ok",
                "new",
                session=name,
                endpoint=endpoint,
                variant=variant.value,
                accelerator=accelerator.value,
                machine_shape=s.machine_shape,
            ),
            model=NewSessionEnvelope,
        )


def restart_kernel(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
):
    """Restart a session's kernel"""
    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.store.get(name)
    if not s:
        typer.echo(f"[colab] Session '{name}' not found.", err=True)
        raise typer.Exit(1)

    def on_started(kid):
        s.kernel_id = kid
        state.store.add(s)

    def on_sess_started(sid):
        s.session_id = sid
        state.store.add(s)

    runtime = ColabRuntime(
        s.url,
        s.token,
        kernel_id=s.kernel_id,
        session_id=s.session_id,
        on_kernel_started=on_started,
        on_session_started=on_sess_started,
        connect_timeout=kernel_connect_timeout(s),
    )

    try:
        runtime.restart()
    finally:
        runtime.stop()


def sessions_command():
    """List all active sessions"""
    from colab_cli.common import build_envelope, emit_json, pid_alive, state
    from colab_cli.envelopes import SessionListEnvelope

    sessions, assignments = state.sync_sessions()
    pending = _pending_api_runtime_infos()
    if not assignments:
        if state.json_output:
            emit_json(
                build_envelope("ok", "sessions", sessions=[], **pending),
                model=SessionListEnvelope,
            )
        typer.echo("[colab] No active sessions found on server.")
        return

    # Build endpoint -> local SessionState lookup so we can lead with the
    # friendly name and, for --json, surface keep-alive info -- both are
    # only knowable for sessions this local store actually tracks; an
    # assignment with no match here is genuinely unknown (e.g. adopted or
    # created by a different machine/process), not "no keep-alive".
    state_by_endpoint = {s.endpoint: s for s in sessions.values()}
    session_infos = []
    for a in assignments:
        local = state_by_endpoint.get(a.endpoint)
        name = local.name if local else "?"
        # `a.variant` is an int-valued AssignmentVariant (DEFAULT=0/GPU=1/TPU=2);
        # its `.name` matches the user-facing string Variant enum, which is what
        # `status` shows for locally-tracked sessions.
        typer.echo(
            _format_session_line(
                name=name,
                endpoint=a.endpoint,
                accelerator=a.accelerator.value,
                variant=a.variant.name,
                machine_shape=a.machine_shape.name,
            )
        )
        info = {
            "name": name,
            "endpoint": a.endpoint,
            "accelerator": a.accelerator.value,
            "variant": a.variant.name,
            "machine_shape": a.machine_shape.name,
        }
        # Omitted (not null) when unset -- same convention as
        # `_print_status_for` and every other optional envelope field.
        alive_pid = (
            local.keep_alive_pid if local and pid_alive(local.keep_alive_pid) else None
        )
        if alive_pid is not None:
            info["keep_alive_pid"] = alive_pid
        if local and local.last_keep_alive_ping is not None:
            info["last_keep_alive_ping"] = local.last_keep_alive_ping
        if local is not None:
            summary = _keep_alive_summary(
                local, daemon_alive=alive_pid is not None
            )
            info.update(summary)
            if not state.json_output:
                typer.echo(_format_keep_alive_summary(summary))
        session_infos.append(info)

    if state.json_output:
        emit_json(
            build_envelope("ok", "sessions", sessions=session_infos, **pending),
            model=SessionListEnvelope,
        )


def _pending_api_runtime_infos() -> dict:
    """Print each pending API runtime record and return them as the
    `pending_api_runtimes` envelope field, or {} when there are none."""
    from colab_cli.common import state

    infos = []
    for name, record in sorted(state.store.list_pending_api_runtimes().items()):
        typer.echo(
            f"[colab] [{name}] {record.api_runtime}: recorded before its create "
            f"request, with no session. It may still exist; "
            f"`stop -s {name}` deletes it.",
            err=True,
        )
        infos.append(
            {
                "name": name,
                "api_runtime": record.api_runtime,
                "accelerator": record.accelerator,
                "variant": record.variant,
                "machine_shape": record.machine_shape,
            }
        )
    return {"pending_api_runtimes": infos} if infos else {}


def _print_status_for(s: SessionState) -> dict:
    """Print one session's status line plus optional last-execution detail.

    Returns the same data as a plain dict (a `SessionInfo`-shaped payload)
    for `--json` callers, so the human-readable and machine-readable paths
    can't drift apart from computing the busy/idle string twice.
    """
    status_str = "LAST-KNOWN-LOCAL " + (
        f"BUSY ({s.running})" if s.running else "IDLE"
    )
    typer.echo(
        _format_session_line(
            name=s.name,
            endpoint=s.endpoint,
            accelerator=s.accelerator,
            variant=s.variant,
            status=status_str,
            machine_shape=s.machine_shape,
        )
    )
    from colab_cli.common import pid_alive, state

    info = {
        "name": s.name,
        "endpoint": s.endpoint,
        "accelerator": s.accelerator,
        "variant": s.variant,
        "machine_shape": s.machine_shape,
        "status": status_str,
    }
    # Omitted (not null) when unset, matching every other optional field
    # here (last_execution_*/exec_log_path below, "reason" on error
    # envelopes elsewhere) -- this codebase's established convention.
    alive_pid = s.keep_alive_pid if pid_alive(s.keep_alive_pid) else None
    if alive_pid is not None:
        info["keep_alive_pid"] = alive_pid
    if s.last_keep_alive_ping is not None:
        info["last_keep_alive_ping"] = s.last_keep_alive_ping
    summary = _keep_alive_summary(s, daemon_alive=alive_pid is not None)
    info.update(summary)
    if not state.json_output:
        typer.echo(_format_keep_alive_summary(summary))
    if s.last_execution:
        exec_file, exec_cell, exec_time = s.last_execution
        cell_str = f" | Cell: {exec_cell}" if exec_cell else ""
        typer.echo(f"  Last Execution: {exec_file}{cell_str} at {exec_time}")
        info["last_execution_file"] = exec_file
        info["last_execution_cell"] = exec_cell
        info["last_execution_time"] = exec_time
    if s.exec_log_path:
        typer.echo(f"  Log: {s.exec_log_path}")
        info["exec_log_path"] = s.exec_log_path
    return info


def status(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
):
    """Show session status"""
    from colab_cli.common import build_envelope, emit_json, state
    from colab_cli.envelopes import SessionListEnvelope, StatusSingleEnvelope

    local_sessions, _ = state.sync_sessions()
    if session:
        s = state.store.get(session)
        if s:
            info = _print_status_for(s)
            if state.json_output:
                emit_json(
                    build_envelope("ok", "status", session=info),
                    model=StatusSingleEnvelope,
                )
        else:
            if state.json_output:
                # `status` is a query command -- per the design principle
                # already recorded in docs/AGENT_USABILITY_LEARNINGS.md
                # ("query commands should error on 'not found'; desired-
                # state commands like `stop` should not"), --json opts
                # into the correct behavior here, diverging from the
                # plain-text path's exit-0 no-op below (kept unchanged,
                # to avoid a breaking change for anything already parsing
                # today's prose output).
                emit_json(
                    build_envelope(
                        "error", "status", exit_code=1, reason="session_not_found"
                    )
                )
                typer.echo(f"[colab] Session '{session}' not found.", err=True)
                raise typer.Exit(1)
            typer.echo(f"[colab] Session '{session}' not found.")
        return

    if not local_sessions:
        if state.json_output:
            emit_json(
                build_envelope("ok", "status", sessions=[]),
                model=SessionListEnvelope,
            )
        typer.echo("[colab] No active sessions.")
        return
    infos = [_print_status_for(s) for s in local_sessions.values()]
    if state.json_output:
        emit_json(
            build_envelope("ok", "status", sessions=infos),
            model=SessionListEnvelope,
        )


def stop(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
):
    """Stop a session"""
    import filelock

    from colab_cli.common import build_envelope, emit_json, state
    from colab_cli.envelopes import StopEnvelope

    name = state.resolve_session(session, command="stop")
    # While a `new` or `run --allocator api` for `name` holds the API
    # allocation lock, its pending record names a runtime whose create request
    # may not have been sent yet. Deleting that runtime now would let the
    # create succeed after `stop` reported success. The records are read in
    # one read while the lock is held; the lock is released before the slow
    # teardown, so a concurrent `stop` waits only for the read.
    lock = state.store.api_allocation_lock(name)
    try:
        lock.acquire(timeout=API_ALLOCATION_LOCK_WAIT_SECONDS)
    except filelock.Timeout:
        allocating = True
    else:
        allocating = False
    try:
        s, pending = state.store.session_and_pending(name)
    finally:
        if not allocating:
            lock.release()

    if allocating:
        # The live session of the same name is still released: the
        # allocation in progress writes its own session record for `name`
        # when it finishes, and `_release_session` keeps that record.
        if s:
            _release_session(name, s)
        released = (
            f" The previous VM of session '{name}' ({s.endpoint}) was released." if s else ""
        )
        exit_allocation_in_progress(
            "stop",
            f"`new` or `run --allocator api` is allocating a runtime for session "
            f"'{name}' (it holds {lock.lock_file}), so no runtime was deleted."
            f"{released} Retry `stop -s {name}` after that command exits.",
            model=StopEnvelope,
            session=name,
        )

    if not s and pending is None:
        # Idempotent by design: "not found" means the postcondition (no
        # session) already holds, not that teardown failed. Callers doing
        # unconditional cleanup after a possibly-failed `new`/`exec` must be
        # able to call `stop` without it turning "nothing to clean up" into
        # a false-positive failure/leak signal. --json mirrors that: still
        # status="ok", not an error -- exactly the example the consumer
        # agent behind this design gave for what a desired-state command
        # should report on an absent target.
        if state.json_output:
            emit_json(
                build_envelope(
                    "ok", "stop", session=name, reason="already_stopped"
                ),
                model=StopEnvelope,
            )
        typer.echo(f"[colab] Session '{name}' not found.")
        return

    if s:
        _release_session(name, s)
    # A pending record of the same name is handled after the live session is
    # released, so a failed delete of the pending runtime (for example with
    # no quota project) cannot keep the live VM allocated.
    if pending is not None:
        _delete_pending_api_runtime(name, pending)
    if state.json_output:
        extra = {} if s else {"reason": "api_runtime_deleted"}
        emit_json(build_envelope("ok", "stop", session=name, **extra), model=StopEnvelope)


def _release_session(name: str, s: SessionState) -> None:
    """Release the VM of session record `s` and remove the record.

    The record is removed only if it still has `s.endpoint`; a record that a
    `new -s <name>` wrote while the VM was released is kept. An unassign
    failure keeps the record and exits 1 with reason `unassign_failed`.
    """
    from colab_cli.common import build_envelope, emit_json, state
    from colab_cli.envelopes import StopEnvelope

    typer.echo(f"[colab] Stopping session '{name}'...")
    if s.keep_alive_pid:
        from colab_cli.common import kill_process

        kill_process(s.keep_alive_pid)
    if s.exec_pid:
        from colab_cli.common import kill_process

        kill_process(s.exec_pid)

    try:
        runtime = ColabRuntime(
            s.url, s.token, kernel_id=s.kernel_id, connect_timeout=kernel_connect_timeout(s)
        )
        runtime.stop(shutdown_kernel=True)
    except Exception:
        pass

    try:
        state.client.unassign(s.endpoint)
    except Exception as e:
        # Distinguish a genuine teardown failure from the idempotent
        # not-found case above: non-zero exit instead of an unhandled
        # traceback, and local state is kept (not removed) so the VM isn't
        # silently forgotten while it may still be billing.
        if state.json_output:
            emit_json(
                build_envelope(
                    "error",
                    "stop",
                    exit_code=1,
                    reason="unassign_failed",
                    http_status=get_status_code(e),
                    session=name,
                ),
                model=StopEnvelope,
            )
        typer.echo(
            f"[colab] Failed to unassign '{name}' -- the VM may still be "
            f"billing. Local tracking was kept so you can retry with "
            f"`colab stop -s {name}`.",
            err=True,
        )
        raise typer.Exit(1)

    removal = state.store.remove(name, endpoint=s.endpoint)
    state.history.log_event(name, "session_terminated", {"reason": "user_requested"})
    typer.echo("[colab] Session terminated.")
    if removal is RecordRemoval.REPLACED:
        typer.echo(
            f"[colab] The session record of '{name}' now has another endpoint, "
            f"written while {s.endpoint} was released, and was kept; `sessions` lists it.",
            err=True,
        )


def _delete_pending_api_runtime(name: str, pending: SessionState) -> None:
    """Delete the runtime of a pending API runtime record and remove the
    record once `runtimes.get` confirms the runtime is gone. On failure,
    keeps the record and exits 1."""
    from colab_cli.colab_api import (
        QuotaProjectMissing,
        api_client_for,
        delete_runtime_confirmed,
    )
    from colab_cli.common import build_envelope, emit_json, state
    from colab_cli.envelopes import StopEnvelope

    def fail(reason: str, message: str) -> None:
        if state.json_output:
            emit_json(
                build_envelope(
                    "error", "stop", exit_code=1, reason=reason, session=name, message=message
                ),
                model=StopEnvelope,
            )
        typer.echo(f"[colab] {message}", err=True)
        raise typer.Exit(1)

    typer.echo(f"[colab] Deleting {pending.api_runtime} (session '{name}' has no endpoint)...")
    try:
        api = api_client_for(state)
    except QuotaProjectMissing as error:
        fail(
            "quota_project_missing",
            f"{error} The pending record of {pending.api_runtime} was kept.",
        )
    problem = delete_runtime_confirmed(api, pending.api_runtime)
    if problem is not None and problem.create_operation is not None:
        # The creating process has exited (it would hold the API allocation
        # lock otherwise), but Colab is still creating the runtime.
        fail(
            "api_runtime_create_in_progress",
            f"{problem.message}. The pending record was kept; retry "
            f"`stop -s {name}` after the create finishes.",
        )
    if problem is not None:
        fail(
            "api_runtime_delete_failed",
            f"{problem.message}. The runtime may still be billing; the pending record "
            f"was kept so you can retry with `stop -s {name}`.",
        )
    removal = state.store.remove_pending_api_runtime(name, pending.api_runtime)
    state.history.log_event(
        name,
        "api_runtime_deleted",
        {
            "api_runtime": pending.api_runtime,
            "reason": "user_requested",
            "record_removal": removal.value,
        },
    )
    typer.echo(f"[colab] Deleted {pending.api_runtime}.")
    if removal is RecordRemoval.REPLACED:
        typer.echo(
            f"[colab] The pending record of session '{name}' now names another "
            f"runtime and was kept; `sessions` lists it.",
            err=True,
        )


def spawn_keep_alive(
    endpoint: str, session_name: str, auth_provider=None, config_path=None
):
    """Spawns a detached keep-alive process.

    Both `auth_provider` and `config_path` are propagated as global flags
    so the detached child uses the same authentication strategy AND the
    same session state file as the parent that invoked `colab new`.
    Without this, the child inherits Typer's defaults (`--auth=oauth2`,
    `--config=~/.config/colab-cli/sessions.json`), which causes:
      (a) wrong auth backend, and
      (b) the daemon's `state.store.get(session_name)` check finds nothing
          and exits with `reason=session_not_found` when the parent used
          `--config` to write to a non-default path.
    """
    cmd = [sys.executable, "-m", "colab_cli.cli"]
    if auth_provider is not None:
        cmd.append(f"--auth={auth_provider.value}")
    if config_path is not None:
        cmd.extend(["--config", config_path])
    cmd.extend(["keep-alive", endpoint, session_name])
    # Detach process
    kwargs = {}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    else:
        # https://stackoverflow.com/questions/1356540/how-can-i-make-a-python-script-run-in-the-background-as-a-service-on-windows
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    # A crash outside the daemon's own loop (startup, auth, the session
    # store) logs nothing anywhere else; its traceback lands here.
    log_path = keep_alive_log_path(session_name, config_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as log:
        p = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=log,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
    return p.pid


def keep_alive_log_path(session_name: str, config_path=None):
    """The keep-alive daemon's stderr: `keep-alive/<session>.log` beside
    the session state file."""
    from pathlib import Path

    base = (
        Path(config_path).expanduser().parent
        if config_path
        else Path("~/.config/colab-cli").expanduser()
    )
    return base / "keep-alive" / f"{session_name}.log"


def keep_alive(
    endpoint: Annotated[str, typer.Argument(help="Endpoint ID")],
    session_name: Annotated[str, typer.Argument(help="Session name")],
):
    """Hidden command to run keep-alive loop. Terminate after 24h."""
    from colab_cli.common import state

    state.history.log_event(
        session_name,
        "keep_alive_started",
        {"endpoint": endpoint, "pid": os.getpid()},
    )

    start_time = time.time()
    # 24 hours limit
    max_duration = 24 * 3600
    consecutive_4xx = 0
    iterations = 0
    last_error: Optional[Dict[str, Any]] = None

    reason = "time_limit_reached"
    extra: Dict[str, Any] = {}
    while time.time() - start_time < max_duration:
        iterations += 1
        # Check if session still exists in local state
        s = state.store.get(session_name)
        if not s:
            reason = "session_not_found"
            break
        if s.endpoint != endpoint:
            reason = "endpoint_mismatch"
            extra["expected_endpoint"] = endpoint
            extra["actual_endpoint"] = s.endpoint
            break

        try:
            state.client.keep_alive_assignment(endpoint)
            consecutive_4xx = 0
            last_error = None
            _record_keep_alive_success(s)
            state.store.add(s)
        except Exception as e:
            _record_keep_alive_failure(s)
            state.store.add(s)
            code = get_status_code(e)
            err_info = {
                "status_code": code,
                "error_type": type(e).__name__,
                "error": str(e)[:500],
                "response_body": response_body_if_json(e),
            }
            last_error = err_info
            state.history.log_event(
                session_name,
                "keep_alive_error",
                {
                    **err_info,
                    "iteration": iterations,
                    "consecutive_4xx": consecutive_4xx
                    + (1 if code is not None and 400 <= code < 500 else 0),
                    "consecutive_failures": (
                        s.keep_alive_consecutive_failures
                    ),
                },
            )
            if code is not None and 400 <= code < 500:
                consecutive_4xx += 1
                if consecutive_4xx >= 2:
                    reason = "consecutive_4xx_errors"
                    break
            else:
                # For other errors (network), we retry and don't count as 4xx
                pass

        time.sleep(60)

    payload: Dict[str, Any] = {
        "reason": reason,
        "iterations": iterations,
        "duration_seconds": round(time.time() - start_time, 2),
    }
    if last_error is not None:
        payload["last_error"] = last_error
    payload.update(extra)
    state.history.log_event(session_name, "keep_alive_stopped", payload)


def register(app: typer.Typer):
    app.command()(new)
    app.command(name="sessions")(sessions_command)
    app.command(name="restart-kernel")(restart_kernel)
    app.command()(status)
    app.command()(stop)
    app.command(hidden=True)(keep_alive)
