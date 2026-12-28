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

"""`new` and `run` with `--allocator api`, the pending API runtime record in
sessions.json, and how `stop` and `sessions` treat that record."""

import contextlib
import json
import os
import threading
import time
from typing import Optional, Tuple
from unittest.mock import MagicMock

import filelock
import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import ListedAssignment, PostAssignmentResponse
from colab_cli.colab_api import ColabApiError
from colab_cli.state import PENDING_API_RUNTIME_PREFIX, RecordRemoval, SessionState, StateStore

runner = CliRunner()

PROXY_URL = "https://8080-m-s-api-c.example"
CPU_SPECS = [
    {"key": {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": "SHAPE_STANDARD"}, "eligible": True},
    {"key": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"}, "eligible": True},
]


def _listed(endpoint="m-s-api", url=PROXY_URL) -> ListedAssignment:
    return ListedAssignment.model_validate(
        {
            "accelerator": "NONE",
            "endpoint": endpoint,
            "variant": 0,
            "machineShape": 0,
            "runtimeProxyInfo": {"token": "FAKE-LISTED-TOKEN", "tokenExpiresInSeconds": 3600, "url": url},
        }
    )


class FakeApi:
    """The ColabApiClient surface ApiAllocator and `stop` use.

    With `unfinished_listings`, the runtime's create operation is reported
    unfinished by that many `operations.list` reads. While it is unfinished,
    a delete does nothing (it is recorded in `deletes_while_creating`, not
    `deleted`) and `runtimes.get` returns 404, as the Colab API does.
    """

    quota_project = "test-quota-project"
    poll_interval = 0.0

    def __init__(
        self, store, *, create_error=None, delete_error=None, exists_after_delete=False,
        unfinished_listings=0, interrupt_on_listing=None,
    ):
        self.store = store
        self.create_error = create_error
        self.delete_error = delete_error
        self.exists_after_delete = exists_after_delete
        self.unfinished_listings = unfinished_listings
        self.interrupt_on_listing = interrupt_on_listing
        self.listings = 0
        self.created = []
        self.deleted = []
        self.deletes_while_creating = []
        self.pending_at_create = None

    def unfinished_create_operation(self, name):
        self.listings += 1
        if self.listings == self.interrupt_on_listing:
            raise KeyboardInterrupt()
        if self.unfinished_listings > 0:
            self.unfinished_listings -= 1
            return "operations/op-running"
        return None

    def list_runtime_specs(self, read_timeout=30.0):
        return CPU_SPECS

    def create_runtime(self, key, *, runtime_id, request_id, read_timeout):
        self.created.append(runtime_id)
        self.pending_at_create = dict(self.store.list_pending_api_runtimes())
        if self.create_error is not None:
            raise self.create_error
        return {"name": f"runtimes/{runtime_id}", "connectionInfo": {"url": PROXY_URL, "token": "FAKE-API-TOKEN"}}

    def delete_runtime(self, name):
        if self.unfinished_listings > 0:
            self.deletes_while_creating.append(name)
            return
        self.deleted.append(name)
        if self.delete_error is not None:
            raise self.delete_error

    def runtime_exists(self, name):
        if self.unfinished_listings > 0:
            return False
        return self.exists_after_delete


@pytest.fixture
def store(mock_common_state, tmp_path):
    real = StateStore(str(tmp_path / "sessions.json"))
    mock_common_state.store = real
    mock_common_state.resolve_session.side_effect = lambda name, command="cli": name
    mock_common_state.client.list_assignments.return_value = [_listed()]
    return real


def _use_api(monkeypatch, api):
    monkeypatch.setattr("colab_cli.commands.allocation.api_client_for", lambda _state: api)
    monkeypatch.setattr("colab_cli.colab_api.api_client_for", lambda _state: api)


def _envelope(result) -> dict:
    lines = [line for line in result.output.splitlines() if line.startswith("{")]
    assert lines, result.output
    return json.loads(lines[-1])


def _pending(name="s", runtime="runtimes/mc-old") -> SessionState:
    return SessionState(name=name, token="", url="", endpoint="", accelerator="L4", variant="GPU", api_runtime=runtime)


# -- the store -------------------------------------------------------------


class _SessionStateV084(BaseModel):
    """SessionState as v0.8.4 defines it: a pending record must load under it,
    because v0.8.4's StateStore discards the whole file on one invalid record."""

    name: str
    token: str
    url: str
    endpoint: str
    variant: str = "DEFAULT"
    accelerator: str = "NONE"
    machine_shape: str = "STANDARD"
    kernel_id: Optional[str] = None
    session_id: Optional[str] = None
    last_execution: Optional[Tuple[str, Optional[str], str]] = None
    running: Optional[str] = None
    keep_alive_pid: Optional[int] = None
    last_keep_alive_ping: Optional[str] = None
    keep_alive_consecutive_failures: int = 0
    keep_alive_disabled: bool = False
    exec_pid: Optional[int] = None
    exec_log_path: Optional[str] = None


def test_a_pending_record_in_sessions_json_loads_under_the_v0_8_4_session_state(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add_pending_api_runtime("s", _pending())

    raw = json.loads((tmp_path / "sessions.json").read_text())

    assert list(raw) == [PENDING_API_RUNTIME_PREFIX + "s"]
    for record in raw.values():
        _SessionStateV084(**record)


def test_session_reads_skip_pending_records_and_a_same_name_session_keeps_both(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add_pending_api_runtime("s", _pending())
    store.add(SessionState(name="s", token="t", url="u", endpoint="m-s-live"))

    assert store.get("s").endpoint == "m-s-live"
    assert list(store.list()) == ["s"]
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-old"
    assert list(store.list_pending_api_runtimes()) == ["s"]


def test_a_pending_record_needs_an_api_runtime_and_no_endpoint(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))

    with pytest.raises(ValueError):
        store.add_pending_api_runtime("s", SessionState(name="s", token="", url="", endpoint="m-s-x", api_runtime="runtimes/x"))


def test_sync_sessions_does_not_prune_a_pending_record(tmp_path):
    from colab_cli.common import State

    st = State()
    st._store = StateStore(str(tmp_path / "sessions.json"))
    st._client = MagicMock()
    st._client.list_assignments.return_value = []
    st._history = MagicMock()
    st._store.add_pending_api_runtime("s", _pending())
    st._store.add(SessionState(name="gone", token="t", url="u", endpoint="m-s-gone"))

    sessions, _ = st.sync_sessions()

    assert sessions == {}
    assert st._store.get("gone") is None
    assert st._store.get_pending_api_runtime("s") is not None


# -- new --allocator api ---------------------------------------------------


def test_new_with_the_api_allocator_records_the_runtime_before_the_create_and_replaces_it_with_the_session(
    store, monkeypatch
):
    api = FakeApi(store)
    _use_api(monkeypatch, api)

    result = runner.invoke(app, ["new", "-s", "s", "--no-keepalive", "--allocator", "api"])

    assert result.exit_code == 0, result.output
    [runtime_id] = api.created
    assert api.pending_at_create["s"].api_runtime == f"runtimes/{runtime_id}"
    assert store.list_pending_api_runtimes() == {}
    session = store.get("s")
    assert (session.endpoint, session.url, session.api_runtime) == ("m-s-api", PROXY_URL, f"runtimes/{runtime_id}")
    assert session.token == "FAKE-LISTED-TOKEN"
    assert session.machine_shape == "STANDARD"


def test_new_with_the_api_allocator_and_no_quota_project_fails_before_allocating(store, mock_common_state, monkeypatch):
    from colab_cli.colab_api import QuotaProjectMissing

    def missing(_state):
        raise QuotaProjectMissing("no quota project: set GOOGLE_CLOUD_QUOTA_PROJECT")

    monkeypatch.setattr("colab_cli.commands.allocation.api_client_for", missing)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 1
    assert _envelope(result)["reason"] == "quota_project_missing"
    mock_common_state.client.list_assignments.assert_not_called()
    assert store.list_pending_api_runtimes() == {}


def test_a_failed_api_create_whose_runtime_was_deleted_removes_the_pending_record(store, mock_common_state, monkeypatch):
    error = ColabApiError("create runtimes/x failed (HTTP 400, FAILED_PRECONDITION, reason NO_RUNTIMES)",
                          status="FAILED_PRECONDITION", reason="NO_RUNTIMES", http_status=400)
    api = FakeApi(store, create_error=error)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["reason"] == "new_failed"
    assert "NO_RUNTIMES" in envelope["message"]
    assert api.deleted == [f"runtimes/{api.created[0]}"]
    assert store.list_pending_api_runtimes() == {}
    assert store.get("s") is None


def test_a_failed_api_create_whose_runtime_may_remain_keeps_the_pending_record(store, mock_common_state, monkeypatch):
    api = FakeApi(store, create_error=ColabApiError("create failed", status="INTERNAL"),
                  delete_error=ConnectionError("delete failed"))
    _use_api(monkeypatch, api)

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 1
    assert store.get_pending_api_runtime("s").api_runtime == f"runtimes/{api.created[0]}"
    assert "stop -s s" in result.output


def test_a_failed_api_new_leaves_an_existing_session_of_the_same_name_unchanged(store, monkeypatch):
    live = SessionState(name="s", token="t", url="u", endpoint="m-s-live")
    store.add(live)
    _use_api(monkeypatch, FakeApi(store, create_error=ColabApiError("create failed", status="INTERNAL")))

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 1
    assert store.get("s") == live


def test_an_ineligible_accelerator_is_rejected_before_any_runtime_is_created(store, mock_common_state, monkeypatch):
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["new", "-s", "s", "--gpu", "H100", "--allocator", "api"])

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["reason"] == "accelerator_rejected"
    assert "eligible specs" in envelope["message"]
    assert api.created == []
    assert store.list_pending_api_runtimes() == {}


def _allocate_with(api):
    from colab_cli.client import Accelerator, Variant
    from colab_cli.colab_api import ApiAllocator
    from colab_cli.commands.allocation import allocate_vm

    return allocate_vm(
        command="new", name="s", variant=Variant.DEFAULT, accelerator=Accelerator.NONE, shape=None,
        assign_timeout=30.0, api_allocator=ApiAllocator(api), failure_reason="new_failed",
    )


def test_an_interrupted_api_allocation_whose_create_finished_deletes_the_runtime_and_removes_the_pending_record(
    store, mock_common_state
):
    api = FakeApi(store, create_error=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        _allocate_with(api)

    assert api.deleted == [f"runtimes/{api.created[0]}"]
    assert store.list_pending_api_runtimes() == {}


def test_an_interrupted_api_allocation_waits_for_an_unfinished_create_before_it_deletes_the_runtime(
    store, mock_common_state, capsys
):
    api = FakeApi(store, create_error=KeyboardInterrupt(), unfinished_listings=3)

    with pytest.raises(KeyboardInterrupt):
        _allocate_with(api)

    runtime = f"runtimes/{api.created[0]}"
    assert api.deletes_while_creating == []
    assert api.deleted == [runtime]
    assert store.list_pending_api_runtimes() == {}
    err = capsys.readouterr().err
    assert "operations/op-running" in err and "stop -s s" in err


def test_an_interrupted_api_allocation_whose_create_does_not_finish_in_time_keeps_the_pending_record(
    store, mock_common_state, monkeypatch, capsys
):
    monkeypatch.setattr("colab_cli.colab_api.CLEANUP_CREATE_WAIT_SECONDS", 0.05)
    api = FakeApi(store, create_error=KeyboardInterrupt(), unfinished_listings=10**9)

    with pytest.raises(KeyboardInterrupt):
        _allocate_with(api)

    runtime = f"runtimes/{api.created[0]}"
    assert api.deleted == [] and api.deletes_while_creating == []
    assert store.get_pending_api_runtime("s").api_runtime == runtime
    assert f"{runtime} may still exist" in capsys.readouterr().err


def test_a_second_interrupt_during_the_cleanup_wait_keeps_the_pending_record(store, mock_common_state):
    api = FakeApi(store, create_error=KeyboardInterrupt(), unfinished_listings=10**9, interrupt_on_listing=2)

    with pytest.raises(KeyboardInterrupt):
        _allocate_with(api)

    assert api.deleted == [] and api.deletes_while_creating == []
    assert store.get_pending_api_runtime("s").api_runtime == f"runtimes/{api.created[0]}"


def test_stop_deletes_nothing_while_the_create_of_a_pending_runtime_is_unfinished(
    store, mock_common_state, monkeypatch
):
    store.add_pending_api_runtime("s", _pending())
    api = FakeApi(store, unfinished_listings=10**9)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["reason"] == "api_runtime_create_in_progress"
    assert "operations/op-running" in envelope["message"] and "stop -s s" in envelope["message"]
    assert api.deleted == [] and api.deletes_while_creating == []
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-old"


# -- stop and sessions -----------------------------------------------------


def test_stop_deletes_a_pending_api_runtime_and_removes_its_record(store, mock_common_state, monkeypatch):
    store.add_pending_api_runtime("s", _pending())
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 0, result.output
    assert _envelope(result)["reason"] == "api_runtime_deleted"
    assert api.deleted == ["runtimes/mc-old"]
    assert store.list_pending_api_runtimes() == {}
    mock_common_state.client.unassign.assert_not_called()


def test_stop_keeps_a_pending_record_whose_runtime_still_exists(store, mock_common_state, monkeypatch):
    store.add_pending_api_runtime("s", _pending())
    _use_api(monkeypatch, FakeApi(store, exists_after_delete=True))
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 1
    assert _envelope(result)["reason"] == "api_runtime_delete_failed"
    assert store.get_pending_api_runtime("s") is not None


def test_stop_without_a_quota_project_keeps_a_pending_record(store, mock_common_state, monkeypatch):
    from colab_cli.colab_api import QuotaProjectMissing

    store.add_pending_api_runtime("s", _pending())

    def missing(_state):
        raise QuotaProjectMissing("no quota project")

    monkeypatch.setattr("colab_cli.colab_api.api_client_for", missing)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 1
    assert _envelope(result)["reason"] == "quota_project_missing"
    assert store.get_pending_api_runtime("s") is not None


def test_sessions_json_lists_pending_api_runtimes_when_the_server_lists_no_assignment(store, mock_common_state):
    store.add_pending_api_runtime("s", _pending())
    mock_common_state.json_output = True
    mock_common_state.sync_sessions.return_value = ({}, [])

    result = runner.invoke(app, ["sessions"])

    assert result.exit_code == 0, result.output
    envelope = _envelope(result)
    assert envelope["sessions"] == []
    assert envelope["pending_api_runtimes"] == [
        {"name": "s", "api_runtime": "runtimes/mc-old", "accelerator": "L4", "variant": "GPU",
         "machine_shape": "STANDARD"}
    ]


def test_sessions_json_omits_pending_api_runtimes_when_there_are_none(store, mock_common_state):
    mock_common_state.json_output = True
    mock_common_state.sync_sessions.return_value = ({}, [])

    result = runner.invoke(app, ["sessions"])

    assert "pending_api_runtimes" not in _envelope(result)


# -- run --allocator api, MCP ----------------------------------------------


@pytest.mark.parametrize("allocator, expected", [("api", "job"), ("tunnel", None)])
def test_run_gives_the_job_kernel_connect_timeout_only_to_api_created_runtimes(
    allocator, expected, store, mock_common_state, monkeypatch, mocker, tmp_path
):
    from colab_cli.runtime import KERNEL_CONNECT_TIMEOUT

    runtime_class = mocker.patch("colab_cli.commands.run.ColabRuntime")
    runtime_class.return_value.execute_code.return_value = []
    _use_api(monkeypatch, FakeApi(store))
    tunnel_assignment = MagicMock()
    tunnel_assignment.__class__ = PostAssignmentResponse
    tunnel_assignment.runtime_proxy_info.token = "FAKE-TUNNEL-TOKEN"
    tunnel_assignment.runtime_proxy_info.url = PROXY_URL
    tunnel_assignment.endpoint = "m-s-api"
    mock_common_state.client.assign.return_value = tunnel_assignment
    script = tmp_path / "x.py"
    script.write_text("print(1)")

    result = runner.invoke(app, ["run", "--no-keepalive", "--allocator", allocator, str(script)])

    assert result.exit_code == 0, result.output
    execution_runtime = runtime_class.call_args_list[0]
    assert execution_runtime.kwargs["connect_timeout"] == (KERNEL_CONNECT_TIMEOUT if expected == "job" else None)
    mock_common_state.client.unassign.assert_called_once_with("m-s-api")


@pytest.mark.parametrize("tool", ["new", "run"])
def test_the_mcp_new_and_run_tools_offer_both_allocators(tool):
    import typer.main

    from colab_cli.mcp_server import build_tools

    tools, _ = build_tools(typer.main.get_command(app))
    schema = next(t for t in tools if t.name == tool).input_schema

    assert schema["properties"]["allocator"]["enum"] == ["tunnel", "api"]


# -- the same session name twice --------------------------------------------


def test_a_second_pending_record_for_the_same_name_is_refused_and_the_first_is_kept(tmp_path):
    from colab_cli.state import PendingApiRuntimeExists

    store = StateStore(str(tmp_path / "sessions.json"))
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-first"))

    with pytest.raises(PendingApiRuntimeExists):
        store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-second"))

    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-first"


def test_new_with_the_api_allocator_creates_nothing_while_the_name_has_a_pending_record(
    store, mock_common_state, monkeypatch
):
    store.add_pending_api_runtime("s", _pending())
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["reason"] == "pending_api_runtime_exists"
    assert "runtimes/mc-old" in envelope["message"]
    assert "stop -s s" in envelope["message"]
    assert api.created == []
    assert api.deleted == []
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-old"


def test_stop_releases_a_live_session_before_a_failed_delete_of_its_pending_runtime(
    store, mock_common_state, monkeypatch
):
    from colab_cli.colab_api import QuotaProjectMissing

    store.add(SessionState(name="s", token="t", url="u", endpoint="m-s-live"))
    store.add_pending_api_runtime("s", _pending())

    def missing(_state):
        raise QuotaProjectMissing("no quota project")

    monkeypatch.setattr("colab_cli.colab_api.api_client_for", missing)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 1
    assert _envelope(result)["reason"] == "quota_project_missing"
    mock_common_state.client.unassign.assert_called_once_with("m-s-live")
    assert store.get("s") is None
    assert store.get_pending_api_runtime("s") is not None


def test_stop_releases_a_live_session_and_deletes_its_pending_runtime(store, mock_common_state, monkeypatch):
    store.add(SessionState(name="s", token="t", url="u", endpoint="m-s-live"))
    store.add_pending_api_runtime("s", _pending())
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 0, result.output
    envelope = _envelope(result)
    assert (envelope["status"], envelope["session"]) == ("ok", "s")
    assert "reason" not in envelope
    mock_common_state.client.unassign.assert_called_once_with("m-s-live")
    assert api.deleted == ["runtimes/mc-old"]
    assert store.get("s") is None
    assert store.list_pending_api_runtimes() == {}


# -- the kernel websocket wait of an API-allocated session ------------------


def test_kernel_connect_timeout_is_the_job_wait_only_for_a_session_with_an_api_runtime():
    from colab_cli.runtime import KERNEL_CONNECT_TIMEOUT, kernel_connect_timeout

    api = SessionState(name="s", token="t", url="u", endpoint="m-s-api", api_runtime="runtimes/mc-x")
    tunnel = SessionState(name="s", token="t", url="u", endpoint="m-s-tun")

    assert kernel_connect_timeout(api) == KERNEL_CONNECT_TIMEOUT == 60.0
    assert kernel_connect_timeout(tunnel) is None


@pytest.mark.parametrize("api_runtime, expected", [("runtimes/mc-x", 60.0), (None, None)])
def test_exec_gives_the_runtime_of_an_api_allocated_session_the_job_kernel_connect_timeout(
    api_runtime, expected, store, mocker
):
    store.add(SessionState(name="s", token="t", url=PROXY_URL, endpoint="m-s-api", api_runtime=api_runtime))
    runtime_class = mocker.patch("colab_cli.commands.execution.ColabRuntime")
    runtime_class.return_value.execute_code.return_value = []

    result = runner.invoke(app, ["exec", "-s", "s"], input="print(1)")

    assert result.exit_code == 0, result.output
    assert runtime_class.call_args.kwargs["connect_timeout"] == expected


def test_every_colab_runtime_construction_passes_a_connect_timeout():
    """A ColabRuntime built without `connect_timeout` gets the client's 10 s
    wait even on an API-allocated session's VM."""
    import ast
    import pathlib

    import colab_cli.runtime

    # The directory of the imported colab_cli modules. colab_cli is a
    # namespace package, so it has no __file__ of its own.
    root = pathlib.Path(colab_cli.runtime.__file__).parent
    missing, seen = [], 0
    for path in sorted(root.rglob("*.py")):
        if "_vendor" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "ColabRuntime"
            ):
                seen += 1
                if not any(k.arg == "connect_timeout" for k in node.keywords):
                    missing.append(f"{path.relative_to(root)}:{node.lineno}")

    assert seen >= 10
    assert missing == []


# -- promotion, compare-and-remove, reserved names --------------------------


def _api_session(name="s", runtime="runtimes/mc-old", endpoint="m-s-api") -> SessionState:
    return SessionState(name=name, token="t", url=PROXY_URL, endpoint=endpoint, api_runtime=runtime)


def test_adding_the_session_of_a_pending_runtime_removes_the_pending_record_in_the_same_write(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-a"))

    store.add(_api_session(runtime="runtimes/mc-a"))

    raw = json.loads((tmp_path / "sessions.json").read_text())
    assert list(raw) == ["s"]
    assert store.get("s").api_runtime == "runtimes/mc-a"


def test_adding_a_session_keeps_a_pending_record_for_another_runtime(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-b"))

    store.add(_api_session(runtime="runtimes/mc-a"))
    store.add(SessionState(name="s", token="t", url="u", endpoint="m-s-tunnel"))

    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-b"


def test_removing_a_pending_record_that_now_names_another_runtime_keeps_it_with_a_warning(tmp_path, caplog):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-b"))

    with caplog.at_level("WARNING", logger="colab_cli.state"):
        removed = store.remove_pending_api_runtime("s", "runtimes/mc-a")

    assert removed is RecordRemoval.REPLACED
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-b"
    assert "runtimes/mc-b" in caplog.text and "runtimes/mc-a" in caplog.text


def test_a_session_whose_name_has_the_pending_prefix_is_a_session_not_a_pending_record(tmp_path):
    from colab_cli.state import PendingApiRuntimeExists

    store = StateStore(str(tmp_path / "sessions.json"))
    legacy = SessionState(name=PENDING_API_RUNTIME_PREFIX + "s", token="t", url="u", endpoint="m-s-live")
    store.add(legacy)

    assert store.list() == {legacy.name: legacy}
    assert store.get(legacy.name) == legacy
    assert store.get_pending_api_runtime("s") is None
    assert store.list_pending_api_runtimes() == {}
    with pytest.raises(PendingApiRuntimeExists) as raised:
        store.add_pending_api_runtime("s", _pending())
    assert raised.value.api_runtime is None
    assert store.get(legacy.name) == legacy


@pytest.mark.parametrize(
    "argv",
    [
        ["new", "-s", PENDING_API_RUNTIME_PREFIX + "x"],
        ["new", "-s", PENDING_API_RUNTIME_PREFIX + "x", "--allocator", "api"],
        ["run", "-s", PENDING_API_RUNTIME_PREFIX + "x", "--allocator", "api", "SCRIPT"],
        ["adopt", "m-s-orphan", "--name", PENDING_API_RUNTIME_PREFIX + "x"],
    ],
)
def test_a_session_name_with_the_pending_prefix_is_refused_before_anything_is_allocated(
    argv, store, mock_common_state, monkeypatch, tmp_path
):
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    script = tmp_path / "x.py"
    script.write_text("print(1)")
    argv = [str(script) if a == "SCRIPT" else a for a in argv]
    mock_common_state.json_output = True

    result = runner.invoke(app, argv)

    assert result.exit_code == 1
    assert _envelope(result)["reason"] == "invalid_session_name"
    mock_common_state.client.assign.assert_not_called()
    mock_common_state.client.list_assignments.assert_not_called()
    assert api.created == []
    assert (store.list(), store.list_pending_api_runtimes()) == ({}, {})


def _scope_error():
    from colab_cli.client import ColabRequestError

    response = MagicMock()
    response.status_code = 403
    response.reason = "Forbidden"
    return ColabRequestError("forbidden", request=MagicMock(), response=response, response_body="...SCOPE_NOT_PERMITTED...")


def _invoke_api_allocation(command, tmp_path):
    if command == "new":
        return runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])
    script = tmp_path / "x.py"
    script.write_text("print(1)")
    return runner.invoke(app, ["run", "-s", "s", "--allocator", "api", str(script)])


@pytest.fixture
def no_daemon(mocker):
    mocker.patch("colab_cli.commands.session.spawn_keep_alive", return_value=4242)
    mocker.patch("colab_cli.commands.run.spawn_keep_alive", return_value=4242)
    runtime_class = mocker.patch("colab_cli.commands.run.ColabRuntime")
    runtime_class.return_value.execute_code.return_value = []


@pytest.mark.parametrize("command", ["new", "run"])
def test_an_interrupt_during_the_keep_alive_preflight_keeps_the_pending_record(
    command, store, mock_common_state, monkeypatch, no_daemon, tmp_path
):
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    seen = {}

    def ping(endpoint):
        seen["pending"] = store.get_pending_api_runtime("s")
        raise KeyboardInterrupt()

    mock_common_state.client.keep_alive_assignment.side_effect = ping

    _invoke_api_allocation(command, tmp_path)

    runtime = f"runtimes/{api.created[0]}"
    assert seen["pending"].api_runtime == runtime
    assert store.get_pending_api_runtime("s").api_runtime == runtime
    assert store.get("s") is None


@pytest.mark.parametrize("command", ["new", "run"])
def test_a_scope_error_whose_unassign_fails_keeps_the_pending_record(
    command, store, mock_common_state, monkeypatch, no_daemon, tmp_path
):
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.client.keep_alive_assignment.side_effect = _scope_error()
    mock_common_state.client.unassign.side_effect = ConnectionError("unassign failed")

    result = _invoke_api_allocation(command, tmp_path)

    assert result.exit_code == 1
    assert store.get_pending_api_runtime("s").api_runtime == f"runtimes/{api.created[0]}"
    assert "stop -s s" in result.output and "ConnectionError" in result.output


@pytest.mark.parametrize("command", ["new", "run"])
def test_a_scope_error_whose_unassign_succeeds_removes_the_pending_record(
    command, store, mock_common_state, monkeypatch, no_daemon, tmp_path
):
    _use_api(monkeypatch, FakeApi(store))
    mock_common_state.client.keep_alive_assignment.side_effect = _scope_error()

    result = _invoke_api_allocation(command, tmp_path)

    assert result.exit_code == 1
    mock_common_state.client.unassign.assert_called_once_with("m-s-api")
    assert store.list_pending_api_runtimes() == {}
    assert store.get("s") is None


def test_new_with_keep_alive_keeps_the_pending_record_until_it_writes_the_session(
    store, mock_common_state, monkeypatch, no_daemon
):
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    seen = {}
    mock_common_state.client.keep_alive_assignment.side_effect = lambda endpoint: seen.setdefault(
        "pending", store.get_pending_api_runtime("s")
    )

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 0, result.output
    runtime = f"runtimes/{api.created[0]}"
    assert seen["pending"].api_runtime == runtime
    assert store.list_pending_api_runtimes() == {}
    assert (store.get("s").api_runtime, store.get("s").keep_alive_pid) == (runtime, 4242)


def test_stop_keeps_a_pending_record_that_a_new_allocation_wrote_during_the_delete(
    store, mock_common_state, monkeypatch
):
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-a"))
    api = FakeApi(store)

    def delete_and_replace(name):
        # Another `stop` removes runtime A's record, and a new allocation
        # records runtime B, while this `stop` is deleting A.
        api.deleted.append(name)
        store.remove_pending_api_runtime("s", "runtimes/mc-a")
        store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-b"))

    api.delete_runtime = delete_and_replace
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 0, result.output
    assert _envelope(result)["reason"] == "api_runtime_deleted"
    assert api.deleted == ["runtimes/mc-a"]
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-b"
    assert "now names another runtime" in result.output


def test_a_failed_allocation_keeps_a_pending_record_that_another_runtime_replaced(store, mock_common_state, monkeypatch):
    api = FakeApi(store, create_error=ColabApiError("create failed", status="INTERNAL"))

    def delete_and_replace(name):
        # While this allocation holds the session's API allocation lock,
        # `stop` and other allocations for "s" cannot change the records.
        # The test writes them directly, to check that the cleanup removes
        # only the record of its own runtime.
        api.deleted.append(name)
        store.remove_pending_api_runtime("s", name)
        store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-b"))

    api.delete_runtime = delete_and_replace
    _use_api(monkeypatch, api)

    result = runner.invoke(app, ["new", "-s", "s", "--allocator", "api"])

    assert result.exit_code == 1
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-b"


@pytest.mark.parametrize("command", ["new", "run"])
def test_a_scope_error_whose_tunnel_unassign_fails_names_the_endpoint_and_adopt(
    command, store, mock_common_state, no_daemon, tmp_path
):
    tunnel_assignment = MagicMock()
    tunnel_assignment.__class__ = PostAssignmentResponse
    tunnel_assignment.runtime_proxy_info.token = "FAKE-TUNNEL-TOKEN"
    tunnel_assignment.runtime_proxy_info.url = PROXY_URL
    tunnel_assignment.endpoint = "m-s-tunnel"
    mock_common_state.client.assign.return_value = tunnel_assignment
    mock_common_state.client.keep_alive_assignment.side_effect = _scope_error()
    mock_common_state.client.unassign.side_effect = ConnectionError("unassign failed")
    argv = ["new", "-s", "s"]
    if command == "run":
        script = tmp_path / "x.py"
        script.write_text("print(1)")
        argv = ["run", "-s", "s", str(script)]

    result = runner.invoke(app, argv)

    assert result.exit_code == 1
    assert "Unassigning m-s-tunnel failed (ConnectionError: unassign failed)" in result.output
    assert "adopt m-s-tunnel" in result.output
    assert (store.list(), store.list_pending_api_runtimes()) == ({}, {})


# -- the API allocation lock ------------------------------------------------


@pytest.fixture
def short_lock_wait(monkeypatch):
    """Shorten the wait for a held API allocation lock from 2 s to 50 ms."""
    monkeypatch.setattr("colab_cli.commands.allocation.API_ALLOCATION_LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr("colab_cli.commands.session.API_ALLOCATION_LOCK_WAIT_SECONDS", 0.05)


@contextlib.contextmanager
def _another_process_allocating(store, name="s"):
    """Hold session `name`'s API allocation lock through a second lock
    instance, as a `new --allocator api` in another process does."""
    lock = store.api_allocation_lock(name)
    lock.acquire(timeout=0)
    try:
        yield lock
    finally:
        lock.release()


def _lock_is_held(store, name="s") -> bool:
    probe = store.api_allocation_lock(name)
    try:
        probe.acquire(timeout=0)
    except filelock.Timeout:
        return True
    probe.release()
    return False


def test_stop_deletes_nothing_while_an_api_allocation_holds_the_session_lock(
    store, mock_common_state, monkeypatch, short_lock_wait
):
    store.add_pending_api_runtime("s", _pending())
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    with _another_process_allocating(store) as lock:
        result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert (envelope["status"], envelope["reason"], envelope["session"]) == (
        "error", "allocation_in_progress", "s"
    )
    assert lock.lock_file in envelope["message"] and "stop -s s" in envelope["message"]
    assert api.deleted == []
    mock_common_state.client.unassign.assert_not_called()
    assert store.get_pending_api_runtime("s").api_runtime == "runtimes/mc-old"


def test_stop_releases_nothing_while_an_api_allocation_that_wrote_its_session_record_holds_the_lock(
    store, mock_common_state, monkeypatch, short_lock_wait
):
    # The allocation has written its session record and still holds the lock
    # while it starts the keep-alive daemon. `stop` cannot tell that record
    # from an older session of the same name, so it releases neither.
    store.add(
        SessionState(name="s", token="t", url="u", endpoint="m-s-new", api_runtime="runtimes/mc-new")
    )
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    with _another_process_allocating(store):
        result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert (envelope["reason"], envelope["session"]) == ("allocation_in_progress", "s")
    mock_common_state.client.unassign.assert_not_called()
    kept = store.get("s")
    assert kept is not None and (kept.endpoint, kept.api_runtime) == ("m-s-new", "runtimes/mc-new")
    assert api.deleted == []
    assert "no VM was released and no runtime was deleted" in envelope["message"]


@pytest.mark.parametrize("command", ["new", "run"])
def test_an_api_allocation_creates_nothing_while_another_allocation_holds_the_session_lock(
    command, store, mock_common_state, monkeypatch, no_daemon, short_lock_wait, tmp_path
):
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    mock_common_state.json_output = True

    with _another_process_allocating(store):
        result = _invoke_api_allocation(command, tmp_path)

    assert result.exit_code == 1
    assert _envelope(result)["reason"] == "allocation_in_progress"
    assert api.created == []
    assert (store.list(), store.list_pending_api_runtimes()) == ({}, {})


@pytest.mark.parametrize("command", ["new", "run"])
def test_an_api_allocation_holds_the_session_lock_until_the_session_record_has_the_keep_alive_pid(
    command, store, mock_common_state, monkeypatch, no_daemon, tmp_path, mocker
):
    api = FakeApi(store)
    real_create = api.create_runtime
    held = {}

    def create_runtime(key, **kwargs):
        held["create"] = _lock_is_held(store)
        return real_create(key, **kwargs)

    def ping(endpoint):
        held["ping"] = _lock_is_held(store)

    def spawn(*args, **kwargs):
        held["spawn"] = _lock_is_held(store)
        return 4242

    api.create_runtime = create_runtime
    _use_api(monkeypatch, api)
    mock_common_state.client.keep_alive_assignment.side_effect = ping
    mocker.patch(f"colab_cli.commands.{'session' if command == 'new' else 'run'}.spawn_keep_alive", side_effect=spawn)

    result = _invoke_api_allocation(command, tmp_path)

    assert result.exit_code == 0, result.output
    assert held == {"create": True, "ping": True, "spawn": True}
    assert not _lock_is_held(store)


def _failing_create(store):
    return FakeApi(store, create_error=ColabApiError("create failed", status="INTERNAL"))


@pytest.mark.parametrize("command", ["new", "run"])
@pytest.mark.parametrize("failure", ["create_error", "preflight_interrupt", "scope_error"])
def test_an_api_allocation_releases_the_session_lock_when_it_fails(
    command, failure, store, mock_common_state, monkeypatch, no_daemon, tmp_path
):
    api = _failing_create(store) if failure == "create_error" else FakeApi(store)
    _use_api(monkeypatch, api)
    if failure == "preflight_interrupt":
        mock_common_state.client.keep_alive_assignment.side_effect = KeyboardInterrupt()
    if failure == "scope_error":
        mock_common_state.client.keep_alive_assignment.side_effect = _scope_error()
    # Keep a reference to every lock the command takes. A FileLock that is
    # garbage-collected releases itself, which would hide a missing release.
    handed_out = []
    real_lock = store.api_allocation_lock
    monkeypatch.setattr(store, "api_allocation_lock", lambda name: handed_out.append(real_lock(name)) or handed_out[-1])

    result = _invoke_api_allocation(command, tmp_path)

    assert result.exit_code != 0
    assert len(handed_out) == 1
    assert not handed_out[0].is_locked
    assert not _lock_is_held(store)


def test_a_tunnel_new_succeeds_while_the_api_allocation_lock_of_its_name_is_held(
    store, mock_common_state, mocker, short_lock_wait
):
    assignment = MagicMock()
    assignment.__class__ = PostAssignmentResponse
    assignment.endpoint, assignment.runtime_proxy_info.url, assignment.runtime_proxy_info.token = (
        "m-s-tunnel", "https://tunnel.example", "FAKE-TUNNEL-TOKEN",
    )
    mock_common_state.client.assign.return_value = assignment
    mocker.patch("colab_cli.commands.session.spawn_keep_alive", return_value=4242)

    with _another_process_allocating(store):
        result = runner.invoke(app, ["new", "-s", "s"])

    assert result.exit_code == 0, result.output
    assert store.get("s").endpoint == "m-s-tunnel"


def test_stop_waits_for_an_api_allocation_that_finishes_and_stops_its_session(
    store, mock_common_state, monkeypatch
):
    # The allocation holds the lock, writes the session record of runtime
    # mc-new in place of its pending record, and releases the lock 0.2 s
    # after `stop` starts waiting. `stop` must then stop the session, not
    # delete the runtime through the pending record it would have read
    # without the lock.
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-new"))
    api = FakeApi(store)
    _use_api(monkeypatch, api)
    locked = threading.Event()

    def allocation():
        with _another_process_allocating(store):
            locked.set()
            time.sleep(0.2)
            store.add(SessionState(name="s", token="t", url="u", endpoint="m-s-new", api_runtime="runtimes/mc-new"))

    thread = threading.Thread(target=allocation)
    thread.start()
    locked.wait(5)
    result = runner.invoke(app, ["stop", "-s", "s"])
    thread.join(5)

    assert result.exit_code == 0, result.output
    mock_common_state.client.unassign.assert_called_once_with("m-s-new")
    assert api.deleted == []
    assert (store.list(), store.list_pending_api_runtimes()) == ({}, {})


def test_stop_keeps_a_session_record_that_a_new_wrote_while_the_previous_vm_was_released(
    store, mock_common_state, caplog
):
    store.add(SessionState(name="s", token="t", url="u", endpoint="m-s-old"))

    def unassign(endpoint):
        # A `new -s s` finishes while `stop` releases m-s-old.
        store.add(SessionState(name="s", token="t2", url="u2", endpoint="m-s-new"))

    mock_common_state.client.unassign.side_effect = unassign

    with caplog.at_level("WARNING", logger="colab_cli.state"):
        result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 0, result.output
    assert store.get("s").endpoint == "m-s-new"
    assert "now has another endpoint" in result.output
    assert "m-s-new" in caplog.text and "m-s-old" in caplog.text


def test_stop_prints_no_replacement_message_when_another_stop_removed_the_pending_record(
    store, mock_common_state, monkeypatch
):
    store.add_pending_api_runtime("s", _pending(runtime="runtimes/mc-a"))
    api = FakeApi(store)

    def delete_while_another_stop_removes_the_record(name):
        api.deleted.append(name)
        store.remove_pending_api_runtime("s", "runtimes/mc-a")

    api.delete_runtime = delete_while_another_stop_removes_the_record
    _use_api(monkeypatch, api)

    result = runner.invoke(app, ["stop", "-s", "s"])

    assert result.exit_code == 0, result.output
    assert store.list_pending_api_runtimes() == {}
    assert "another runtime" not in result.output


def test_session_and_pending_reads_both_records_of_a_name(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))
    assert store.session_and_pending("s") == (None, None)

    store.add_pending_api_runtime("s", _pending())
    assert store.session_and_pending("s") == (None, store.get_pending_api_runtime("s"))

    live = SessionState(name="s", token="t", url="u", endpoint="m-s-live")
    store.add(live)
    assert store.session_and_pending("s") == (live, store.get_pending_api_runtime("s"))


def test_a_symlinked_store_file_and_its_target_share_one_api_allocation_lock(tmp_path):
    target_dir, link_dir = tmp_path / "target", tmp_path / "link"
    target_dir.mkdir()
    link_dir.mkdir()
    (target_dir / "sessions.json").write_text("{}")
    (link_dir / "sessions.json").symlink_to(target_dir / "sessions.json")
    through_target = StateStore(str(target_dir / "sessions.json"))
    through_link = StateStore(str(link_dir / "sessions.json"))

    assert through_link.api_allocation_lock("s").lock_file == through_target.api_allocation_lock("s").lock_file
    with _another_process_allocating(through_target):
        assert _lock_is_held(through_link)


def test_two_store_files_in_one_directory_have_separate_api_allocation_locks_for_one_session_name(tmp_path):
    first = StateStore(str(tmp_path / "a.json"))
    second = StateStore(str(tmp_path / "b.json"))

    assert first.api_allocation_lock("s").lock_file != second.api_allocation_lock("s").lock_file
    with _another_process_allocating(first):
        assert not _lock_is_held(second)


def test_the_api_allocation_lock_file_is_next_to_the_store_and_named_by_a_hash(tmp_path):
    store = StateStore(str(tmp_path / "sessions.json"))

    a, b = store.api_allocation_lock("a/../b c"), store.api_allocation_lock("other")

    assert os.path.dirname(a.lock_file) == str(tmp_path / "api-allocation-locks")
    assert a.lock_file != b.lock_file
    assert "/" not in os.path.basename(a.lock_file) and " " not in os.path.basename(a.lock_file)
