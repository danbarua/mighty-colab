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

import base64
import os
from urllib.parse import quote

import requests

from colab_cli.state import SessionState
from colab_cli.utils import get_status_code

# 1MB, matching JupyterLab's own chunked-upload protocol
# (packages/filebrowser/src/model.ts). Files at or under this size upload in
# a single request; larger files are sliced into CHUNK_SIZE pieces sent as
# sequential requests, the last one flagged chunk=-1 to tell the server to
# finalize the save. This exists to route around request-body-size limits
# in the stack (proxy/gateway/tunnel), not any limit the Contents API itself
# imposes.
CHUNK_SIZE = 1024 * 1024


class ContentsClient:
    def __init__(self, session_state: SessionState):
        self.base_url = session_state.url.rstrip("/")
        self.token = session_state.token

    def _request(
        self,
        method: str,
        path: str,
        params: dict = None,
        json_data: dict = None,
        timeout: tuple[float, float] | None = None,
    ):
        # Quote the path, but don't encode slashes so directory paths stay intact
        quoted_path = quote(path.strip("/"), safe="/")
        url = f"{self.base_url}/api/contents/{quoted_path}"

        req_params = {"authuser": "0", "colab-runtime-proxy-token": self.token}
        if params:
            req_params.update(params)

        request_kwargs = {"params": req_params, "json": json_data}
        if timeout is not None:
            request_kwargs["timeout"] = timeout
        # The query string carries `colab-runtime-proxy-token`, and requests
        # quotes the full URL in its exception messages, which the file
        # commands print. Re-raise the same exception type with the method
        # and the unquoted path only, keeping the request and response.
        # Ported from googlecolab/google-colab-cli#347.
        try:
            response = requests.request(method, url, **request_kwargs)
        except requests.RequestException as e:
            msg = f"Request failed ({type(e).__name__}) for {method} {path}"
            try:
                raise type(e)(msg, request=e.request, response=e.response) from None
            except TypeError:
                raise requests.RequestException(
                    msg, request=e.request, response=e.response
                ) from None

        if get_status_code(response) == 404:
            raise FileNotFoundError(f"File or directory not found: {path}")

        if get_status_code(response) == 500 and method in ("PUT", "POST"):
            # The Colab/Jupyter backend returns a bare 500 for at least one
            # known failure mode: the uploaded payload exceeding an
            # undocumented size limit (the actual threshold isn't published
            # anywhere and isn't queryable). This isn't a fix -- we can't
            # enforce a limit we don't know -- just a better error message
            # than a bare "500 Server Error" for the most likely cause.
            raise requests.exceptions.HTTPError(
                f"Upload failed with a server error (HTTP 500) for '{path}'. "
                "This can happen when a file exceeds an undocumented "
                "Colab/Jupyter backend size limit; consider splitting the "
                "upload or reducing the file size.",
                response=response,
            )

        # `raise_for_status` quotes `response.url`, which carries the proxy
        # token. Report the status, reason, method and path instead.
        # Ported from googlecolab/google-colab-cli#335.
        try:
            response.raise_for_status()
        except requests.HTTPError as e:
            status = get_status_code(response)
            reason = getattr(response, "reason", None)
            detail = f" {reason}" if isinstance(reason, str) and reason else ""
            raise requests.HTTPError(
                f"HTTP {status}{detail} for {method} {path}",
                request=e.request,
                response=e.response,
            ) from None

        # DELETE doesn't return JSON
        if method == "DELETE":
            return None

        return response.json()

    def list_dir(self, path: str):
        return self._request("GET", path)

    def makedirs(self, remote_dir: str, timeout: tuple[float, float] | None = None):
        """Create `remote_dir` and every missing ancestor. Idempotent.

        The Jupyter Contents API will not create parents implicitly: a PUT
        of `a/b/c.py` when `a/b` does not exist fails, and the Colab
        backend reports it as a bare HTTP 500 rather than a 404. That
        misleading status is why this is worth a dedicated method -- the
        500 handler in `_request` reasonably attributes 500s to the known
        size-limit failure, so a missing directory otherwise surfaces as
        "your file is too big" for a 222-byte `__init__.py`.
        """
        parts = [p for p in remote_dir.strip("/").split("/") if p]
        for i in range(1, len(parts) + 1):
            path = "/".join(parts[:i])
            try:
                existing = self._request("GET", path, timeout=timeout)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                if existing.get("type") != "directory":
                    raise NotADirectoryError(
                        f"Cannot create directory {remote_dir!r}: {path!r} "
                        "already exists and is a file"
                    )
                continue
            self._request(
                "PUT",
                path,
                json_data={"type": "directory", "path": path},
                timeout=timeout,
            )

    def upload(
        self,
        local_path: str,
        remote_path: str,
        timeout: tuple[float, float] | None = None,
    ):
        file_size = os.path.getsize(local_path)
        filename = remote_path.split("/")[-1]
        base_payload = {
            "name": filename,
            "path": remote_path,
            "type": "file",
            "format": "base64",
        }

        if file_size <= CHUNK_SIZE:
            with open(local_path, "rb") as f:
                content_b64 = base64.b64encode(f.read()).decode("ascii")
            return self._request(
                "PUT",
                remote_path,
                json_data={**base_payload, "content": content_b64, "chunk": 1},
                timeout=timeout,
            )

        result = None
        with open(local_path, "rb") as f:
            chunk_index = 0
            bytes_sent = 0
            while True:
                piece = f.read(CHUNK_SIZE)
                if not piece and bytes_sent < file_size:
                    raise IOError(
                        f"'{local_path}' changed size during upload (read 0 "
                        f"bytes at offset {bytes_sent} but expected "
                        f"{file_size} bytes total); aborting instead of "
                        "retrying forever."
                    )
                chunk_index += 1
                bytes_sent += len(piece)
                is_last = bytes_sent >= file_size
                chunk = -1 if is_last else chunk_index
                content_b64 = base64.b64encode(piece).decode("ascii")
                result = self._request(
                    "PUT",
                    remote_path,
                    json_data={
                        **base_payload,
                        "content": content_b64,
                        "chunk": chunk,
                    },
                    timeout=timeout,
                )
                if is_last:
                    break
        return result

    def download(self, remote_path: str, local_path: str):
        data = self._request("GET", remote_path, params={"content": "1"})

        if data.get("type") == "directory":
            raise IsADirectoryError(f"Cannot download a directory: {remote_path}")

        content = data.get("content", "")
        fmt = data.get("format")

        if fmt == "base64":
            content_bytes = base64.b64decode(content)
        else:
            # Assume text if it's not base64 explicitly encoded
            content_bytes = str(content).encode("utf-8")

        with open(local_path, "wb") as f:
            f.write(content_bytes)

    def rm(
        self, remote_path: str, timeout: tuple[float, float] | None = None
    ):
        self._request("DELETE", remote_path, timeout=timeout)
