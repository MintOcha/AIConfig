"""Tests for harness-specific MCP catalog options."""

import importlib.util
import json
from pathlib import Path
import tomllib

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("aiconfig_install", REPO_ROOT / "scripts" / "install.py")
assert SPEC is not None and SPEC.loader is not None
install = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(install)


@pytest.mark.parametrize("harness", ["omp", "agy"])
def test_kaggle_transport_timeout(tmp_path: Path, monkeypatch, harness: str):
    catalog = tomllib.loads((REPO_ROOT / "mcp.toml").read_text(encoding="utf-8"))["mcp"]
    selection = list(catalog).index("kaggle") + 1
    monkeypatch.setattr("builtins.input", lambda _prompt: str(selection))

    install.install_mcps(harness, tmp_path, dry_run=False)

    filename = "mcp.json" if harness == "omp" else "mcp_config.json"
    server = json.loads((tmp_path / filename).read_text(encoding="utf-8"))["mcpServers"]["kaggle"]
    if harness == "omp":
        assert server["timeout"] == 5_400_000
    else:
        assert "timeout" not in server
