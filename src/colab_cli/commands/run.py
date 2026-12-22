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

"""
`colab run <script.py> [args...]` — shebang-friendly one-shot execution.

Combines `colab new` + `colab exec` + `colab stop` into a single fire-and-forget
invocation. The Python script's body runs in a freshly-allocated Colab kernel
with `sys.argv` set as if it had been invoked via `python script.py [args...]`,
and the VM is automatically released when the script finishes (unless `--keep`
is passed).

Designed to support shebangs:

    #!/usr/bin/env -S mighty-colab run --gpu T4
    import torch
    print(torch.cuda.get_device_name(0))

See docs/05_run_command.md for the full design.
"""

import datetime
import os
import uuid
from typing import List, Optional

import typer
from typing_extensions import Annotated

from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    HIGH_MEM_ONLY_ACCELERATORS,
    PostAssignmentResponse,
    Shape,
    response_body_if_json,
)
from colab_cli.commands.execution import (
    _build_env_prelude,
    _build_script_prelude,
    _clear_running_state,
    _handle_terminal_session_error,
    _parse_env_vars,
)
from colab_cli.common import (
    _exit_code_from_outputs,
    _is_systemexit,
    build_envelope,
    emit_json,
    json_safe_outputs,
)
from colab_cli.envelopes import RunEnvelope
from colab_cli.import_check import check_imports
from colab_cli.commands.session import (
    _is_scope_error,
    _record_keep_alive_failure,
    _record_keep_alive_success,
    _scope_remediation_message,
    resolve_runtime_options,
    spawn_keep_alive,
)
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState
from colab_cli.commands.options import AssignTimeoutOption, DEFAULT_ASSIGN_TIMEOUT
from colab_cli.utils import get_status_code, is_terminal_error


def _build_script_payload(
    script_path: str, script_args: List[str], env_vars: Optional[dict[str, str]] = None
) -> str:
    """Wrap the script body so it executes with native-`python`-like semantics.

    Specifically (see `_build_script_prelude` for the shared half, also
    used by `exec -f`):
      - `sys.argv = [<basename>, *script_args]` so `argparse` etc. work.
      - `__name__ = '__main__'` so `if __name__ == "__main__":` guards fire.
      - `__file__` set to a synthetic `<mighty-colab-exec:...>` sentinel.
      - Requested `--env KEY=VALUE` pairs are written into `os.environ`.
      - Suppress the IPython UserWarning "To exit: use 'exit', 'quit', or
        Ctrl-D." which fires whenever the script calls `sys.exit(...)`. This
        warning is meaningful in an interactive REPL, but for `colab run` it
        is pure noise that doesn't appear when running `python script.py`.

    The script body is appended verbatim; the prelude is short so any
    traceback line numbers from user code remain close to the original.
    """
    basename = os.path.basename(script_path)
    with open(script_path, "r", encoding="utf-8") as f:
        body = f.read()

    return (
        _build_script_prelude(basename, script_args)
        + "import warnings\n"
        "warnings.filterwarnings('ignore', message=\"To exit: use\")\n"
        + _build_env_prelude(env_vars or {})
        + _strip_shebang(body)
    )


def _extract_env_args_from_script_args(
    script_args: List[str],
) -> tuple[List[str], List[str]]:
    """Pull colab's --env options out of variadic script args.

    `colab run` intentionally forwards unknown options after the script path to
    the user's script. Since `--env` is now a mighty-colab option, support both
    `colab run --env KEY=VALUE script.py` (Typer parses this) and
    `colab run script.py --env KEY=VALUE` (this helper parses it).
    """
    forwarded_args = []
    env = []
    i = 0
    while i < len(script_args):
        arg = script_args[i]
        if arg == "--env":
            if i + 1 >= len(script_args):
                env.append("")
                i += 1
            else:
                env.append(script_args[i + 1])
                i += 2
        elif arg.startswith("--env="):
            env.append(arg.split("=", 1)[1])
            i += 1
        else:
            forwarded_args.append(arg)
            i += 1
    return forwarded_args, env


