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

import enum
from typing import Annotated, List, Optional
from unittest.mock import MagicMock, patch

import click
import pytest
import typer
import typer.main

from colab_cli.cli import app
from colab_cli.client import Accelerator, AssignmentVariant, Shape
from colab_cli.mcp_server import (
    EXCLUDED_COMMANDS,
    build_tools,
    invoke_command,
)


def _listed_assignment(endpoint, variant, accelerator, token, url):
    return MagicMock(
        endpoint=endpoint,
        variant=variant,
        accelerator=accelerator,
        machine_shape=Shape.STANDARD,
        runtime_proxy_info=MagicMock(token=token, url=url),
    )


@pytest.fixture(scope="module")
def click_group():
    return typer.main.get_command(app)


@pytest.fixture(scope="module")
def tools_and_commands(click_group):
    return build_tools(click_group)


# --- scanning: which commands get exposed -----------------------------------


def test_excludes_interactive_and_internal_commands(click_group, tools_and_commands):
    """ssh/repl/console/edit/drivemount must never become MCP tools -- they
    block on a live terminal, an editor, or a Drive re-auth ceremony. `auth`
    and `keep-alive` are covered separately since they're excluded via
    Click's `hidden` flag rather than by name."""
    tools, _ = tools_and_commands
    names = {t.name for t in tools}

    assert names.isdisjoint(EXCLUDED_COMMANDS)
    for interactive in ("ssh", "repl", "console", "edit", "drivemount", "mcp", "help", "pay"):
        assert interactive not in names


def test_excludes_hidden_commands(click_group, tools_and_commands):
    tools, _ = tools_and_commands
    names = {t.name for t in tools}

    hidden_names = {n for n, c in click_group.commands.items() if c.hidden}
    assert hidden_names, "expected at least one hidden command in the real CLI"
    assert names.isdisjoint(hidden_names)


def test_includes_ordinary_scriptable_commands(tools_and_commands):
    tools, _ = tools_and_commands
    names = {t.name for t in tools}

    for scriptable in ("new", "stop", "status", "sessions", "adopt", "exec", "run"):
        assert scriptable in names


def test_exec_async_is_exposed(tools_and_commands):
    """exec-async returns almost instantly regardless of the submitted
    script's runtime -- it's the right shape for MCP's single request/
    response model (unlike log -f, which wants genuinely incremental
    updates). Must stay a tool."""
    tools, _ = tools_and_commands
    names = {t.name for t in tools}
    assert "exec-async" in names


def test_log_follow_is_not_an_mcp_tool_parameter(tools_and_commands):
    """log -f blocks a single MCP call for the entire duration of a
    background job (potentially unbounded) and only returns output once,
    at the very end -- not incrementally. Claude Desktop (and MCP's plain
    request/response tool-call model generally) doesn't support that. The
    rest of `log` (session listing, structured history, -n/-t/-o) is fast
    and bounded, so only the `follow` parameter is excluded, not the whole
    command."""
    tools, _ = tools_and_commands
    by_name = {t.name: t for t in tools}
    assert "log" in by_name
    assert "follow" not in by_name["log"].input_schema["properties"]
    # The rest of `log` must still work over MCP.
    assert "session" in by_name["log"].input_schema["properties"]
    assert "lines" in by_name["log"].input_schema["properties"]


def test_log_tail_is_exposed_over_mcp(tools_and_commands):
    """--tail is the MCP-safe replacement for --follow: a single bounded
    synchronous file read, no polling, no liveness wait -- it needs no
    entry in EXCLUDED_PARAMS at all, unlike --follow."""
    tools, _ = tools_and_commands
    by_name = {t.name: t for t in tools}
    assert "tail" in by_name["log"].input_schema["properties"]
    assert by_name["log"].input_schema["properties"]["tail"]["type"] == "boolean"


def test_build_kwargs_ignores_follow_even_if_a_client_sends_it(click_group):
    """Defense in depth: even if some MCP client sends `follow` anyway
    (schemas aren't always strictly enforced), it must never reach the
    `log` command's callback -- it must fall back to the callback's own
    `False` default rather than blocking the MCP call indefinitely."""
    from colab_cli.mcp_server import _build_kwargs

    log_cmd = click_group.commands["log"]
    with click.Context(log_cmd, info_name="log") as ctx:
        kwargs = _build_kwargs(log_cmd, {"session": "s1", "follow": True}, ctx)

    assert "follow" not in kwargs


def test_every_tool_has_a_description(tools_and_commands):
    tools, _ = tools_and_commands
    for tool in tools:
        assert tool.description, f"{tool.name} has no description"


def test_help_option_is_not_a_tool_parameter(tools_and_commands):
    tools, _ = tools_and_commands
    for tool in tools:
        assert "help" not in tool.input_schema["properties"]


# --- schema generation for real, representative commands --------------------


def test_run_schema_types(tools_and_commands):
    """Regression guard: Typer builds params from its own vendored
    `typer._click.types.*` classes, not `click.types.*` -- an `isinstance`
    check against the real `click` module silently never matches, which
    previously mis-typed every bool/int/float param as "string"."""
    tools, _ = tools_and_commands
    by_name = {t.name: t for t in tools}
    props = by_name["run"].input_schema["properties"]

    assert props["script"]["type"] == "string"
    assert props["keep"]["type"] == "boolean"
    assert props["keep"]["default"] is False
    assert props["timeout"]["type"] == "number"
    assert props["timeout"]["default"] == 30.0
    assert by_name["run"].input_schema["required"] == ["script"]


