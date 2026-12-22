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

import json
import logging
import os
import stat

import pytest

from colab_cli import private_files
from colab_cli.private_files import (
    ensure_private_dir,
    open_private_for_write,
    restrict_file_mode,
)
from colab_cli.state import SessionState, SettingsStore, Settings, StateStore


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_the_conftest_home_is_a_temporary_directory_not_the_real_home():
    assert "colab-cli-test-home-" in os.path.expanduser("~")


def test_ensure_private_dir_creates_the_directory_with_mode_0700(tmp_path):
    directory = tmp_path / "colab-cli"

    assert ensure_private_dir(str(directory)) is None

    assert _mode(directory) == 0o700


def test_ensure_private_dir_restricts_an_existing_0755_directory_and_warns(tmp_path, caplog):
    directory = tmp_path / "colab-cli"
    directory.mkdir()
    os.chmod(directory, 0o755)

    with caplog.at_level(logging.WARNING):
        ensure_private_dir(str(directory))

    assert _mode(directory) == 0o700
    assert str(directory) in caplog.text
    assert "0o755" in caplog.text and "0o700" in caplog.text


def test_ensure_private_dir_leaves_the_parent_directory_mode_unchanged(tmp_path):
    parent = tmp_path / "config"
    parent.mkdir()
    os.chmod(parent, 0o755)

    ensure_private_dir(str(parent / "colab-cli"))

    assert _mode(parent) == 0o755


def test_restrict_file_mode_restricts_a_0644_file_and_warns(tmp_path, caplog):
    path = tmp_path / "token.json"
    path.write_text("{}")
    os.chmod(path, 0o644)

    with caplog.at_level(logging.WARNING):
        restrict_file_mode(str(path))

    assert _mode(path) == 0o600
    assert str(path) in caplog.text and "0o644" in caplog.text


def test_restrict_file_mode_ignores_a_missing_file_and_a_0600_file(tmp_path, caplog):
    path = tmp_path / "token.json"
    restrict_file_mode(str(path))
    path.write_text("{}")
    os.chmod(path, 0o600)

    with caplog.at_level(logging.WARNING):
        restrict_file_mode(str(path))

    assert caplog.text == ""


def test_a_mode_that_cannot_be_changed_is_reported_and_does_not_raise(tmp_path, caplog, mocker):
    path = tmp_path / "token.json"
    path.write_text("{}")
    os.chmod(path, 0o644)
    mocker.patch.object(private_files.os, "chmod", side_effect=PermissionError(1, "Operation not permitted"))

    with caplog.at_level(logging.WARNING):
        restrict_file_mode(str(path))
        ensure_private_dir(str(tmp_path))

    assert "Operation not permitted" in caplog.text
    assert str(path) in caplog.text


def test_open_private_for_write_creates_a_new_file_with_mode_0600(tmp_path):
    path = tmp_path / "token.json"

    with open_private_for_write(str(path)) as f:
        f.write("secret")

    assert path.read_text() == "secret"
    assert _mode(path) == 0o600


def test_open_private_for_write_truncates_and_restricts_an_existing_0644_file(tmp_path):
    path = tmp_path / "token.json"
    path.write_text("old content that is longer")
    os.chmod(path, 0o644)

    with open_private_for_write(str(path)) as f:
        f.write("new")

    assert path.read_text() == "new"
    assert _mode(path) == 0o600


@pytest.mark.parametrize(
    "store_cls,model",
    [
        (StateStore, None),
        (SettingsStore, Settings()),
    ],
)
def test_a_store_creates_its_file_with_mode_0600(tmp_path, store_cls, model):
    path = tmp_path / "colab-cli" / "store.json"
    store = store_cls(str(path))

    if model is None:
        store.add(SessionState(name="s", token="FAKE-PROXY-TOKEN", url="u", endpoint="e"))
    else:
        store.save(model)

    assert _mode(path) == 0o600
    assert json.loads(path.read_text())


def test_a_store_restricts_an_existing_0644_file_when_it_is_opened(tmp_path, caplog):
    path = tmp_path / "colab-cli" / "sessions.json"
    path.parent.mkdir()
    path.write_text("{}")
    os.chmod(path, 0o644)

    with caplog.at_level(logging.WARNING):
        StateStore(str(path))

    assert _mode(path) == 0o600
    assert "0o644" in caplog.text


def test_a_store_outside_the_default_directory_keeps_its_parent_directory_mode(tmp_path):
    parent = tmp_path / "shared"
    parent.mkdir()
    os.chmod(parent, 0o755)

    StateStore(str(parent / "sessions.json")).add(
        SessionState(name="s", token="FAKE-PROXY-TOKEN", url="u", endpoint="e")
    )

    assert _mode(parent) == 0o755
    assert _mode(parent / "sessions.json") == 0o600


def test_the_default_config_directory_is_restricted_when_a_store_uses_it(caplog):
    config_dir = os.path.expanduser("~/.config/colab-cli")
    os.makedirs(config_dir, exist_ok=True)
    os.chmod(config_dir, 0o755)

    with caplog.at_level(logging.WARNING):
        SettingsStore()

    assert _mode(config_dir) == 0o700
