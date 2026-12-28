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

import logging
import time
from typing import Any, Callable, Dict, List, Optional

from colab_cli._vendor import jupyter_kernel_client
import requests

# Seconds the kernel client waits for the kernel websocket to open on a job's
# VM, or on a session's VM allocated through the Colab API. The vendored
# client's default, 10 s, is shorter than the 14.9 to 38.5 s that such VMs
# have taken to open it (issue #102).
KERNEL_CONNECT_TIMEOUT = 60.0


def kernel_connect_timeout(session) -> Optional[float]:
    """The `connect_timeout` for a ColabRuntime on `session`'s VM.

    Returns KERNEL_CONNECT_TIMEOUT when the session was allocated through the
    Colab API (`session.api_runtime` is set). Returns None otherwise, which
    keeps the vendored client's 10 s wait.
    """
    return KERNEL_CONNECT_TIMEOUT if session.api_runtime else None


class KernelWebSocketNotOpen(TimeoutError):
    """The kernel websocket did not open within the client's connect wait.

    The vendored kernel client waits `wait_seconds` for the websocket and
    then starts its channels whether or not the websocket opened. Without
    this check, the next execute fails with `Connection was lost.`, which
    reads as a connection that opened and then dropped.
    """

    def __init__(self, wait_seconds: float):
        self.wait_seconds = wait_seconds
        super().__init__(f"the kernel websocket did not open within {wait_seconds:g} s")