@pytest.mark.parametrize("tool", ["new", "run"])
def test_no_keepalive_is_a_boolean_tool_parameter(tools_and_commands, tool):
    tools, _ = tools_and_commands
    props = {t.name: t for t in tools}[tool].input_schema["properties"]

    assert props["no_keepalive"]["type"] == "boolean"
    assert props["no_keepalive"]["default"] is False


def test_run_variadic_and_repeatable_params_are_arrays(tools_and_commands):
    """click-mcp's own schema builder mis-typed `multiple=True` options and
    variadic (nargs=-1) arguments as plain strings; make sure ours doesn't."""
    tools, _ = tools_and_commands
    by_name = {t.name: t for t in tools}
    props = by_name["run"].input_schema["properties"]

    assert props["script_args"]["type"] == "array"
    assert props["script_args"]["items"]["type"] == "string"
    assert props["env"]["type"] == "array"
    assert props["env"]["items"]["type"] == "string"


def test_adopt_schema_matches_command(tools_and_commands):
    tools, _ = tools_and_commands
    by_name = {t.name: t for t in tools}
    props = by_name["adopt"].input_schema["properties"]

    assert props["endpoint"]["type"] == "string"
    assert props["orphanage"]["type"] == "boolean"
    assert props["name"]["type"] == "string"
    assert "required" not in by_name["adopt"].input_schema


def test_version_description_returns_actual_version(click_group):
    # `tools_and_commands` is module-scoped and built once, before this
    # patch takes effect -- reading it here would just see whatever version
    # was installed the first time any test in this module touched the
    # fixture. Build tools fresh, inside the patched context, instead.
    with (
        patch("colab_cli.auto_update._is_editable_install", return_value=False),
        patch("colab_cli.auto_update.installed_version") as mock_version,
    ):
        mock_version.return_value = "1.2.3"
        tools, _ = build_tools(click_group)
        by_name = {t.name: t for t in tools}
        tool = by_name["version"]
        description = tool.description
        assert description == "Version: 1.2.3"


# --- dispatch: invoking a Click command's callback in-process ---------------


def test_invoke_command_runs_and_captures_stdout(tools_and_commands, mock_common_state):
    _, commands = tools_and_commands
    mock_common_state.store.list.return_value = {}
    mock_common_state.client.list_assignments.return_value = [
        _listed_assignment("ep1", AssignmentVariant.GPU, Accelerator.T4, "tok", "http://u"),
    ]

    ok, text = invoke_command("adopt", commands["adopt"], {"endpoint": "ep1"})

    assert ok is True
    assert "Successfully adopted session as 'ep1'" in text
    mock_common_state.store.add.assert_called_once()


def test_invoke_command_captures_stderr_error_messages(tools_and_commands, mock_common_state):
    """Commands report user errors via `typer.echo(..., err=True)` before
    raising `typer.Exit`. Losing stderr would leave the MCP caller with only
    a bare exit code instead of the actual reason."""
    _, commands = tools_and_commands

    ok, text = invoke_command("adopt", commands["adopt"], {})

    assert ok is False
    assert "Provide an ENDPOINT to adopt, or use --orphanage" in text


def test_invoke_command_reports_missing_required_argument(tools_and_commands, mock_common_state):
    _, commands = tools_and_commands

    ok, text = invoke_command("run", commands["run"], {})

    assert ok is False
    assert "script" in text.lower()


def test_invoke_command_applies_defaults_for_omitted_optional_args(
    tools_and_commands, mock_common_state
):
    """Omitting an optional MCP argument must fall back to the command's own
    Click default, not `None`/a missing kwarg crash."""
    _, commands = tools_and_commands
    mock_common_state.store.list.return_value = {}
    mock_common_state.client.list_assignments.return_value = [
        _listed_assignment(
            "ep2", AssignmentVariant.DEFAULT, Accelerator.NONE, "tok2", "http://u2"
        ),
    ]

    # `name` omitted entirely -- adopt() must default it to the endpoint.
    ok, _ = invoke_command("adopt", commands["adopt"], {"endpoint": "ep2"})

    assert ok is True
    saved = mock_common_state.store.add.call_args.args[0]
    assert saved.name == "ep2"


def test_invoke_command_unknown_tool_name_is_not_registered(tools_and_commands):
    _, commands = tools_and_commands
    assert "ssh" not in commands
    assert "does-not-exist" not in commands


# --- a minimal synthetic command, decoupled from CLI business logic ---------


@click.command()
@click.option("--count", type=int, required=True, help="How many")
@click.option("--flag", is_flag=True, help="A boolean flag")
@click.option("--tag", multiple=True, help="Repeatable string option")
def _sample(count, flag, tag):
    """A synthetic command for isolated schema/dispatch tests."""
    click.echo(f"count={count} flag={flag} tags={list(tag)}")


@click.command()
def _sample_ansi():
    """A synthetic command emitting IPython-style colored traceback text."""
    click.echo(
        "\x1b[0;31m---------------------------------------------------------"
        "------------------\x1b[0m\x1b[0;31mCalledProcessError\x1b[0m"
        "Traceback (most recent call last)"
    )


def test_invoke_command_strips_ansi_escape_codes():
    """Regression test for the raw \\x1b[0;31m-style SGR codes IPython's
    colored traceback formatter embeds in Colab kernel error output --
    unreadable noise for an MCP client, even though a human terminal wants
    them. Stripped only at this MCP boundary; the CLI's own stdout/stderr
    keeps its color for direct terminal use."""
    group = click.Group(commands={"sample-ansi": _sample_ansi})
    _, commands = build_tools(group)

    ok, text = invoke_command("sample-ansi", commands["sample-ansi"], {})

    assert ok is True
    assert "\x1b" not in text
    assert "[0;31m" not in text
    assert "CalledProcessError" in text


