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
"""VM allocation for `new` and `run`, through the tunnel or the Colab API.

With `--allocator api`, the runtime name is written to sessions.json as a
pending API runtime record before the create request. The record is removed:

- when the caller writes the session record (`StateStore.add` removes a
  pending record for the same runtime in the same write);
- when the allocation fails and the runtime is confirmed deleted, after its
  create operation has finished;
- when the keep-alive pre-flight fails with a missing OAuth scope and the
  VM is unassigned (`release_after_failed_preflight`).

A record that remains names a runtime that may still exist; `stop -s <name>`
deletes it and `sessions` lists it. While it remains, another `--allocator
api` allocation for the same session name exits 1 with reason
`pending_api_runtime_exists` and creates nothing.

`new` and `run` hold the session's API allocation lock
(`StateStore.api_allocation_lock`, through `holding_api_allocation_lock`)
from before the pending record is written until the session record is
written or the allocation has failed. `stop -s <name>` takes the same lock
before it reads the records. While an allocation holds the lock, `stop`
releases no VM, deletes no runtime and exits 1 with reason
`allocation_in_progress`, and a
second `new` or `run --allocator api` for the name exits 1 with the same
reason before any request. A pending record with a free lock therefore
belongs to a process that has exited. Colab can still be creating its
runtime; `stop` then exits 1 with reason `api_runtime_create_in_progress`
(see `colab_api.delete_runtime_confirmed`).
"""

import contextlib
import uuid
from dataclasses import dataclass
from typing import Iterator, NoReturn, Optional

import filelock
import typer

from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    PostAssignmentResponse,
    Shape,
    Variant,
    response_body_if_json,
)
from colab_cli.colab_api import (
    Allocator,
    ApiAllocator,
    ColabApiError,
    QuotaProjectMissing,
    RuntimeSpecIneligible,
    api_client_for,
)
from colab_cli.state import (
    PENDING_API_RUNTIME_PREFIX,
    PendingApiRuntimeExists,
    SessionState,
    is_reserved_session_name,
)
from colab_cli.utils import get_status_code


@dataclass
class AllocatedVM:
    token: str
    url: str
    endpoint: str
    machine_shape: str
    # The Colab API runtime name; None for a tunnel allocation.
    api_runtime: Optional[str] = None


def exit_if_reserved_session_name(command: str, name: str) -> None:
    """Exit 1 with reason `invalid_session_name` when `name` starts with the
    prefix of pending API runtime records' sessions.json keys. Called before
    anything is allocated or written."""
    from colab_cli.common import build_envelope, emit_json, state

    if not is_reserved_session_name(name):
        return
    message = (
        f"session names starting with {PENDING_API_RUNTIME_PREFIX!r} are reserved "
        f"for pending API runtime records in sessions.json: {name!r}"
    )
    if state.json_output:
        emit_json(
            build_envelope("error", command, exit_code=1, reason="invalid_session_name", message=message)
        )
    typer.echo(f"[colab] {message}", err=True)
    raise typer.Exit(1)


# How long `new`, `run` and `stop` wait for a session's API allocation lock
# before they report `allocation_in_progress`. `stop` holds the lock only
# while it reads the session's records, so this wait lets a concurrent `stop`
# finish. An allocation holds the lock for its whole create request and
# keep-alive pre-flight, which is longer than this wait.
API_ALLOCATION_LOCK_WAIT_SECONDS = 2.0


def exit_allocation_in_progress(command: str, message: str, *, model=None, **fields) -> NoReturn:
    """Emit reason `allocation_in_progress` with `message` and exit 1.
    `model` and `fields` are the envelope model and extra envelope fields,
    for example `StopEnvelope` and `session`."""
    from colab_cli.common import build_envelope, emit_json, state

    if state.json_output:
        envelope = build_envelope(
            "error", command, exit_code=1, reason="allocation_in_progress", message=message, **fields
        )
        emit_json(envelope, model=model)
    typer.echo(f"[colab] {message}", err=True)
    raise typer.Exit(1)


@contextlib.contextmanager
def holding_api_allocation_lock(
    command: str, name: str, api_allocator: Optional[ApiAllocator]
) -> Iterator[None]:
    """Hold session `name`'s API allocation lock for the body of the `with`
    block, which allocates the VM and writes the session record.

    A tunnel allocation (`api_allocator` None) takes no lock. When another
    process holds the lock for longer than `API_ALLOCATION_LOCK_WAIT_SECONDS`,
    this exits 1 with reason `allocation_in_progress` before any request. The
    lock is released on every exit from the block, including `typer.Exit`
    and KeyboardInterrupt, because the MCP server runs commands in its own
    long-lived process.
    """
    from colab_cli.common import state

    if api_allocator is None:
        yield
        return
    lock = state.store.api_allocation_lock(name)
    try:
        lock.acquire(timeout=API_ALLOCATION_LOCK_WAIT_SECONDS)
    except filelock.Timeout:
        exit_allocation_in_progress(
            command,
            f"another `new` or `run --allocator api` is allocating a runtime for "
            f"session '{name}' (it holds {lock.lock_file}). Wait for that command "
            f"to exit, or choose another session name.",
        )
    try:
        yield
    finally:
        lock.release()


