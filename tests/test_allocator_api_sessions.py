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

import json
from typing import Optional, Tuple
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import ListedAssignment, PostAssignmentResponse
from colab_cli.colab_api import ColabApiError
from colab_cli.state import PENDING_API_RUNTIME_PREFIX, SessionState, StateStore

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
    """The ColabApiClient surface ApiAllocator and `stop` use."""

    quota_project = "test-quota-project"
    poll_interval = 0.0

    def __init__(self, store, *, create_error=None, delete_error=None, exists_after_delete=False):
        self.store = store
        self.create_error = create_error
        self.delete_error = delete_error
        self.exists_after_delete = exists_after_delete
        self.created = []
        self.deleted = []
        self.pending_at_create = None

    def list_runtime_specs(self, read_timeout=30.0):
        return CPU_SPECS

    def create_runtime(self, key, *, runtime_id, request_id, read_timeout):
        self.created.append(runtime_id)
        self.pending_at_create = dict(self.store.list_pending_api_runtimes())
        if self.create_error is not None:
            raise self.create_error
        return {"name": f"runtimes/{runtime_id}", "connectionInfo": {"url": PROXY_URL, "token": "FAKE-API-TOKEN"}}

    def delete_runtime(self, name):
        self.deleted.append(name)
        if self.delete_error is not None:
            raise self.delete_error

    def runtime_exists(self, name):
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


def test_an_interrupted_api_allocation_deletes_the_runtime_and_removes_the_pending_record(store, mock_common_state):
    from colab_cli.client import Accelerator, Variant
    from colab_cli.colab_api import ApiAllocator
    from colab_cli.commands.allocation import allocate_vm

    api = FakeApi(store, create_error=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        allocate_vm(
            command="new", name="s", variant=Variant.DEFAULT, accelerator=Accelerator.NONE, shape=None,
            assign_timeout=30.0, api_allocator=ApiAllocator(api), failure_reason="new_failed",
        )

    assert api.deleted == [f"runtimes/{api.created[0]}"]
    assert store.list_pending_api_runtimes() == {}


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


# -- review fixes: promotion, compare-and-remove, reserved names ------------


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

    assert removed is False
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
        # A concurrent `stop -s s` deleted this runtime and removed its
        # record, and a new allocation recorded runtime B.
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