def test_synthetic_command_schema_and_dispatch():
    group = click.Group(commands={"sample": _sample})
    tools, commands = build_tools(group)

    assert len(tools) == 1
    schema = tools[0].input_schema
    assert schema["properties"]["count"]["type"] == "integer"
    assert schema["properties"]["flag"]["type"] == "boolean"
    assert schema["properties"]["tag"]["type"] == "array"
    assert schema["required"] == ["count"]

    ok, text = invoke_command("sample", commands["sample"], {"count": 3, "tag": ["a", "b"]})
    assert ok is True
    assert text == "count=3 flag=False tags=['a', 'b']"


# --- a synthetic Typer command: Typer parameters carry no Click `type` ------


class _Colour(str, enum.Enum):
    red = "red"
    blue = "blue"


_typer_sample_app = typer.Typer()


@_typer_sample_app.command(name="typer-sample")
def _typer_sample(
    name: Annotated[str, typer.Argument(help="A positional string")],
    extra: Annotated[Optional[List[str]], typer.Argument(help="Variadic strings")] = None,
    count: Annotated[int, typer.Option(help="An integer")] = 1,
    ratio: Annotated[float, typer.Option(help="A float")] = 0.5,
    loud: Annotated[bool, typer.Option(help="A boolean flag")] = False,
    tag: Annotated[Optional[List[str]], typer.Option(help="Repeatable string")] = None,
    colour: Annotated[_Colour, typer.Option(help="An enum choice")] = _Colour.red,
):
    """A synthetic Typer command for schema and dispatch tests."""
    typer.echo(
        f"name={name!r} extra={extra!r} count={count!r} ratio={ratio!r} "
        f"loud={loud!r} tag={tag!r} colour={colour.value!r}"
    )


_typer_sample_app.command(name="other")(lambda: None)


@pytest.fixture(scope="module")
def typer_sample_tool():
    tools, commands = build_tools(typer.main.get_command(_typer_sample_app))
    by_name = {t.name: t for t in tools}
    name = "typer-sample"
    return by_name[name], commands[name]


def test_typer_parameters_get_json_schema_types_from_their_annotations(typer_sample_tool):
    tool, _ = typer_sample_tool
    props = tool.input_schema["properties"]

    assert props["name"]["type"] == "string"
    assert props["count"] == {"type": "integer", "description": "An integer", "default": 1}
    assert props["ratio"]["type"] == "number"
    assert props["loud"]["type"] == "boolean"
    assert props["extra"] == {
        "type": "array",
        "items": {"type": "string"},
        "description": "Variadic strings",
    }
    assert props["tag"]["type"] == "array"
    assert props["tag"]["items"] == {"type": "string"}
    assert tool.input_schema["required"] == ["name"]


def test_typer_enum_parameter_schema_lists_the_enum_values(typer_sample_tool):
    tool, _ = typer_sample_tool
    colour = tool.input_schema["properties"]["colour"]

    assert colour["type"] == "string"
    assert colour["enum"] == ["red", "blue"]
    assert colour["default"] == "red"
    assert type(colour["default"]) is str


def test_typer_tool_call_coerces_string_values_to_the_annotated_types(typer_sample_tool):
    _, cmd = typer_sample_tool
    ok, text = invoke_command(
        "typer-sample",
        cmd,
        {
            "name": "n",
            "extra": ["x", "y"],
            "count": "3",
            "ratio": "1.5",
            "loud": True,
            "tag": ["a", "b"],
            "colour": "blue",
        },
    )

    assert ok is True, text
    assert text == (
        "name='n' extra=['x', 'y'] count=3 ratio=1.5 "
        "loud=True tag=['a', 'b'] colour='blue'"
    )


def test_typer_tool_call_uses_defaults_for_omitted_optional_parameters(typer_sample_tool):
    _, cmd = typer_sample_tool
    ok, text = invoke_command("typer-sample", cmd, {"name": "n"})

    assert ok is True, text
    assert text == (
        "name='n' extra=None count=1 ratio=0.5 loud=False tag=None colour='red'"
    )


def test_typer_tool_call_rejects_a_value_that_does_not_match_the_annotation(typer_sample_tool):
    _, cmd = typer_sample_tool
    ok, text = invoke_command("typer-sample", cmd, {"name": "n", "count": "three"})

    assert ok is False
    assert "count" in text


def test_typer_tool_call_rejects_a_value_outside_the_enum(typer_sample_tool):
    _, cmd = typer_sample_tool
    ok, text = invoke_command("typer-sample", cmd, {"name": "n", "colour": "green"})

    assert ok is False
    assert "colour" in text


def _job_store(tmp_path):
    from colab_cli.job.store import JobStore

    return JobStore(tmp_path / "jobs")


def _done_envelope(job_id):
    from colab_cli.job.models import Cleanup, JobEnvelope, Offload, Supervisor, Workload

    return JobEnvelope(
        job_id=job_id,
        workload=Workload.SUCCEEDED,
        exit_code=0,
        offload=Offload.OK,
        cleanup=Cleanup.RELEASED,
        supervisor=Supervisor.FINISHED,
    )



def test_job_uri_roundtrip():
    from colab_cli.mcp_server import _job_id_from_uri, _job_uri

    assert _job_id_from_uri(_job_uri("my-job-123")) == "my-job-123"
    assert _job_id_from_uri("https://example.com") is None
    assert _job_id_from_uri("job://") is None