def api_allocator_for(command: str, allocator: Allocator) -> Optional[ApiAllocator]:
    """The ApiAllocator for `--allocator api`, or None for the tunnel. Exits 1
    with reason `quota_project_missing` when no quota project is configured,
    before anything is allocated."""
    from colab_cli.common import build_envelope, emit_json, state

    if allocator is not Allocator.API:
        return None
    try:
        return ApiAllocator(api_client_for(state))
    except QuotaProjectMissing as error:
        if state.json_output:
            emit_json(
                build_envelope(
                    "error", command, exit_code=1, reason="quota_project_missing", message=str(error)
                )
            )
        typer.echo(f"[colab] {error}", err=True)
        raise typer.Exit(1) from None


def allocate_vm(
    *,
    command: str,
    name: str,
    variant: Variant,
    accelerator: Accelerator,
    shape: Optional[Shape],
    assign_timeout: float,
    api_allocator: Optional[ApiAllocator],
    failure_reason: str,
) -> AllocatedVM:
    """Allocate the VM for session `name`.

    `failure_reason` is the envelope reason for an allocation failure that has
    no more specific reason (`new_failed` for `new`, `assign_failed` for
    `run`). A rejected accelerator exits 1 with reason `accelerator_rejected`,
    and an existing pending API runtime record for `name` exits 1 with reason
    `pending_api_runtime_exists`; any other failure emits `failure_reason`
    and re-raises.
    """
    if api_allocator is None:
        return _allocate_through_tunnel(
            command=command, name=name, variant=variant, accelerator=accelerator,
            shape=shape, assign_timeout=assign_timeout, failure_reason=failure_reason,
        )
    return _allocate_through_api(
        command=command, name=name, variant=variant, accelerator=accelerator,
        shape=shape, assign_timeout=assign_timeout, api_allocator=api_allocator,
        failure_reason=failure_reason,
    )


def _requested_shape_name(shape: Optional[Shape]) -> str:
    return Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name


def _allocate_through_tunnel(
    *, command, name, variant, accelerator, shape, assign_timeout, failure_reason
) -> AllocatedVM:
    from colab_cli.common import build_envelope, emit_json, state

    try:
        res = state.client.assign(
            uuid.uuid4(),
            variant=variant,
            accelerator=accelerator,
            shape=shape,
            read_timeout=assign_timeout,
        )
    except Exception as e:
        # Assign failure gates every `new`/`run`; log it to session history
        # before either branch below. `name` is not in the store yet, but
        # `log_event` does not require that.
        state.history.log_event(
            name,
            "assign_error",
            {
                "status_code": get_status_code(e),
                "error_type": type(e).__name__,
                "error": str(e)[:500],
                "response_body": response_body_if_json(e),
                "variant": variant.value,
                "accelerator": accelerator.value,
                "assign_timeout": assign_timeout,
            },
        )
        # The Colab backend returns 400 when the caller is not entitled to the
        # requested accelerator (e.g. no A100 quota). Its body is Google's
        # generic frontend error page, with no finer-grained reason (quota vs.
        # entitlement), so one reason code covers it. Only an accelerator
        # request is read this way.
        if (
            isinstance(e, ColabRequestError)
            and get_status_code(e) == 400
            and accelerator != Accelerator.NONE
        ):
            _reject_accelerator(command, accelerator, http_status=400, detail=None)
        if state.json_output:
            emit_json(
                build_envelope(
                    "error",
                    command,
                    exit_code=1,
                    reason=failure_reason,
                    http_status=get_status_code(e),
                )
            )
        raise

    if isinstance(res, PostAssignmentResponse):
        token = res.runtime_proxy_info.token
        url = res.runtime_proxy_info.url
    else:
        token = (
            res.runtime_proxy_info.token
            if hasattr(res, "runtime_proxy_info")
            else getattr(res, "runtime_proxy_token", "")
        )
        url = res.runtime_proxy_info.url if hasattr(res, "runtime_proxy_info") else ""
    return AllocatedVM(
        token=token, url=url, endpoint=res.endpoint, machine_shape=_requested_shape_name(shape)
    )


