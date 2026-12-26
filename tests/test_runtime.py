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

from unittest.mock import MagicMock, patch

import requests

from colab_cli import _vendor
from colab_cli.runtime import ColabRuntime

jupyter_kernel_client = _vendor.jupyter_kernel_client


def test_colab_runtime_kernel_client():
    """`colab_cli._vendor.jupyter_kernel_client` is a vendored copy of
    googlecolab's fork (see src/colab_cli/_vendor/jupyter_kernel_client/
    VENDOR.md) -- always exports `KernelClient`, always takes `token=`.
    Vendoring removed the prior wrong-distribution failure mode this test
    used to guard against (a plain PyPI install resolved to an unrelated
    same-named project and `exec` died with an AttributeError); there is no
    other distribution to install anymore.
    """
    with patch.object(jupyter_kernel_client, "KernelClient") as mock_kc_cls:
        mock_kc = mock_kc_cls.return_value
        runtime = ColabRuntime("http://url", "token123")

        assert runtime._kernel_client is None

        kc = runtime.kernel_client

        expected_kwargs = {
            "server_url": "http://url",
            "token": "token123",
            "kernel_id": None,
            "client_kwargs": {
                "subprotocol": jupyter_kernel_client.JupyterSubprotocol.DEFAULT,
                "extra_params": {"colab-runtime-proxy-token": "token123"},
            },
            "headers": {
                "X-Colab-Client-Agent": "colab-cli",
                "X-Colab-Runtime-Proxy-Token": "token123",
            },
        }
        mock_kc_cls.assert_called_once_with(**expected_kwargs)
        mock_kc.start.assert_called_once()
        assert kc == mock_kc


def test_colab_runtime_kernel_client_retry_cleans_up_stale_client():
    """On a ReadTimeout/ConnectTimeout retry, the partially-started client
    from the failed attempt must be cleaned up (channels/socket closed)
    before the reference to it is discarded and replaced on the next
    attempt -- otherwise whatever channels/socket the partial start opened
    are leaked."""
    mock_client_1 = MagicMock()

    mock_client_1.start.side_effect = requests.exceptions.ReadTimeout()
    mock_client_2 = MagicMock()

    with patch.object(
        jupyter_kernel_client, "KernelClient", side_effect=[mock_client_1, mock_client_2]
    ), patch("colab_cli.runtime.time.sleep") as mock_sleep:
        runtime = ColabRuntime("http://url", "token123")

        kc = runtime.kernel_client

        assert kc == mock_client_2
        mock_sleep.assert_called_once()
        # The first (failed) client's channels/socket must be closed before
        # the retry loop discards the reference to it.
        mock_client_1._manager.client.stop_channels.assert_called_once()


def test_colab_runtime_execute_code():
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    # Test empty reply
    mock_kc.execute.return_value = {}
    assert runtime.execute_code("print(1)") == []

    # Test normal reply
    mock_kc.execute.return_value = {"outputs": [{"text": "1\n"}]}
    assert runtime.execute_code("print(1)") == [{"text": "1\n"}]

    # Test error status without error output
    mock_kc.execute.return_value = {
        "status": "error",
        "ename": "ValueError",
        "evalue": "bad",
        "outputs": [{"text": "partial"}],
    }
    outputs = runtime.execute_code("raise ValueError")
    assert len(outputs) == 2
    assert outputs[0] == {"text": "partial"}
    assert outputs[1] == {
        "output_type": "error",
        "ename": "ValueError",
        "evalue": "bad",
        "traceback": [],
    }


def test_colab_runtime_execute_code_default_no_timeout():
    """By default, execute_code should NOT pass a timeout (relies on jupyter
    kernel client default), preserving existing behavior for fast / streaming
    workloads."""
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute.return_value = {"outputs": []}
    runtime.execute_code("print(1)")

    _, kwargs = mock_kc.execute.call_args
    assert "timeout" not in kwargs


def test_colab_runtime_execute_code_with_timeout():
    """When a timeout is supplied, it must be forwarded to kernel_client.execute."""
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute.return_value = {"outputs": []}
    runtime.execute_code("print(1)", timeout=600)

    _, kwargs = mock_kc.execute.call_args
    assert kwargs.get("timeout") == 600


def test_colab_runtime_execute_interactive_with_timeout():
    """timeout must also be plumbed through the execute_interactive branch
    (used when an output_hook is supplied)."""
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute_interactive.return_value = {"content": {"status": "ok"}}
    runtime.execute_code("print(1)", output_hook=lambda o: None, timeout=600)

    _, kwargs = mock_kc.execute_interactive.call_args
    assert kwargs.get("timeout") == 600


def test_colab_runtime_stop():
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    runtime.stop()
    mock_kc._manager.client.stop_channels.assert_called_once()


def test_colab_runtime_stop_exception(caplog):
    runtime = ColabRuntime("http://url", "token123")
    mock_kc = MagicMock()
    mock_kc._manager.client.stop_channels.side_effect = Exception("Stop failed")
    runtime._kernel_client = mock_kc

    runtime.stop()  # Should not raise
    assert "Error stopping kernel client" in caplog.text