def test_job_list_watcher_fires_when_a_new_job_appears(tmp_path):
    """Closes the gap observed live: a fresh job created mid-session (a
    separate job apply process this server has no other visibility into)
    ran to completion with nobody subscribed, because the client only
    ever discovers resources at connect time. list_changed tells it to
    look again."""
    import asyncio

    from colab_cli.job.store import JobStore
    from colab_cli.mcp_server import JobListWatcher

    store = JobStore(tmp_path / "jobs")
    (store.job_dir("existing-job")).mkdir(parents=True)
    watcher = JobListWatcher(store, poll_interval=0.01)
    session = MagicMock()
    session.send_resource_list_changed = MagicMock(side_effect=lambda: asyncio.sleep(0))

    async def scenario():
        watcher.start(session)
        await asyncio.sleep(0.03)
        assert session.send_resource_list_changed.call_count == 0
        (store.job_dir("brand-new-job")).mkdir(parents=True)
        await asyncio.sleep(0.03)
        assert session.send_resource_list_changed.call_count == 1
        await watcher.stop()

    asyncio.run(scenario())


def test_job_list_watcher_fires_when_a_job_is_pruned(tmp_path):
    import asyncio
    import shutil

    from colab_cli.job.store import JobStore
    from colab_cli.mcp_server import JobListWatcher

    store = JobStore(tmp_path / "jobs")
    (store.job_dir("about-to-be-pruned")).mkdir(parents=True)
    watcher = JobListWatcher(store, poll_interval=0.01)
    session = MagicMock()
    session.send_resource_list_changed = MagicMock(side_effect=lambda: asyncio.sleep(0))

    async def scenario():
        watcher.start(session)
        shutil.rmtree(store.job_dir("about-to-be-pruned"))
        await asyncio.sleep(0.03)
        assert session.send_resource_list_changed.call_count == 1
        await watcher.stop()

    asyncio.run(scenario())


def test_job_list_watcher_does_not_fire_when_nothing_changes(tmp_path):
    import asyncio

    from colab_cli.job.store import JobStore
    from colab_cli.mcp_server import JobListWatcher

    store = JobStore(tmp_path / "jobs")
    (store.job_dir("steady-state")).mkdir(parents=True)
    watcher = JobListWatcher(store, poll_interval=0.01)
    session = MagicMock()
    session.send_resource_list_changed = MagicMock(side_effect=lambda: asyncio.sleep(0))

    async def scenario():
        watcher.start(session)
        await asyncio.sleep(0.05)
        assert session.send_resource_list_changed.call_count == 0
        await watcher.stop()

    asyncio.run(scenario())


def test_job_list_watcher_start_is_idempotent(tmp_path):
    import asyncio

    from colab_cli.job.store import JobStore
    from colab_cli.mcp_server import JobListWatcher

    store = JobStore(tmp_path / "jobs")
    watcher = JobListWatcher(store, poll_interval=0.01)
    session = MagicMock()

    async def scenario():
        watcher.start(session)
        first_task = watcher._task
        watcher.start(session)  # a second on_list_resources call
        assert watcher._task is first_task
        await watcher.stop()

    asyncio.run(scenario())


def test_job_list_watcher_stop_cancels_the_task(tmp_path):
    import asyncio

    from colab_cli.job.store import JobStore
    from colab_cli.mcp_server import JobListWatcher

    store = JobStore(tmp_path / "jobs")
    watcher = JobListWatcher(store, poll_interval=0.01)
    session = MagicMock()
    session.send_resource_list_changed = MagicMock(side_effect=lambda: asyncio.sleep(0))

    async def scenario():
        watcher.start(session)
        await watcher.stop()
        assert watcher._task is None
        (store.job_dir("after-stop")).mkdir(parents=True)
        await asyncio.sleep(0.03)
        assert session.send_resource_list_changed.call_count == 0

    asyncio.run(scenario())



def test_list_job_resources_reports_status(tmp_path):
    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import list_job_resources

    store = _job_store(tmp_path)
    (store.job_dir("planned-only")).mkdir(parents=True)
    store.write_envelope(JobEnvelope(job_id="still-running", workload=Workload.RUNNING))
    store.write_envelope(_done_envelope("finished"))

    resources = {r.name: r for r in list_job_resources(store)}

    assert set(resources) == {
        "jobs",
        "jobs (running)",
        "jobs (done)",
        "planned-only",
        "planned-only (logs)",
        "still-running",
        "still-running (logs)",
        "finished",
        "finished (logs)",
        # The write that finished the job appended its outcome event.
        "finished/events.jsonl",
    }
    assert resources["jobs"].uri == "jobs://"
    assert resources["jobs (running)"].uri == "jobs://running"
    assert resources["jobs (done)"].uri == "jobs://done"
    assert resources["planned-only"].uri == "job://planned-only"
    assert resources["planned-only (logs)"].uri == "job://planned-only/logs"
    assert resources["planned-only (logs)"].mime_type == "text/plain"
    assert "planned, not applied" in resources["planned-only"].description
    assert "running" in resources["still-running"].description
    assert "done" in resources["finished"].description
    json_resources = {
        name: r for name, r in resources.items()
        if not name.endswith("(logs)") and "/" not in name
    }
    assert resources["finished/events.jsonl"].uri == "job://finished/files/events.jsonl"
    assert resources["finished/events.jsonl"].mime_type == "application/x-ndjson"
    assert all(r.mime_type == "application/json" for r in json_resources.values())



