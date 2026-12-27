---
log:
2026-12-26: `run` accepts `--allocator api`, which allocates the VM through the Colab API's create_runtime and records a pending API runtime record in sessions.json before the create request (issue #100; see `docs/01_session_management.md` section 1a). With `--allocator api`, `run`, and every later command on a session kept with `--keep`, waits up to 60 s for the kernel websocket to open instead of 10 s (issue #102).

2026-09-13: A proxy 401/404 during `run` preflight now uses guarded assignment reconciliation instead of unconditionally pruning local state. JSON reports `session_lost` only for confirmed absence and `session_access_failed` when the assignment remains or the server check is inconclusive. With `--keep`, the finalizer skips persistence after confirmed pruning and otherwise re-reads the refreshed `SessionState` before clearing `running`, preventing stale credentials from being restored. Default `run` still performs its documented one-shot teardown; retention assertions therefore exercise `run --keep`. The shared refresh path was live-verified through `exec` on a real CPU assignment; `run --keep` final-store behavior is covered with known-answer state tests.

2026-08-12: Added an opt-in import pre-flight (`--preflight-check`), and `--output-log <directory>` unique-per-run filenames for `exec-async` -- see `docs/02_execution_and_interactive.md`'s 2026-08-12 entry for the full combined writeup of both fixes (this file covers the `run`-side half). New `src/colab_cli/import_check.py` module, `check_imports()`. Shipped always-on first, then flipped to opt-in the same day after live-testing surfaced that it hard-blocked `import torch` at module scope -- the exact GPU shebang workflow this doc demonstrates -- on any machine where torch isn't in the CLI's own local environment, even though torch is preinstalled on every real Colab runtime. The check genuinely cannot tell "missing everywhere" apart from "missing only l…
2026-08-09: [upstream] Added `--high-mem` flag (passthrough to session creation; sends `shape=hm` on assign when supported).
2026-05-12: Initial design and implementation of `colab run <script.py> [args...]`. Combines `colab new` + `colab exec` + `colab stop` into a single fire-and-forget invocation so a Python file can use `#!/usr/bin/env -S  mighty-colab run` as a shebang line and execute on a freshly-allocated Colab VM. Adds `--keep` (skip auto-stop), `--gpu` / `--tpu` (passthrough to session creation), `-s/--session` (name the ephemeral session), and propagates the script's exit status (non-zero on any uncaught exception in the kernel). The script's `sys.argv` is re-set inside the kernel to mirror native `python script.py arg1 arg2` semantics, and `__name__` is set to `"__main__"`.
2026-05-12: Native CPython exit-code semantics for `sys.exit()` / `raise SystemExit(...)` from the script body. The Colab kernel reports a `SystemExit` as `output_type=='error'`, which under the previous logic would have (a) printed the IPython traceback (`An exception has occurred, use %tb...`) and (b) flagged the run as a failure regardless of the integer exit code. Now: `sys.exit()` / `sys.exit(0)` exit 0 silently; `sys.exit(N)` exits N; `sys.exit('msg')` exits 1 (matching CPython). The IPython "To exit: use 'exit', 'quit', or Ctrl-D." UserWarning is filtered via the prelude. Encoded after running `examples/gpu_hello.py` end-to-end and seeing the noisy `SystemExit: 0` traceback at the end of an otherwise-successful GPU run.
2026-06-04: Bumped the default value of the `--timeout` flag from 10.0s to 30.0s so short-but-silent tasks aren't prematurely killed out of the box. Mirrors the same change for `colab exec`.
2026-08-11: Added `__file__` to the prelude (previously only `sys.argv`/`__name__`), and extracted the whole prelude into `_build_script_prelude()` in `commands/execution.py` so `exec -f` gets the identical treatment -- it had none of the three before. Fixes a real reported incident (`docs/AGENT_USABILITY_LEARNINGS.md`): module-scope code referencing `__file__` (e.g. `os.path.dirname(os.path.abspath(__file__))` to locate a sibling module) raised `NameError` and crashed a billing run. `__file__` is set to a synthetic `<mighty-colab-exec:basename>` sentinel rather than the caller's real local path, deliberately -- nothing from the local filesystem exists on the VM, so a plausible-looking real path would be more misleading than an obviously-fake one. Verified live: the exact incident pattern no longer crashes under `run` or `exec -f`.
---

# Design: `colab run` — Shebang-Compatible One-Shot Execution

