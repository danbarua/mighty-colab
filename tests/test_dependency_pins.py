"""Tests for dependency version bounds declared in pyproject.toml."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parent.parent


def _requirement(name: str) -> Requirement:
    dependencies = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    matches = [Requirement(d) for d in dependencies if Requirement(d).name == name]
    assert len(matches) == 1, f"expected one {name} requirement, found {matches}"
    return matches[0]


def _locked_version(name: str) -> str:
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    versions = [p["version"] for p in packages if p["name"] == name]
    assert len(versions) == 1, f"expected one locked {name}, found {versions}"
    return versions[0]


def test_typer_requirement_admits_the_locked_typer_version():
    # CI runs against uv.lock, so the locked typer is the only version tested.
    assert _requirement("typer").specifier.contains(_locked_version("typer"))


def test_typer_requirement_excludes_versions_before_0_29():
    # mcp_server.py reads Typer parameter types from `type_descriptor`,
    # which typer 0.29 introduced. Earlier Typer parameters carry a Click
    # `type` instead, and CI does not test that combination.
    spec = _requirement("typer").specifier
    assert not spec.contains("0.28.0")
    assert spec.contains("0.29.0")