def test_read_job_logs_resource_returns_synced_local_log(tmp_path):
    from colab_cli.job.store import RUNNER_LOG_FILE
    from colab_cli.mcp_server import read_job_logs_resource

    store = _job_store(tmp_path)
    store.write_envelope(_done_envelope("logged-job"))
    (store.job_dir("logged-job") / RUNNER_LOG_FILE).write_text("step 100: loss=0.5\n")

    result = read_job_logs_resource(store, "job://logged-job/logs")

    assert len(result.contents) == 1
    content = result.contents[0]
    assert content.uri == "job://logged-job/logs"
    assert content.mime_type == "text/plain"
    assert content.text == "step 100: loss=0.5\n"


def test_read_job_logs_resource_returns_empty_text_when_nothing_synced_yet(tmp_path):
    """A job that was just applied has no runner.log locally yet -- that
    is a normal, not-yet-synced state, not an error."""
    from colab_cli.mcp_server import read_job_logs_resource

    store = _job_store(tmp_path)
    store.write_envelope(_done_envelope("no-log-yet"))

    result = read_job_logs_resource(store, "job://no-log-yet/logs")

    assert result.contents[0].text == ""


def test_read_job_logs_resource_raises_for_unknown_job(tmp_path):
    from colab_cli.mcp_server import read_job_logs_resource

    store = _job_store(tmp_path)

    with pytest.raises(ValueError, match="no envelope"):
        read_job_logs_resource(store, "job://does-not-exist/logs")


def test_subscribing_to_a_job_logs_resource_is_a_silent_no_op(tmp_path):
    """Same reasoning as jobs://: runner.log changes on every poll tick,
    far too often to sensibly notify on."""
    import asyncio

    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(_done_envelope("logged-job"))
    subs = JobResourceSubscriptions(store)
    session = MagicMock()

    asyncio.run(subs.subscribe(session, "job://logged-job/logs"))  # must not raise

    assert subs._tasks == {}
    session.send_resource_updated.assert_not_called()


def test_read_jobs_list_resource_filters_running_and_done(tmp_path):
    """`jobs list --running`/`--done` exist as CLI filters; the resources
    must offer the same filtering, not just the unfiltered aggregate --
    an agent checking on several in-flight jobs at once shouldn't have
    to fetch everything and filter client-side."""
    import json

    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import read_jobs_list_resource

    store = _job_store(tmp_path)
    (store.job_dir("planned-only")).mkdir(parents=True)
    store.write_envelope(JobEnvelope(job_id="still-running", workload=Workload.RUNNING))
    store.write_envelope(_done_envelope("finished"))

    running = json.loads(
        read_jobs_list_resource(store, "jobs://running").contents[0].text
    )
    done = json.loads(read_jobs_list_resource(store, "jobs://done").contents[0].text)

    assert {r["job_id"] for r in running} == {"planned-only", "still-running"}
    assert {r["job_id"] for r in done} == {"finished"}


def test_read_jobs_list_resource_matches_job_list_rows(tmp_path):
    """One row builder for `jobs list --json` and `jobs://` -- this locks
    the two together so `jobs://` can never drift thinner than the CLI.
    """
    import json

    from colab_cli.commands.job import _job_list_rows
    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import read_jobs_list_resource

    store = _job_store(tmp_path)
    (store.job_dir("planned-only")).mkdir(parents=True)
    store.write_envelope(JobEnvelope(job_id="still-running", workload=Workload.RUNNING))
    store.write_envelope(_done_envelope("finished"))

    result = read_jobs_list_resource(store)

    assert len(result.contents) == 1
    content = result.contents[0]
    assert content.uri == "jobs://"
    assert content.mime_type == "application/json"
    rows = json.loads(content.text)
    assert rows == _job_list_rows(store)
    by_id = {r["job_id"]: r for r in rows}
    assert by_id["planned-only"]["workload"] is None
    assert by_id["still-running"]["workload"] == "running"
    assert by_id["finished"]["done"] is True
    # The fields the plain-text `jobs list` already showed -- and the
    # JSON row previously didn't -- must be present.
    assert "offload" in by_id["finished"]
    assert "cleanup" in by_id["finished"]



def test_read_job_resource_returns_envelope_json(tmp_path):
    import json

    from colab_cli.mcp_server import read_job_resource

    store = _job_store(tmp_path)
    store.write_envelope(_done_envelope("readable"))

    result = read_job_resource(store, "job://readable")

    assert len(result.contents) == 1
    content = result.contents[0]
    assert content.uri == "job://readable"
    assert content.mime_type == "application/json"
    payload = json.loads(content.text)
    assert payload["job_id"] == "readable"
    assert payload["workload"] == "succeeded"


def test_read_job_resource_raises_for_unknown_job(tmp_path):
    from colab_cli.mcp_server import read_job_resource

    store = _job_store(tmp_path)

    with pytest.raises(ValueError, match="no envelope"):
        read_job_resource(store, "job://does-not-exist")


def test_read_job_resource_raises_for_non_job_uri(tmp_path):
    from colab_cli.mcp_server import read_job_resource

    store = _job_store(tmp_path)

    with pytest.raises(ValueError, match="not a job:// resource"):
        read_job_resource(store, "https://example.com")


def test_subscription_fires_exactly_once_when_job_becomes_done(tmp_path):
    import asyncio

    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="will-finish", workload=Workload.RUNNING))
    session = MagicMock()
    session.send_resource_updated = MagicMock(
        side_effect=lambda uri: asyncio.sleep(0)
    )
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://will-finish")
        await asyncio.sleep(0.03)
        assert session.send_resource_updated.call_count == 0
        store.write_envelope(_done_envelope("will-finish"))
        await asyncio.sleep(0.05)
        assert session.send_resource_updated.call_count == 1
        session.send_resource_updated.assert_called_once_with("job://will-finish")
        # The watch task ends itself once it fires -- nothing left running.
        assert subs._tasks == {}

    asyncio.run(scenario())


