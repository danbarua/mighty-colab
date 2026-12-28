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
"""Options shared by more than one command."""

import typer
from typing_extensions import Annotated

from colab_cli.client import DEFAULT_ASSIGN_READ_TIMEOUT
from colab_cli.colab_api import Allocator

ASSIGN_TIMEOUT_MIN_SECONDS = 1.0

AssignTimeoutOption = Annotated[
    float,
    typer.Option(
        "--assign-timeout",
        min=ASSIGN_TIMEOUT_MIN_SECONDS,
        metavar="SECONDS",
        help=(
            "Seconds to wait for Colab's response to each of the two VM "
            "allocation requests (the read timeout; the connect timeout stays "
            "10 s). Raise it when allocation fails with ReadTimeout."
        ),
    ),
]

DEFAULT_ASSIGN_TIMEOUT = DEFAULT_ASSIGN_READ_TIMEOUT

# `new` and `run`; `job apply` defines its own help text, which also names
# the envelope field.
AllocatorOption = Annotated[
    Allocator,
    typer.Option(
        "--allocator",
        case_sensitive=False,
        help=(
            "How to allocate the VM: `tunnel` (/tun/m/assign, the default) or "
            "`api` (the Colab API's create_runtime). `api` needs a quota "
            "project with colaboratory.googleapis.com enabled, from "
            "GOOGLE_CLOUD_QUOTA_PROJECT or `quota_project` in settings.json."
        ),
    ),
]