class ColabRuntime:
    def __init__(
        self,
        url: str,
        token: str,
        session_name: Optional[str] = None,
        history: Optional[Any] = None,
        kernel_id: Optional[str] = None,
        session_id: Optional[str] = None,
        on_kernel_started: Optional[Callable[[str], None]] = None,
        on_session_started: Optional[Callable[[str], None]] = None,
        connect_timeout: Optional[float] = None,
    ):
        # connect_timeout: seconds the kernel client waits for the websocket
        # to open. None uses the vendored client's REQUEST_TIMEOUT (10 s by
        # default).
        self.connect_timeout = connect_timeout
        # Whether the websocket was open when the channels started; None
        # until the kernel client has started.
        self._websocket_opened_at_start: Optional[bool] = None
        self.url = url
        self.token = token
        self.session_name = session_name
        self.history = history
        self.kernel_id = kernel_id
        self.session_id = session_id
        self.on_kernel_started = on_kernel_started
        self.on_session_started = on_session_started
        self._kernel_client = None
        self.colab_request_hook: Optional[Callable[[Dict[str, Any], Any], None]] = None

    def _apply_ws_hook(self):
        wsclient = self._kernel_client._manager.client
        original_on_message = wsclient.kernel_socket.on_message

        def hooked_on_message(s_ws, message):
            if not self.colab_request_hook:
                return original_on_message(s_ws, message)

            try:
                from colab_cli._vendor.jupyter_kernel_client.wsclient import (
                    JupyterSubprotocol,
                )

                if wsclient._subprotocol == JupyterSubprotocol.DEFAULT:
                    from colab_cli._vendor.jupyter_kernel_client.wsclient import (
                        deserialize_msg_from_ws_default,
                    )

                    deserialize_msg = deserialize_msg_from_ws_default(message)
                elif wsclient._subprotocol == JupyterSubprotocol.V1:
                    from colab_cli._vendor.jupyter_kernel_client.wsclient import (
                        deserialize_msg_from_ws_v1,
                    )

                    channel, msg_list = deserialize_msg_from_ws_v1(message)
                    deserialize_msg = wsclient.session.deserialize(msg_list)
                else:
                    deserialize_msg = None

                if deserialize_msg:
                    msg_type = deserialize_msg.get("msg_type")
                    if msg_type == "colab_request":
                        # We pass the deserialized msg and the wsclient to the hook
                        if self.colab_request_hook(deserialize_msg, wsclient):
                            # If the hook returns True, we intercept and do NOT pass to original
                            return

            except Exception as e:
                logging.debug(f"Error in colab_request hook: {e}")

            # Call original for all other messages
            original_on_message(s_ws, message)

        wsclient.kernel_socket.on_message = hooked_on_message

    @property
    def kernel_client(self):
        if not self._kernel_client:
            retries = 3
            backoff = 2
            last_err = None

            for i in range(retries):
                try:
                    client_kwargs = {
                        "subprotocol": jupyter_kernel_client.JupyterSubprotocol.DEFAULT,
                        "extra_params": {"colab-runtime-proxy-token": self.token},
                    }
                    if self.session_id:
                        # WSSession (Session) expects 'session' for the ID
                        client_kwargs["session"] = self.session_id
                    if self.connect_timeout is not None:
                        # KernelWebSocketClient's `timeout` is its websocket
                        # connect wait (and the join wait when it stops).
                        client_kwargs["timeout"] = self.connect_timeout

                    # `colab_cli._vendor.jupyter_kernel_client` is a vendored
                    # copy of googlecolab's fork (see VENDOR.md) -- it always
                    # exports `KernelClient`; there is no wrong-distribution
                    # case to guard against anymore.
                    self._kernel_client = jupyter_kernel_client.KernelClient(
                        server_url=self.url,
                        token=self.token,
                        kernel_id=self.kernel_id,
                        client_kwargs=client_kwargs,
                        headers={
                            "X-Colab-Client-Agent": "colab-cli",
                            "X-Colab-Runtime-Proxy-Token": self.token,
                        },
                    )
                    # Force _own_kernel to False. This prevents jupyter-kernel-client
                    # from automatically deleting the kernel when the client is closed or deleted.
                    self._kernel_client._own_kernel = False

                    self._kernel_client.start()
                    self._apply_ws_hook()
                    self._websocket_opened_at_start = bool(
                        self._kernel_client._manager.client.channels_running
                    )
                    if not self._websocket_opened_at_start:
                        logging.warning(
                            "kernel %s: the kernel websocket did not open within %g s "
                            "of starting the channels; an execute fails unless it "
                            "opens before then",
                            self._kernel_client.id, self._connect_wait(),
                        )

                    # Capture IDs if we started fresh
                    if not self.kernel_id and self._kernel_client.id:
                        self.kernel_id = self._kernel_client.id
                        if self.on_kernel_started:
                            self.on_kernel_started(self.kernel_id)

                    if (
                        not self.session_id
                        and self._kernel_client._manager.client.session.session
                    ):
                        self.session_id = (
                            self._kernel_client._manager.client.session.session
                        )
                        if self.on_session_started:
                            self.on_session_started(self.session_id)
                    break
                except (
                    requests.exceptions.ReadTimeout,
                    requests.exceptions.ConnectTimeout,
                ) as e:
                    last_err = e
                    # Close whatever partially-started client this attempt
                    # built before the next iteration discards the
                    # reference -- same best-effort cleanup as stop().
                    if self._kernel_client:
                        try:
                            client = self._kernel_client._manager.client
                            client.stop_channels()
                            if client.kernel_socket:
                                client.kernel_socket.close()
                        except Exception:
                            logging.exception(
                                "Error closing kernel client before retry"
                            )
                        self._kernel_client = None
                    if i < retries - 1:
                        sleep_time = backoff ** (i + 1)
                        logging.debug(
                            f"Kernel startup timeout, retrying in {sleep_time}s..."
                            f" ({i + 1}/{retries})"
                        )
                        time.sleep(sleep_time)
                    else:
                        raise last_err
                except Exception as e:
                    raise e

        return self._kernel_client

    def _connect_wait(self) -> float:
        if self.connect_timeout is not None:
            return self.connect_timeout
        from colab_cli._vendor.jupyter_kernel_client.constants import REQUEST_TIMEOUT

        return REQUEST_TIMEOUT

    def _require_open_websocket(self, kernel_client) -> None:
        """Raise KernelWebSocketNotOpen when the websocket never opened.

        A websocket that opened at start and closed later is left to the
        kernel client, which reports it as `Connection was lost.`."""
        if self._websocket_opened_at_start is False and not (
            kernel_client._manager.client.channels_running
        ):
            raise KernelWebSocketNotOpen(self._connect_wait())

    def restart(
        self,
        timeout: Optional[float] = None,
    ):
        if timeout is None:
            self.kernel_client.restart()
        else:
            self.kernel_client.restart(timeout=timeout)

    def execute_code(
        self,
        code: str,
        allow_stdin: bool = False,
        stdin_hook: Any = None,
        output_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
        timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        # ``jupyter_kernel_client`` defaults ``timeout`` to ``REQUEST_TIMEOUT``
        # (10 seconds) on both ``execute`` and ``execute_interactive``. That
        # value is a wall-clock budget that shrinks every time the poll loop
        # iterates -- as long as iopub/stdin events arrive back-to-back the
        # call survives, but a single >10s quiet stretch (e.g. a kernel
        # blocked on ``input_request`` while the user OAuths in the browser)
        # will raise ``TimeoutError`` even though the underlying execution is
        # still healthy. Callers that know they need a longer ceiling can
        # pass ``timeout=`` here; otherwise we forward whatever the upstream
        # default is (currently 10s).
        kwargs = {"allow_stdin": allow_stdin}
        if timeout is not None:
            kwargs["timeout"] = timeout

        # Wrap stdin_hook to log inputs
        original_stdin_hook = stdin_hook

        def wrapped_stdin_hook(prompt):
            if self.history and self.session_name:
                self.history.log_event(
                    self.session_name, "stdin_request", {"prompt": prompt}
                )

            res = original_stdin_hook(prompt) if original_stdin_hook else input(prompt)

            if self.history and self.session_name:
                self.history.log_event(self.session_name, "input_reply", {"value": res})
            return res

        if allow_stdin:
            kwargs["stdin_hook"] = wrapped_stdin_hook

        self._require_open_websocket(self.kernel_client)

        if output_hook:
            # If we have an output hook, we use execute_interactive and manage buffering ourselves
            outputs = []

            def wrapped_output_hook(msg):
                from colab_cli._vendor.jupyter_kernel_client.client import (
                    output_hook as default_output_hook,
                )

                # Update local outputs list using the default logic
                new_indexes = default_output_hook(outputs, msg)
                # If new outputs were added, call our streaming hook with the new data
                if new_indexes:
                    for idx in sorted(new_indexes):
                        if idx < len(outputs):
                            output_hook(outputs[idx])

            reply = self.kernel_client.execute_interactive(
                code, output_hook=wrapped_output_hook, **kwargs
            )
            # execute_interactive returns the raw reply message
            reply_content = reply["content"] if reply else {"status": "error"}
        else:
            reply = self.kernel_client.execute(code, **kwargs)
            if not reply:
                return []
            outputs = reply.get("outputs", [])
            reply_content = reply

        # If there's an error status but no error in outputs, synthesize one
        if reply_content.get("status") == "error":
            has_error_output = any(o.get("output_type") == "error" for o in outputs)
            if not has_error_output:
                outputs.append(
                    {
                        "output_type": "error",
                        "ename": reply_content.get("ename", "Error"),
                        "evalue": reply_content.get("evalue", "Unknown error"),
                        "traceback": reply_content.get("traceback", []),
                    }
                )

        return outputs

    def stop(self, shutdown_kernel: bool = False):
        if self._kernel_client:
            try:
                # We manage kernel lifecycle explicitly.
                # To prevent automatic shutdown, we bypass the manager's stop() and
                # directly close the channels and socket.
                client = self._kernel_client._manager.client
                client.stop_channels()
                if client.kernel_socket:
                    client.kernel_socket.close()

                if shutdown_kernel:
                    self._kernel_client._manager.shutdown_kernel(now=True)
            except Exception:
                logging.exception("Error stopping kernel client")