def test_subscription_fires_on_workload_leaving_pending_then_again_on_done(tmp_path):
    """The load-bearing question while a job is still installing/staging
    isn't "is it done" (that could be hours away) -- it's "did staging
    succeed or fail", i.e. did workload leave pending. Without this, an
    agent has no way to stop polling jobs list --running just to learn
    whether run has even started."""
    import asyncio

    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="staging-then-running", workload=Workload.PENDING))
    session = MagicMock()
    session.send_resource_updated = MagicMock(side_effect=lambda uri: asyncio.sleep(0))
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://staging-then-running")
        await asyncio.sleep(0.03)
        assert session.send_resource_updated.call_count == 0
        store.write_envelope(
            JobEnvelope(job_id="staging-then-running", workload=Workload.RUNNING)
        )
        await asyncio.sleep(0.05)
        assert session.send_resource_updated.call_count == 1
        store.write_envelope(_done_envelope("staging-then-running"))
        await asyncio.sleep(0.05)
        assert session.send_resource_updated.call_count == 2
        assert subs._tasks == {}

    asyncio.run(scenario())


def test_subscription_fires_only_once_when_pending_goes_straight_to_terminal(tmp_path):
    """pending -> failed in a single observed tick (e.g. staging failed
    before the consumer ever ran) must fire exactly once, not twice --
    the workload-transition signal and the done signal are the same
    single event here, not two."""
    import asyncio

    from colab_cli.job.models import Cleanup, JobEnvelope, Offload, Supervisor, Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="fails-outright", workload=Workload.PENDING))
    session = MagicMock()
    session.send_resource_updated = MagicMock(side_effect=lambda uri: asyncio.sleep(0))
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://fails-outright")
        store.write_envelope(
            JobEnvelope(
                job_id="fails-outright",
                workload=Workload.FAILED,
                offload=Offload.SKIPPED,
                cleanup=Cleanup.RELEASED,
                supervisor=Supervisor.FINISHED,
            )
        )
        await asyncio.sleep(0.05)
        assert session.send_resource_updated.call_count == 1
        assert subs._tasks == {}

    asyncio.run(scenario())


def test_subscribing_while_already_running_does_not_fire_for_the_pre_existing_state(
    tmp_path,
):
    """Same 'only transitions, never discovery' rule as the already-done
    case: subscribing to a job that's already running (not pending, not
    done) must not fire immediately for state that predates the
    subscribe -- only a later transition to done should fire."""
    import asyncio

    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="already-running", workload=Workload.RUNNING))
    session = MagicMock()
    session.send_resource_updated = MagicMock(side_effect=lambda uri: asyncio.sleep(0))
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://already-running")
        await asyncio.sleep(0.03)
        assert session.send_resource_updated.call_count == 0
        store.write_envelope(_done_envelope("already-running"))
        await asyncio.sleep(0.05)
        assert session.send_resource_updated.call_count == 1

    asyncio.run(scenario())



def test_subscribing_to_an_already_done_job_does_not_fire(tmp_path):
    """Observed live: reconnecting re-subscribes every previously-watched
    job://<id>, including ones that finished (and were already read)
    long before the reconnect. Firing again forced the receiving agent
    to re-derive "is this actually new, or a reconnect echo?" for every
    already-known-terminal job on every reconnect -- pure noise, since
    done=True never changes again once true. Subscribing to a job that's
    already done must be a silent no-op: no watch task, no notification.
    A client that wants the current state can just read() it.
    """
    import asyncio

    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(_done_envelope("already-finished"))
    session = MagicMock()
    session.send_resource_updated = MagicMock(
        side_effect=lambda uri: asyncio.sleep(0)
    )
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://already-finished")
        await asyncio.sleep(0.03)
        assert session.send_resource_updated.call_count == 0
        assert subs._tasks == {}

    asyncio.run(scenario())



def test_unsubscribe_cancels_the_watch_task_before_it_fires(tmp_path):
    import asyncio

    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="never-finishes", workload=Workload.RUNNING))
    session = MagicMock()
    session.send_resource_updated = MagicMock(
        side_effect=lambda uri: asyncio.sleep(0)
    )
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://never-finishes")
        await subs.unsubscribe("job://never-finishes")
        store.write_envelope(_done_envelope("never-finishes"))
        await asyncio.sleep(0.05)
        assert session.send_resource_updated.call_count == 0
        assert subs._tasks == {}

    asyncio.run(scenario())


def test_resubscribing_the_same_uri_does_not_leak_a_second_task(tmp_path):
    import asyncio

    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="resubscribed", workload=Workload.RUNNING))
    session = MagicMock()
    session.send_resource_updated = MagicMock(
        side_effect=lambda uri: asyncio.sleep(0)
    )
    subs = JobResourceSubscriptions(store, poll_interval=0.01)

    async def scenario():
        await subs.subscribe(session, "job://resubscribed")
        await subs.subscribe(session, "job://resubscribed")
        assert len(subs._tasks) == 1
        await subs.unsubscribe_all()

    asyncio.run(scenario())