## Motivation
Inspired by the `llm` shebang pattern (https://til.simonwillison.net/llms/llm-shebang), users should be able to write a single self-contained Python file with a shebang line that:

1. Allocates a Colab VM according to user-supplied flags (CPU / GPU / TPU).
2. Executes the body of the file on that VM.
3. Tears the VM down when execution finishes — UNLESS told otherwise.

This is the natural ergonomic top-end of `colab-cli`: no boilerplate, no stale sessions, a single file is the unit of work.

## User Surface

```
colab run [OPTIONS] SCRIPT [SCRIPT_ARGS]...
```

| Flag | Type | Default | Purpose |
|---|---|---|---|
| `SCRIPT` | positional | — | Local path to a `.py` file. Required. |
| `SCRIPT_ARGS` | variadic | — | Extra args forwarded to the script as `sys.argv[1:]`. |
| `-s`, `--session` | str | auto | Name the ephemeral session (helpful with `--keep`). Auto-generated as `run-<6 hex>` if omitted. |
| `--gpu` | str | None | Same set as `colab new --gpu` (T4, L4, G4, H100, A100). |
| `--tpu` | str | None | Same set as `colab new --tpu` (v5e1, v6e1). |
| `--high-mem` | bool | False | Same as `colab new --high-mem` — request high-RAM when supported. |
| `--keep` | bool | False | Do **not** stop the session after the script finishes. |
| `--timeout` | float | 30.0 | Timeout in seconds for code execution to prevent hanging on silent tasks. |
| `--preflight-check` | bool | False | Opt in to a local import check before a VM is allocated (see "Import pre-flight" below). Off by default. |
| `--allocator` | `tunnel` or `api` | `tunnel` | How to allocate the VM: `/tun/m/assign`, or the Colab API's create_runtime. `api` needs a quota project. See `docs/01_session_management.md` section 1a. |

### Shebang usage
With `--keep` and `--gpu` baked into the shebang line, an entire one-file workload becomes:

```python
#!/usr/bin/env -S  mighty-colab run --gpu T4
import torch
print(torch.cuda.get_device_name(0))
```

`chmod +x` and `./script.py` is then a single-step "rent a GPU, run, return".

> The `-S` flag of `env` is necessary on Linux/macOS to allow multiple words after `colab run` in a shebang line; without it the kernel passes the whole tail as one argument.

## Import pre-flight

`run` transmits only the script's *text* -- nothing else travels with it,
no sibling files, no directory structure. A script whose module-scope
code resolves a sibling path via `os.path.dirname(os.path.abspath(__file__))`
can import cleanly locally (the real repo structure is genuinely present)
and still `ModuleNotFoundError` on the remote VM, where `/content` starts
empty and `__file__` is the synthetic sentinel described below.

With `--preflight-check` passed, `run` imports the script via
`check_imports()` (`src/colab_cli/import_check.py`), before allocating a
VM,
the same way it will be faked remotely: the file loads from its real
absolute path (so genuinely-installed packages resolve normally), but
the loaded module's `__file__` is overridden to the same
`<mighty-colab-exec:basename>` sentinel `_build_script_prelude` sets, and
the check subprocess's CWD is a fresh empty scratch directory -- mirroring
`/content`'s own "starts empty" property, since `__file__`-relative path
math resolves against CWD once `__file__` has no real path in it. Skipping
either half would let a script whose sys.path hack only works because the
real local repo structure happens to be sitting there falsely pass.

The check imports the file as an ordinary module (`importlib.util`,
never `__name__ == "__main__"`), so code correctly guarded by
`if __name__ == "__main__":` does not execute during the check. A hard
subprocess timeout (30s default) backstops scripts with genuinely
unguarded module-scope work.

On failure, `run` stops here (`state.client.assign` is never called):
`reason="import_check_failed"`, `message` carries the raw import error,
and `hint` distinguishes two causes -- a script that added to `sys.path`
(bundle the code into the script, or fork a deployable subset with no
repo-relative imports) versus a plain missing package (install it on the
remote before running). A pass that still added to `sys.path` prints a
warning to stderr and proceeds -- worth flagging even when it happens to
work, since that path still won't exist on a real remote run.

Not wired into `exec -f`: that command runs against an
already-provisioned session, so there's no VM-provisioning cost the
check would save there.

**Why opt-in, not default-on**: the check can only report what imports
locally, in the CLI's own Python environment -- it has no visibility
into what's actually installed on the Colab image. A GPU shebang script
like the one earlier in this doc (`import torch` at module scope) fails
this check on any machine where the CLI's own environment doesn't have
`torch` installed, even though `torch` is preinstalled on every real
Colab runtime -- the local answer and the remote answer are genuinely
different questions here, and the check can't tell them apart. GPU/ML
packages missing locally but present on the Colab image is the *common*
case for this tool, not an edge case, so defaulting the check on would
penalize the majority workload to catch a narrower failure class
(sibling imports that provably won't exist remotely regardless of what's
installed where). `--preflight-check` opts in when the caller wants that
extra local check anyway -- e.g. CI, or a script known not to depend on
anything GPU-specific.

## Behavior

1. **Allocate**: Creates a fresh session (mirrors `colab new` end-to-end: `assign` → keep-alive pre-flight → spawn keep-alive daemon → persist `SessionState`). With `--no-keepalive` there is no pre-flight and no daemon, and the session records `keep_alive_disabled`. Session name defaults to `run-<6 hex>`. With `--allocator api` the VM is allocated through the Colab API, and the kernel websocket gets up to 60 s to open. While another `new` or `run --allocator api` is allocating the same session name, `run` exits 1 with reason `allocation_in_progress` before any request.
2. **Execute**: Reads the script file. Prepends a deterministic prelude (`_build_script_prelude()`, `commands/execution.py` -- shared with `exec -f`, see `docs/02_execution_and_interactive.md`) that re-sets `sys.argv`, `__name__`, and `__file__` so the script body sees the same execution context as `python script.py arg1 arg2`:
   ```python
   import sys
   sys.argv = ['<basename>', 'arg1', 'arg2', ...]
   __name__ = '__main__'
   __file__ = '<mighty-colab-exec:<basename>>'
   ```
   `__file__` is a synthetic sentinel, not the caller's real local path -- nothing from the local filesystem exists on the VM, so a plausible-looking real path would be more misleading than an obviously-synthetic one (`open(__file__)` fails clearly on the sentinel instead of confusingly on a fake real path). Then executes the script body in the same kernel cell so any `if __name__ == "__main__":` guard fires.
3. **Detect failure**: If the kernel returns any output of `output_type == "error"` (uncaught exception, syntax error, etc.) the CLI exits non-zero.
4. **Tear down**: In a `finally` block, unless `--keep` was passed, the CLI:
   - Sends `runtime.stop(shutdown_kernel=True)` (best-effort).
   - Calls `state.client.unassign(endpoint)` to free the billable VM.
   - Removes the session from `StateStore`.
   - Kills the keep-alive daemon (`kill_process(s.keep_alive_pid)`).
   - Logs `session_terminated` with `reason="run_completed"` (or `"run_failed"`).

If `--keep` is set, the session remains visible in `colab sessions` and `colab status` and can be reused with `colab exec -s <name>`, `colab repl -s <name>`, etc., until the user runs `colab stop` (or the keep-alive daemon hits its 24h cap).

## AGENTS.md Constraints Honoured
- **Item 7 (no background threads)**: The keep-alive daemon is the existing detached process from `colab new`; this command introduces no new threads.
- **Item 10 (live probes allocate real resources)**: The teardown is in a `try/finally` so an exception during execution still releases the VM. Tests assert `unassign` is called even when the script errors.
- **Item 16 (daemon flag propagation)**: Reuses `spawn_keep_alive(...)` which already propagates `--auth` and `--config`.
- **Item 17 (persist-before-spawn)**: Uses the same persist-before-spawn pattern as `colab new`.

## Testing Strategy (TDD)

### Unit tests (`tests/test_run.py`)
1. **`test_run_basic_flow`** — Happy path: create session, execute script, unassign on exit. Mocks `client.assign`, `client.unassign`, `ColabRuntime`. Asserts unassign is called.
2. **`test_run_keep_skips_unassign`** — With `--keep`, `unassign` is NOT called and the session remains in the store.
3. **`test_run_passes_argv`** — `colab run script.py a b c` results in a kernel `execute_code` call whose payload contains `sys.argv = ['script.py', 'a', 'b', 'c']`.
4. **`test_run_sets_dunder_main`** — The execute payload contains `__name__ = '__main__'`.
5. **`test_run_propagates_error_exit_code`** — When `runtime.execute_code` returns an output of `output_type == "error"`, the CLI exits non-zero AND still calls `unassign`.
6. **`test_run_with_gpu_flag`** — `colab run --gpu T4 script.py` calls `client.assign(..., variant=GPU, accelerator=T4)`.
7. **`test_run_missing_script_errors`** — `colab run` with no script path errors out (Typer-level).
8. **`test_run_nonexistent_script_errors_before_assign`** — `colab run does-not-exist.py` MUST exit non-zero **without** calling `client.assign` so users don't burn a VM on a typo.
9. **`test_run_unassign_called_on_exception_during_execute`** — If `runtime.execute_code` raises, unassign is still called (try/finally guarantee).

### Integration test (`integration/repro_run_command/test.sh`)
- Write a tiny script that prints its argv and exits 0.
- Run `colab run /tmp/script.py hello world`.
- Assert stdout contains `argv=['script.py', 'hello', 'world']`.
- Assert `colab sessions` returns "No active sessions" afterward (cleanup happened).
- Repeat with `--keep`: assert the session shows up in `colab sessions`, then call `colab stop` to clean up.