def _strip_shebang(body: str) -> str:
    """Remove a leading `#!...\\n` if present. The remote kernel doesn't need
    or understand it (it's a contract between the local kernel and the file's
    executable bit), and leaving it in just adds noise.
    """
    if body.startswith("#!"):
        nl = body.find("\n")
        return body[nl + 1 :] if nl != -1 else ""
    return body


def _make_run_output_hook(output_image=None):
    """Build an `output_hook` for `runtime.execute_code` that:
      - Routes normal output to `display_output` (stream/image/error).
      - Suppresses the `SystemExit` traceback so `sys.exit(0)` is silent (it
        wouldn't print anything under `python script.py` either) and
        `sys.exit(N)` doesn't dump a noisy IPython-styled traceback when the
        intent is "shell exit code N".

    The kernel still RETURNS the SystemExit output to us (so we can derive the
    exit code in `_exit_code_from_outputs`); we just don't render it.
    """
    # Imported here to avoid a circular import via execution.py at module load.
    from colab_cli.commands.execution import display_output

    def hook(out):
        if _is_systemexit(out):
            return
        display_output(out, output_image)

    return hook


def run_command(
    ctx: typer.Context,
    script: Annotated[
        str,
        typer.Argument(
            help="Path to a local Python file to execute on a fresh Colab VM."
        ),
    ],
    script_args: Annotated[
        Optional[List[str]],
        typer.Argument(
            help=(
                "Arguments forwarded to the script as sys.argv[1:]. "
                "Anything after the script path is passed through verbatim."
            ),
        ),
    ] = None,
    session: Annotated[
        Optional[str],
        typer.Option(
            "-s",
            "--session",
            help=(
                "Name for the ephemeral session (auto-generated if omitted). "
                "Useful with --keep so you can attach later via `colab exec -s <name>`."
            ),
        ),
    ] = None,
    tpu: Annotated[
        Optional[str],
        typer.Option(help="TPU accelerator variant. Supported: v5e1, v6e1."),
    ] = None,
    gpu: Annotated[
        Optional[str],
        typer.Option(
            help=(
                "GPU accelerator variant. Supported: T4, L4, G4, H100, A100. "
                "If omitted (along with --tpu), a CPU runtime is created."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help=(
                "Request a high-RAM machine shape. Requires Colab Pro or Pro+ "
                "entitlement. Ignored for L4 and TPU accelerators."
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
    keep: Annotated[
        bool,
        typer.Option(
            "--keep",
            help=(
                "Do not stop the session after the script finishes. The session "
                "remains in `colab sessions` until you run `colab stop`."
            ),
        ),
    ] = False,
    timeout: Annotated[
        Optional[float],
        typer.Option("--timeout", help="Timeout in seconds for code execution"),
    ] = 30.0,
    env: Annotated[
        Optional[List[str]],
        typer.Option(
            "--env",
            help=(
                "Set an environment variable in the remote kernel as KEY=VALUE. "
                "Repeat for multiple variables."
            ),
        ),
    ] = None,
    preflight_check: Annotated[
        bool,
        typer.Option(
            "--preflight-check",
            help=(
                "Run a local import check before provisioning a VM, and "
                "fail fast if the script won't import cleanly (e.g. a "
                "sibling import that only resolves locally). Off by "
                "default: it can't tell 'genuinely missing' apart from "
                "'preinstalled on the Colab image, just not in this local "
                "environment' -- e.g. GPU packages like torch -- so a "
                "script that runs fine remotely can still be refused "
                "here. Opt in when you want that extra local check."
            ),
        ),
    ] = False,
):
    """Run a Python script on a fresh Colab VM

    The VM is released once the script finishes. Designed to be used as a
    shebang interpreter, e.g.

        #!/usr/bin/env -S mighty-colab run --gpu T4

    so a single executable .py file can rent a GPU, run, and clean up after
    itself.
    """
    from colab_cli.common import state

    script_args = script_args or []
    script_args, inline_env = _extract_env_args_from_script_args(script_args)
    env_vars = _parse_env_vars([*(env or []), *inline_env], command="run")

    # AGENTS.md item 10: validate locally BEFORE allocating a VM. A typo'd
    # script path should not cost the user real compute.
    if not os.path.isfile(script):
        if state.json_output:
            emit_json(
                build_envelope(
                    "error", "run", exit_code=2, reason="script_not_found"
                )
            )
        typer.echo(f"[colab] Script not found: {script}", err=True)
        raise typer.Exit(2)

    # AGENTS.md item 10, continued: `run` transmits only this file's text
    # (see `_build_script_prelude`) -- a sibling import that only resolves
    # because the real local repo structure is present would otherwise
    # only surface as a `ModuleNotFoundError` after a VM is already paid
    # for. `check_imports` reproduces the same __file__ substitution `run`
    # performs remotely, so it catches this class of failure here instead.
    # Opt-in (off by default): it can't distinguish "genuinely missing"
    # from "preinstalled on the Colab image, just not locally" -- the
    # torch/GPU-package case, which is the common case for this tool.
    if preflight_check:
        check_result = check_imports(script)
        if not check_result.ok:
            if check_result.new_sys_path_entries:
                hint = (
                    "This script adds "
                    f"{check_result.new_sys_path_entries} to sys.path. "
                    "`run` only transmits this one file's text -- anything "
                    "imported from there won't exist on the remote VM, "
                    "even though it resolved here. Bundle that code into "
                    "this file, or fork a deployable subset with no "
                    "repo-relative imports."
                )
            elif check_result.missing_module:
                hint = (
                    f"'{check_result.missing_module}' isn't importable in "
                    "this local environment. If it's genuinely missing, "
                    "install it on the remote (`colab install "
                    f"{check_result.missing_module}`) before running this "
                    "script. If it's only missing here -- e.g. a GPU "
                    "package that's preinstalled on the Colab image but "
                    "not in your local dev environment -- rerun without "
                    "`--preflight-check`."
                )
            else:
                hint = None
            if state.json_output:
                emit_json(
                    build_envelope(
                        "error",
                        "run",
                        exit_code=2,
                        reason="import_check_failed",
                        message=check_result.error,
                        hint=hint,
                    )
                )
            typer.echo(
                f"[colab] Import check failed: {check_result.error}", err=True
            )
            if hint:
                typer.echo(f"[colab] {hint}", err=True)
            raise typer.Exit(2)
        elif check_result.new_sys_path_entries:
            typer.echo(
                "[colab] Warning: importing "
                f"{script!r} added {check_result.new_sys_path_entries} to "
                "sys.path. `run` only transmits this one file's text -- "
                "anything imported from there won't exist on the remote "
                "VM, even though it resolved here. Bundle that code into "
                "this file, or fork a deployable subset with no "
                "repo-relative imports.",
                err=True,
            )

    name = session or f"run-{uuid.uuid4().hex[:6]}"
    variant, accelerator, shape = resolve_runtime_options(
        gpu, tpu, high_mem=high_mem
    )

    if high_mem and accelerator in HIGH_MEM_ONLY_ACCELERATORS:
        typer.echo(
            "[colab] --high-mem ignored: this accelerator only offers one "
            "machine shape.",
            err=True,
        )

    typer.echo(f"[colab] Creating session '{name}'...", err=True)
    try:
        res = state.client.assign(
            uuid.uuid4(),
            variant=variant,
            accelerator=accelerator,
            shape=shape,
            read_timeout=assign_timeout,
        )
    except Exception as e:
        # Mirror `colab new`'s friendly accelerator-quota message -- and,
        # like `new`, give --json callers a JSON body for it and for any
        # other assign failure, instead of a bare traceback (non-json
        # behavior is untouched by this). Also mirrors `new`'s history
        # logging: assign failure previously left no trace here either.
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
        if (
            isinstance(e, ColabRequestError)
            and get_status_code(e) == 400
            and accelerator != Accelerator.NONE
        ):
            if state.json_output:
                emit_json(
                    build_envelope(
                        "error",
                        "run",
                        exit_code=1,
                        reason="accelerator_rejected",
                        http_status=400,
                    )
                )
            typer.echo(
                f"[colab] Backend rejected accelerator '{accelerator.value}'. "
                "You may not have quota or entitlement for this accelerator on "
                "your account. Try a different one (e.g. --gpu T4) or omit "
                "--gpu/--tpu for a CPU runtime.",
                err=True,
            )
            raise typer.Exit(code=1)
        if state.json_output:
            emit_json(
                build_envelope(
                    "error",
                    "run",
                    exit_code=1,
                    reason="assign_failed",
                    http_status=get_status_code(e),
                )
            )
        raise

    if isinstance(res, PostAssignmentResponse):
        token = res.runtime_proxy_info.token
        url = res.runtime_proxy_info.url
        endpoint = res.endpoint
    else:
        token = (
            res.runtime_proxy_info.token
            if hasattr(res, "runtime_proxy_info")
            else getattr(res, "runtime_proxy_token", "")
        )
        url = res.runtime_proxy_info.url if hasattr(res, "runtime_proxy_info") else ""
        endpoint = res.endpoint

    s = SessionState(
        name=name,
        token=token,
        url=url,
        endpoint=endpoint,
        variant=variant.value,
        accelerator=accelerator.value,
        machine_shape=(
            Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name
        ),
    )

    if no_keepalive:
        # With `--no-keepalive`, `run` sends no pre-flight ping and starts no daemon.
        s.keep_alive_disabled = True
        state.store.add(s)
    else:
        # Pre-flight keep-alive: same scope-detection dance as `colab new` so a
        # missing OAuth scope doesn't leak a billable assignment.
        try:
            state.client.keep_alive_assignment(endpoint)
        except ColabRequestError as e:
            if get_status_code(e) == 403 and _is_scope_error(e):
                if state.json_output:
                    emit_json(
                        build_envelope(
                            "error",
                            "run",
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
                try:
                    state.client.unassign(endpoint)
                except Exception:
                    pass
                raise typer.Exit(code=1)
            # Other failures: don't block — the daemon will retry.
            _record_keep_alive_failure(s)
        else:
            # `else`, not just falling through past `except` -- must only run
            # when the ping genuinely succeeded, not on a tolerated failure.
            _record_keep_alive_success(s)

        # AGENTS.md item 17: persist BEFORE spawning the daemon so the daemon's
        # initial state.store.get(name) doesn't race the parent.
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
            "via": "run",
            "keep_alive_disabled": no_keepalive,
        },
    )
    typer.echo(f"[colab] Session READY ({name}). Executing {script}...", err=True)

    # ----- Execute the script -------------------------------------------------
    exit_code = 0
    cleanup_reason = "run_completed"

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
    )

    terminal_pruned: Optional[bool] = None
    try:
        # Same /content prelude as `colab exec` for consistency.
        try:
            runtime.execute_code(
                "import os; os.makedirs('/content', exist_ok=True); "
                "os.chdir('/content')"
            )
        except Exception as e:
            if is_terminal_error(e):
                terminal_pruned = _handle_terminal_session_error(name)
                if state.json_output:
                    emit_json(
                        build_envelope(
                            "error",
                            "run",
                            exit_code=1,
                            reason=(
                                "session_lost"
                                if terminal_pruned
                                else "session_access_failed"
                            ),
                            http_status=get_status_code(e),
                        )
                    )
                raise typer.Exit(1)
            # Genuine transport-level failure during the preflight call
            # (e.g. a just-created kernel dropping its websocket before the
            # reply arrives -- observed live). Best-effort: give --json
            # callers a JSON body instead of a bare traceback before it
            # propagates; cleanup still happens via the outer `finally`.
            if state.json_output:
                emit_json(
                    build_envelope(
                        "error", "run", exit_code=1, reason="preflight_failed"
                    )
                )
            raise

        payload = _build_script_payload(script, script_args, env_vars)
        s.running = f"run({os.path.basename(script)})"
        s.last_execution = (
            script,
            None,
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        state.store.add(s)

        outputs = None
        try:
            outputs = runtime.execute_code(
                payload,
                # display_output/`_make_run_output_hook` write straight to
                # sys.stdout for stream outputs -- bypassing typer.echo, so
                # the --json redirect wrapper can't catch them. Suppress the
                # hook entirely under --json (same as exec_command) so
                # stdout carries the JSON envelope only.
                output_hook=(
                    None if state.json_output else _make_run_output_hook()
                ),
                timeout=timeout,
            )
        except Exception:
            # Genuine transport-level failure. Cleanup still happens via the
            # outer finally; surface non-zero exit so callers/CI notice.
            exit_code = 1
            cleanup_reason = "run_failed"
            if state.json_output:
                # Best-effort: give --json callers a JSON body instead of a
                # bare traceback, even though the transport exception below
                # still propagates (teardown needs to run either way).
                emit_json(
                    build_envelope("error", "run", exit_code=1, reason="run_failed")
                )
            raise
        else:
            exit_code = _exit_code_from_outputs(outputs)
            if exit_code != 0:
                cleanup_reason = "run_failed"
            state.history.log_event(
                name,
                "execution",
                {
                    "code": payload,
                    "outputs": outputs,
                    "via": "run",
                    # Provenance: see the matching comment at exec's
                    # equivalent log_event call in execution.py for why
                    # this is logged as-is, no redaction.
                    "invocation": {
                        "script": script,
                        "script_args": script_args,
                        "tpu": tpu,
                        "gpu": gpu,
                        "keep": keep,
                        "timeout": timeout,
                        "env": env_vars,
                        "preflight_check": preflight_check,
                        "high_mem": high_mem,
                    },
                },
            )
    finally:
        current_session = _clear_running_state(name, s, terminal_pruned)
        if current_session is not None:
            s = current_session
        # Best-effort runtime close (keeps remote kernel alive for --keep).
        try:
            runtime.stop()
        except Exception:
            pass

        if not keep:
            _teardown(name, s, reason=cleanup_reason)

    if state.json_output:
        status = "ok" if exit_code == 0 else "job_raised"
        reason = None if exit_code == 0 else "job_raised"
        emit_json(
            build_envelope(
                status,
                "run",
                exit_code=exit_code,
                reason=reason,
                outputs=json_safe_outputs(outputs, strip=not state.no_strip_ansi),
            ),
            model=RunEnvelope,
        )
        return

    if exit_code != 0:
        raise typer.Exit(exit_code)


def _teardown(name: str, s: SessionState, *, reason: str) -> None:
    """Best-effort full session teardown: kill the keep-alive daemon, ask the
    remote kernel to shut down, unassign the VM, and remove local state.

    Mirrors `commands.session.stop` but with a richer history event reason and
    swallowing all errors (we don't want a teardown failure to mask the user's
    exit code).
    """
    from colab_cli.common import kill_process, state

    typer.echo(f"[colab] Stopping session '{name}'...", err=True)
    if s.keep_alive_pid:
        try:
            kill_process(s.keep_alive_pid)
        except Exception:
            pass

    try:
        rt = ColabRuntime(s.url, s.token, kernel_id=s.kernel_id)
        rt.stop(shutdown_kernel=True)
    except Exception:
        pass

    try:
        state.client.unassign(s.endpoint)
    except Exception:
        typer.echo(
            f"[colab] WARNING: failed to unassign '{name}' -- the VM may "
            f"still be billing. Local tracking was kept so you can retry "
            f"with `colab stop -s {name}`.",
            err=True,
        )
        return

    try:
        state.store.remove(name)
    except Exception:
        pass

    try:
        state.history.log_event(name, "session_terminated", {"reason": reason})
    except Exception:
        pass
    typer.echo("[colab] Session terminated.", err=True)


def register(app: typer.Typer) -> None:
    # `context_settings` lets unknown args after the script path flow through
    # as positional `script_args` so users can pass `--flags-for-the-script`
    # without Typer trying to consume them.
    app.command(
        name="run",
        context_settings={
            "allow_extra_args": True,
            "ignore_unknown_options": True,
        },
    )(run_command)