def test_subscribing_to_jobs_list_resource_is_a_silent_no_op(tmp_path):
    """Caught live: a client subscribed to jobs:// because it's listed
    right alongside subscribable job://<id> resources with no way to
    know in advance which support it. Raising here was a dead end in
    practice -- the observed client marks the subscription "succeeded"
    regardless of whether the server confirmed it, so an error was just
    log noise with no visible effect. Accept it silently: no watch task,
    no notification ever, but no error either."""
    import asyncio

    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    subs = JobResourceSubscriptions(store)
    session = MagicMock()

    for uri in ("jobs://", "jobs://running", "jobs://done"):
        asyncio.run(subs.subscribe(session, uri))  # must not raise
        assert subs._tasks == {}
    session.send_resource_updated.assert_not_called()




def test_list_job_resources_survives_an_unreadable_envelope(tmp_path):
    """One unreadable (truncated) envelope must not hide every other job."""
    from colab_cli.job.models import JobEnvelope, Workload
    from colab_cli.mcp_server import list_job_resources

    store = _job_store(tmp_path)
    store.write_envelope(JobEnvelope(job_id="readable", workload=Workload.RUNNING))
    bad = store.job_dir("truncated")
    bad.mkdir(parents=True)
    (bad / "envelope.json").write_text('{"job_id": "truncated", "work')

    resources = {r.name: r for r in list_job_resources(store)}

    assert "readable" in resources
    assert "unreadable" in resources["truncated"].description


# --- tool results carry the --json envelope ----------------------------------


def _write_failed_job(job_id="mcp-failed"):
    from colab_cli.commands.job import _store
    from colab_cli.job.models import (
        Cleanup, JobEnvelope, Offload, Phase, RetryClass, Supervisor, Workload,
    )

    _store().write_envelope(
        JobEnvelope(
            job_id=job_id, phase=Phase.CLEANUP, failed_phase=Phase.RUN,
            workload=Workload.FAILED, offload=Offload.NOT_REQUIRED, cleanup=Cleanup.RELEASED,
            supervisor=Supervisor.FINISHED, retry_class=RetryClass.FIX_CODE,
            reason="the workload exited 1: ValueError: bad",
        )
    )


def test_a_job_tool_returns_the_envelope_and_its_human_rendering(tools_and_commands, mock_common_state):
    from colab_cli.mcp_server import run_tool

    _, commands = tools_and_commands
    _write_failed_job()
    mock_common_state.json_output = False

    outcome = run_tool("job_status", commands["job_status"], {"job_id": "mcp-failed"})

    assert outcome.ok is True
    assert outcome.structured["command"] == "job status"
    assert outcome.structured["job"]["failed_phase"] == "run"
    assert outcome.structured["job"]["retry_class"] == "fix_code"
    assert "[job] mcp-failed" in outcome.text
    assert "failed in:  run" in outcome.text
    assert "reason:     the workload exited 1: ValueError: bad" in outcome.text
    assert mock_common_state.json_output is False, "JSON mode must not leak past the call"


def test_jobs_list_returns_its_rows_structured(tools_and_commands, mock_common_state):
    from colab_cli.mcp_server import run_tool

    _, commands = tools_and_commands
    _write_failed_job("listed")

    outcome = run_tool("jobs_list", commands["jobs_list"], {})

    assert [row["job_id"] for row in outcome.structured["jobs"]] == ["listed"]
    assert "listed  failed/not_required/released" in outcome.text


def test_a_tool_without_an_envelope_returns_text_only(tools_and_commands, mock_common_state):
    from colab_cli.mcp_server import run_tool

    _, commands = tools_and_commands
    outcome = run_tool("adopt", commands["adopt"], {})

    assert outcome.structured is None
    assert "Provide an ENDPOINT to adopt, or use --orphanage" in outcome.text


def test_a_tool_that_raises_names_the_exception_type(caplog):
    from colab_cli.mcp_server import run_tool

    @click.command()
    def boom():
        raise RuntimeError("kaput")

    with caplog.at_level("ERROR", logger="colab_cli.mcp_server"):
        outcome = run_tool("boom", boom, {})

    assert outcome.ok is False
    assert outcome.text == "RuntimeError: kaput"
    assert "MCP tool boom raised" in caplog.text
    assert "Traceback" in caplog.text


def test_render_envelope_shows_cell_outputs_and_errors():
    from colab_cli.mcp_server import render_envelope

    text = render_envelope(
        {
            "command": "exec", "status": "error",
            "blocks": [
                {"code": "print(1)", "outputs": [
                    {"output_type": "stream", "name": "stdout", "text": "1\n"},
                    {"output_type": "execute_result", "data": {"text/plain": "42"}},
                    {"output_type": "error", "ename": "ValueError", "evalue": "bad", "traceback": []},
                ]},
            ],
        }
    )

    assert text == "1\n42\nValueError: bad"


def test_render_envelope_falls_back_to_the_fields():
    from colab_cli.mcp_server import render_envelope

    text = render_envelope(
        {"schema_version": "1", "command": "stop", "status": "ok", "exit_code": 0, "session": "s1"}
    )

    assert text == "session: s1"


def test_the_cli_emits_json_for_jobs_list(tmp_path):
    import json as _json
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "colab_cli.cli", "--config", str(tmp_path / "sessions.json"),
         "--json", "jobs", "list"],
        capture_output=True, text=True, timeout=60,
    )

    assert "has no effect" not in result.stderr
    payload = _json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["command"] == "jobs list" and payload["jobs"] == []



# --- job record files, watchers, list rows ------------------------------------


