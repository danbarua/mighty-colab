"""Tests for dependency version bounds declared in pyproject.toml."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _requirement(name: str) -> Requirement:
    dependencies = tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]
    matches = [Requirement(d) for d in dependencies if Requirement(d).name == name]
    assert len(matches) == 1, f"expected one {name} requirement, found {matches}"
    return matches[0]


def test_typer_requirement_excludes_0_29_whose_parameters_have_no_click_type():
    # typer 0.29 Parameters have no `param.type`; mcp_server.py reads it to
    # build tool schemas and to coerce tools/call arguments.
    spec = _requirement("typer").specifier
    assert not spec.contains("0.29.0")
    assert not spec.contains("0.29.5")


def test_typer_requirement_still_allows_the_locked_and_newest_compatible_versions():
    spec = _requirement("typer").specifier
    assert spec.contains("0.26.7")
    assert spec.contains("0.28.0")