def _allocate_through_api(
    *, command, name, variant, accelerator, shape, assign_timeout, api_allocator, failure_reason
) -> AllocatedVM:
    from colab_cli.common import build_envelope, emit_json, state

    requested = []

    def record_pending(runtime_name: str) -> None:
        state.store.add_pending_api_runtime(
            name,
            SessionState(
                name=name,
                token="",
                url="",
                endpoint="",
                variant=variant.value,
                accelerator=accelerator.value,
                machine_shape=_requested_shape_name(shape),
                api_runtime=runtime_name,
            ),
        )
        requested.append(runtime_name)

    try:
        listed = api_allocator.assign(
            state.client,
            variant=variant,
            accelerator=accelerator,
            shape=shape,
            read_timeout=assign_timeout,
            on_requested=record_pending,
            on_cleanup_wait=lambda message: typer.echo(
                f"[colab] {message}. Press Ctrl-C to stop waiting: the pending record "
                f"is then kept, and `stop -s {name}` deletes the runtime after its "
                f"create finishes.",
                err=True,
            ),
        )
    except BaseException as e:
        deleted = getattr(e, "api_runtime_deleted", None)
        if requested:
            if deleted is True:
                state.store.remove_pending_api_runtime(name, requested[0])
            else:
                typer.echo(
                    f"[colab] {requested[0]} may still exist and be billing. "
                    f"`stop -s {name}` deletes it; `sessions` lists it.",
                    err=True,
                )
        if not isinstance(e, Exception):
            raise
        state.history.log_event(
            name,
            "assign_error",
            {
                "allocator": Allocator.API.value,
                "status_code": e.http_status if isinstance(e, ColabApiError) else get_status_code(e),
                "error_type": type(e).__name__,
                "error": str(e)[:500],
                "api_status": getattr(e, "status", None),
                "api_reason": getattr(e, "reason", None),
                "api_runtime": requested[0] if requested else None,
                "api_runtime_deleted": deleted,
                "variant": variant.value,
                "accelerator": accelerator.value,
                "assign_timeout": assign_timeout,
            },
        )
        if isinstance(e, RuntimeSpecIneligible):
            _reject_accelerator(command, accelerator, http_status=None, detail=str(e))
        if isinstance(e, PendingApiRuntimeExists):
            # Raised by record_pending, before the create request: nothing
            # was created.
            if state.json_output:
                emit_json(
                    build_envelope(
                        "error", command, exit_code=1, reason="pending_api_runtime_exists",
                        message=str(e),
                    )
                )
            typer.echo(f"[colab] {e}", err=True)
            raise typer.Exit(1) from None
        if state.json_output:
            detail = {"message": str(e)} if isinstance(e, ColabApiError) else {}
            emit_json(
                build_envelope(
                    "error",
                    command,
                    exit_code=1,
                    reason=failure_reason,
                    http_status=e.http_status if isinstance(e, ColabApiError) else get_status_code(e),
                    **detail,
                )
            )
        raise

    # The pending record stays until the caller writes the session record,
    # which removes it (StateStore.add): until then, it is the only local
    # record of the runtime.
    return AllocatedVM(
        token=listed.runtime_proxy_info.token,
        url=listed.runtime_proxy_info.url,
        endpoint=listed.endpoint,
        # A listed assignment's machine_shape is a Shape.
        machine_shape=listed.machine_shape.name,
        api_runtime=requested[0],
    )


def release_after_failed_preflight(name: str, vm: AllocatedVM) -> None:
    """Unassign the VM of session `name` after its keep-alive pre-flight
    failed with a missing OAuth scope, before any session record was written.

    For an API allocation, the pending API runtime record is removed only
    when the unassign succeeded; otherwise it is kept, so `stop -s <name>`
    can delete the runtime. An unassign failure is reported on stderr.
    """
    from colab_cli.common import state

    try:
        state.client.unassign(vm.endpoint)
    except Exception as error:  # noqa: BLE001 - reported below; the caller exits 1
        detail = f"{type(error).__name__}: {error}"
        if vm.api_runtime is not None:
            typer.echo(
                f"[colab] Unassigning {vm.endpoint} failed ({detail}). {vm.api_runtime} "
                f"may still exist and be billing. `stop -s {name}` deletes it; "
                f"`sessions` lists it.",
                err=True,
            )
        else:
            typer.echo(
                f"[colab] Unassigning {vm.endpoint} failed ({detail}). The VM may "
                f"still be billing. `sessions` lists it as an assignment with no "
                f"local session; `adopt {vm.endpoint}` tracks it.",
                err=True,
            )
        return
    if vm.api_runtime is not None:
        state.store.remove_pending_api_runtime(name, vm.api_runtime)


def _reject_accelerator(command, accelerator, *, http_status, detail) -> None:
    from colab_cli.common import build_envelope, emit_json, state

    if state.json_output:
        extra = {"message": detail} if detail else {}
        emit_json(
            build_envelope(
                "error",
                command,
                exit_code=1,
                reason="accelerator_rejected",
                http_status=http_status,
                **extra,
            )
        )
    if detail:
        typer.echo(f"[colab] Accelerator '{accelerator.value}' rejected: {detail}", err=True)
    else:
        typer.echo(
            f"[colab] Backend rejected accelerator '{accelerator.value}'. "
            "You may not have quota or entitlement for this accelerator on "
            "your account. Try a different one (e.g. --gpu T4) or omit "
            "--gpu/--tpu for a CPU runtime.",
            err=True,
        )
    raise typer.Exit(code=1)