def test_record_files_are_resources_but_never_the_secrets(tmp_path):
    from colab_cli.mcp_server import job_record_files, read_job_file_resource

    store = _job_store(tmp_path)
    job_dir = store.job_dir("files")
    job_dir.mkdir(parents=True)
    for name, text in {
        "plan.json": "{}", "install.log": "uv ok", "apply.lock": "",
        "plan.json.mighty-colab-secrets.json": "SECRET", "runner.log": "r",
        ".mighty-colab-secret-tmp-abc": "SECRET", "status-poll.log": "polled",
    }.items():
        (job_dir / name).write_text(text)

    assert job_record_files(store, "files") == ["install.log", "plan.json", "status-poll.log"]
    result = read_job_file_resource(store, "job://files/files/install.log")
    assert result.contents[0].text == "uv ok"
    for forbidden in ("plan.json.mighty-colab-secrets.json", "../files/plan.json", "apply.lock"):
        with pytest.raises(ValueError):
            read_job_file_resource(store, f"job://files/files/{forbidden}")


def test_subscribing_to_a_record_file_is_a_silent_no_op(tmp_path):
    import asyncio

    from colab_cli.mcp_server import JobResourceSubscriptions

    store = _job_store(tmp_path)
    subscriptions = JobResourceSubscriptions(store)
    asyncio.run(subscriptions.subscribe(MagicMock(), "job://x/files/install.log"))
    assert subscriptions._tasks == {}


def test_a_job_watch_survives_an_unreadable_envelope(tmp_path):
    import asyncio

    from colab_cli.job.models import Workload
    from colab_cli.mcp_server import JobResourceSubscriptions

    store = MagicMock()
    reads = iter([ValueError("truncated"), _done_envelope("j")])

    def read(_job_id):
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    store.read_envelope.side_effect = read
    session = MagicMock()

    async def sent(uri):
        sent.uris.append(uri)

    sent.uris = []
    session.send_resource_updated = sent
    subscriptions = JobResourceSubscriptions(store, poll_interval=0)

    asyncio.run(subscriptions._watch(session, "job://j", "j", Workload.RUNNING))

    assert sent.uris == ["job://j"]


def test_the_job_list_watch_stops_cleanly_when_the_client_is_gone(tmp_path):
    import asyncio

    from colab_cli.mcp_server import JobListWatcher

    store = MagicMock()
    store.list_jobs.side_effect = [[], ["new-job"]]
    session = MagicMock()

    async def gone():
        raise ConnectionError("closed")

    session.send_resource_list_changed = gone
    watcher = JobListWatcher(store, poll_interval=0)

    async def run():
        watcher.start(session)
        await asyncio.sleep(0.05)

    asyncio.run(run())

    assert watcher._task is None, "a stopped watch must be restartable"


def test_job_list_rows_carry_failed_phase_retry_class_and_supervisor(tmp_path):
    from colab_cli.commands.job import _job_list_rows
    from colab_cli.job.models import Phase, RetryClass

    store = _job_store(tmp_path)
    env = _done_envelope("row")
    env.failed_phase = Phase.RUN
    env.retry_class = RetryClass.FIX_CODE
    store.write_envelope(env)

    [row] = _job_list_rows(store)

    assert row["failed_phase"] == "run"
    assert row["retry_class"] == "fix_code"
    assert row["supervisor"] == env.supervisor.value


def test_a_json_line_a_command_printed_is_not_the_envelope():
    from colab_cli.mcp_server import _parse_envelope

    envelope, stray = _parse_envelope('{"loss": 0.3}\nplain text', "exec")
    assert envelope is None
    assert stray == ['{"loss": 0.3}', "plain text"]

    other = '{"schema_version": "1", "command": "run", "status": "ok", "exit_code": 0}'
    assert _parse_envelope(other, "exec")[0] is None


def test_stray_stdout_is_kept_and_a_raised_cell_is_an_error(caplog):
    from colab_cli.mcp_server import run_tool

    @click.command()
    def exec_like():
        import json as _json
        import sys as _sys

        print("bare print")
        _sys.stdout.write(_json.dumps({
            "schema_version": "1", "cli_version": "x", "command": "exec",
            "status": "job_raised", "exit_code": 1, "reason": "job_raised",
            "blocks": [{"code": "1/0", "outputs": [
                {"output_type": "error", "ename": "ZeroDivisionError",
                 "evalue": "division by zero", "traceback": []}
            ]}],
        }) + "\n")

    with caplog.at_level("WARNING", logger="colab_cli.mcp_server"):
        outcome = run_tool("exec", exec_like, {})

    assert outcome.ok is False, "a cell that raised is a tool error, as before JSON mode"
    assert outcome.structured["status"] == "job_raised"
    assert "bare print" in outcome.text
    assert "ZeroDivisionError: division by zero" in outcome.text
    assert "printed 1 stdout line(s) besides its envelope" in caplog.text


def test_render_envelope_does_not_repeat_the_message():
    from colab_cli.mcp_server import render_envelope

    text = render_envelope({"schema_version": "1", "command": "stop", "status": "error",
                            "exit_code": 1, "reason": "session_not_found",
                            "message": "no such session"})

    assert text == "reason: session_not_found\nno such session"


def test_every_json_capable_group_subcommand_has_an_envelope():
    """Adding a group to JSON_CAPABLE_COMMANDS removes the root callback's
    guard for every subcommand in it; a new subcommand must be added here
    once it emits an envelope."""
    import typer.main as _typer_main

    from colab_cli.cli import JSON_CAPABLE_COMMANDS, app

    group = _typer_main.get_command(app)
    with_envelopes = {
        "job": {"apply", "destroy", "plan", "status"},
        "jobs": {"list", "prune"},
    }
    for name in JSON_CAPABLE_COMMANDS:
        subcommands = getattr(group.commands[name], "commands", None)
        if subcommands:
            assert set(subcommands) == with_envelopes[name], name
