"""Unit tests for config loading, extension matching, and workspace root resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcp_lsp.config import find_workspace_root, load_config


def test_default_config_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_LSP_CONFIG", raising=False)
    monkeypatch.setattr("mcp_lsp.config.DEFAULT_CONFIG_PATH", tmp_path / "missing.json")
    cfg = load_config()
    assert cfg.config_path is None
    ids = {s.id for s in cfg.servers}
    assert {"python", "kotlin", "c_cpp", "swift"} <= ids


def test_explicit_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.json")


def test_load_custom_config_and_extension_lookup(tmp_path: Path) -> None:
    cfg_file = tmp_path / "mcp-lsp.json"
    cfg_file.write_text(
        json.dumps(
            {
                "requestTimeoutSeconds": 45,
                "diagnosticsWaitSeconds": 5,
                "servers": {
                    "py": {
                        "command": "pyright-langserver",
                        "args": ["--stdio"],
                        "extensions": [".py", "pyi"],
                        "rootMarkers": ["pyproject.toml", ".git"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.request_timeout_seconds == 45.0
    assert cfg.diagnostics_wait_seconds == 5.0
    server = cfg.find_server_for_file(tmp_path / "mod.pyi")
    assert server is not None
    assert server.id == "py"
    assert server.language_id_for(tmp_path / "mod.pyi") == "python"
    assert cfg.find_server_for_file(tmp_path / "mod.rs") is None


def test_kmp_root_prioritizes_settings_gradle_kts(tmp_path: Path) -> None:
    repo = tmp_path / "kmp-app"
    sub = repo / "shared" / "src" / "commonMain" / "kotlin"
    sub.mkdir(parents=True)
    (repo / "settings.gradle.kts").write_text("", encoding="utf-8")
    (repo / "shared" / "build.gradle.kts").write_text("", encoding="utf-8")
    kt_file = sub / "Greeter.kt"
    kt_file.write_text("class Greeter\n", encoding="utf-8")

    markers = ["settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle", ".git"]
    root = find_workspace_root(kt_file, markers)
    assert root == repo.resolve()