def test_colab_runtime_stdin_logging():
    mock_history = MagicMock()
    runtime = ColabRuntime(
        "http://url", "token", session_name="test-s", history=mock_history
    )
    mock_kc = MagicMock()
    runtime._kernel_client = mock_kc

    mock_kc.execute.side_effect = lambda code, allow_stdin=False, stdin_hook=None: {
        "outputs": [{"text": stdin_hook("Enter something: ")}]
    }

    with patch("colab_cli.runtime.input", return_value="user input"):
        outputs = runtime.execute_code("code", allow_stdin=True)

    assert outputs == [{"text": "user input"}]
    mock_history.log_event.assert_any_call(
        "test-s", "stdin_request", {"prompt": "Enter something: "}
    )
    mock_history.log_event.assert_any_call(
        "test-s", "input_reply", {"value": "user input"}
    )


def _kernel_client_whose_websocket(opened: bool):
    mock_kc = MagicMock()
    mock_kc._manager.client.channels_running = opened
    return mock_kc


def test_connect_timeout_is_passed_to_the_websocket_client():
    with patch.object(jupyter_kernel_client, "KernelClient") as mock_kc_cls:
        ColabRuntime("http://url", "token123", connect_timeout=60.0).kernel_client

    assert mock_kc_cls.call_args.kwargs["client_kwargs"]["timeout"] == 60.0


def test_execute_code_raises_websocket_not_open_when_the_websocket_never_opened(caplog):
    from colab_cli.runtime import KernelWebSocketNotOpen

    mock_kc = _kernel_client_whose_websocket(opened=False)
    with patch.object(jupyter_kernel_client, "KernelClient", return_value=mock_kc):
        runtime = ColabRuntime("http://url", "token123", connect_timeout=60.0)
        with caplog.at_level("WARNING"):
            try:
                runtime.execute_code("print(1)")
            except KernelWebSocketNotOpen as error:
                raised = error
            else:
                raised = None

    assert raised is not None
    assert raised.wait_seconds == 60.0
    assert "did not open within 60 s" in str(raised)
    mock_kc.execute.assert_not_called()
    assert any("did not open within 60 s" in r.getMessage() for r in caplog.records)


def test_websocket_not_open_names_the_vendored_default_wait_without_a_connect_timeout():
    from colab_cli._vendor.jupyter_kernel_client.constants import REQUEST_TIMEOUT
    from colab_cli.runtime import KernelWebSocketNotOpen

    mock_kc = _kernel_client_whose_websocket(opened=False)
    with patch.object(jupyter_kernel_client, "KernelClient", return_value=mock_kc):
        runtime = ColabRuntime("http://url", "token123")
        try:
            runtime.execute_code("print(1)")
        except KernelWebSocketNotOpen as error:
            assert error.wait_seconds == REQUEST_TIMEOUT
        else:
            raise AssertionError("KernelWebSocketNotOpen was not raised")


def test_execute_code_runs_when_the_websocket_opened_after_the_connect_wait():
    mock_kc = _kernel_client_whose_websocket(opened=False)
    mock_kc.execute.return_value = {"outputs": [{"text": "1\n"}]}
    with patch.object(jupyter_kernel_client, "KernelClient", return_value=mock_kc):
        runtime = ColabRuntime("http://url", "token123", connect_timeout=60.0)
        runtime.kernel_client
        mock_kc._manager.client.channels_running = True

        assert runtime.execute_code("print(1)") == [{"text": "1\n"}]


def test_a_websocket_that_opened_and_then_closed_is_left_to_the_kernel_client():
    """A connection that opened at start and closed later is a lost
    connection; the vendored client reports it as `Connection was lost`."""
    mock_kc = _kernel_client_whose_websocket(opened=True)
    mock_kc.execute.side_effect = RuntimeError("Connection was lost.")
    with patch.object(jupyter_kernel_client, "KernelClient", return_value=mock_kc):
        runtime = ColabRuntime("http://url", "token123")
        runtime.kernel_client
        mock_kc._manager.client.channels_running = False

        try:
            runtime.execute_code("print(1)")
        except RuntimeError as error:
            assert str(error) == "Connection was lost."
        else:
            raise AssertionError("RuntimeError was not raised")


def test_the_vendored_manager_gives_the_connect_timeout_to_the_websocket_client():
    """ColabRuntime passes `timeout` in `client_kwargs`; the vendored
    KernelHttpManager must forward it to KernelWebSocketClient, whose
    `timeout` is the websocket connect wait. The kernel model is set
    directly so no HTTP request is made."""
    from colab_cli._vendor.jupyter_kernel_client.manager import KernelHttpManager

    manager = KernelHttpManager(
        server_url="http://127.0.0.1:9",
        token="FAKE",
        client_kwargs={
            "subprotocol": jupyter_kernel_client.JupyterSubprotocol.DEFAULT,
            "extra_params": {"colab-runtime-proxy-token": "FAKE"},
            "timeout": 60.0,
        },
    )
    manager._KernelHttpManager__kernel = {"id": "k1"}

    client = manager.client

    assert type(client).__name__ == "KernelWebSocketClient"
    assert client.timeout == 60.0
    assert client.channels_running is False
