"""Live integration tests against pyright-langserver, clangd, kotlin-lsp, and MCP stdio."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mcp_lsp.config import AppConfig, ServerConfig, load_config
from mcp_lsp.manager import LspManager
from mcp_lsp.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GLOBAL_MCP_LSP_CONFIG = Path.home() / ".gemini" / "config" / "mcp-lsp.json"


async def _call_tool_json(mcp, name: str, args: dict) -> dict:
    raw = await mcp.call_tool(name, args)
    # FastMCP returns either (content, structured) tuple, CallToolResult, or list of content blocks
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    if hasattr(raw, "structured_content") and isinstance(raw.structured_content, dict):
        return raw.structured_content
    if hasattr(raw, "content"):
        blocks = raw.content
    else:
        blocks = raw
    for block in blocks:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"Could not parse tool output for {name}: {raw!r}")


@pytest.mark.skipif(shutil.which("pyright-langserver") is None, reason="pyright-langserver not installed")
async def test_live_python_pyright_end_to_end(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    mod = tmp_path / "sample.py"
    mod.write_text(
        "def add_numbers(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "\n"
        "result: str = add_numbers(1, 2)\n"
        "other = add_numbers(3, 4)\n",
        encoding="utf-8",
    )
    cfg = AppConfig(
        request_timeout_seconds=30.0,
        diagnostics_wait_seconds=5.0,
        servers=[
            ServerConfig(
                id="python",
                command="pyright-langserver",
                args=["--stdio"],
                extensions=[".py", ".pyi"],
                root_markers=["pyproject.toml", ".git"],
            )
        ],
    )
    cfg_path = tmp_path / "mcp-lsp.json"
    cfg_path.write_text(
        json.dumps(
            {
                "requestTimeoutSeconds": 30,
                "diagnosticsWaitSeconds": 5,
                "servers": {
                    "python": {
                        "command": "pyright-langserver",
                        "args": ["--stdio"],
                        "extensions": [".py", ".pyi"],
                        "rootMarkers": ["pyproject.toml", ".git"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    mcp, manager = create_server(cfg_path)
    try:
        diags = await _call_tool_json(mcp, "lsp_diagnostics", {"file_path": str(mod), "wait_seconds": 5.0})
        assert diags["server"] == "python"
        assert diags["count"] >= 1
        assert any("str" in d["message"] and "int" in d["message"] for d in diags["diagnostics"])

        # Go-to-definition from `add_numbers` on line 4, col 15
        defn = await _call_tool_json(mcp, "lsp_definition", {"file_path": str(mod), "line": 4, "column": 15})
        assert defn["count"] == 1
        assert defn["definitions"][0]["line"] == 1

        # References (declaration + 2 calls)
        refs = await _call_tool_json(mcp, "lsp_references", {"file_path": str(mod), "line": 1, "column": 5})
        assert refs["total_count"] == 3

        # Hover type info
        hover = await _call_tool_json(mcp, "lsp_hover", {"file_path": str(mod), "line": 4, "column": 15})
        assert "add_numbers" in hover["contents"]

        # Document symbols
        syms = await _call_tool_json(mcp, "lsp_document_symbols", {"file_path": str(mod)})
        names = {s["name"] for s in syms["symbols"]}
        assert "add_numbers" in names

        # Rename dry-run first, then apply
        dry = await _call_tool_json(
            mcp,
            "lsp_rename",
            {"file_path": str(mod), "line": 1, "column": 5, "new_name": "sum_ints", "dry_run": True},
        )
        assert dry["dry_run"] is True
        assert dry["applied"] is False
        assert dry["file_count"] == 1
        assert "add_numbers" in mod.read_text(encoding="utf-8")

        applied = await _call_tool_json(
            mcp,
            "lsp_rename",
            {"file_path": str(mod), "line": 1, "column": 5, "new_name": "sum_ints", "dry_run": False},
        )
        assert applied["applied"] is True
        updated_text = mod.read_text(encoding="utf-8")
        assert "def sum_ints" in updated_text
        assert "sum_ints(1, 2)" in updated_text
        assert "sum_ints(3, 4)" in updated_text
    finally:
        await manager.shutdown_all()


@pytest.mark.skipif(shutil.which("clangd") is None, reason="clangd not installed")
async def test_live_clangd_smoke(tmp_path: Path) -> None:
    c_file = tmp_path / "main.c"
    c_file.write_text(
        "int square(int x) { return x * x; }\n"
        "int main(void) { return square(4); }\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "mcp-lsp.json"
    cfg_path.write_text(
        json.dumps(
            {
                "requestTimeoutSeconds": 30,
                "diagnosticsWaitSeconds": 5,
                "servers": {
                    "c_cpp": {
                        "command": "clangd",
                        "args": ["--background-index=false"],
                        "extensions": [".c", ".h"],
                        "rootMarkers": ["compile_commands.json", ".git"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    mcp, manager = create_server(cfg_path)
    try:
        defn = await _call_tool_json(mcp, "lsp_definition", {"file_path": str(c_file), "line": 2, "column": 25})
        assert defn["server"] == "c_cpp"
        assert defn["count"] >= 1
        assert defn["definitions"][0]["line"] == 1
    finally:
        await manager.shutdown_all()


@pytest.mark.skipif(shutil.which("kotlin-lsp") is None, reason="kotlin-lsp not installed")
async def test_live_kotlin_lsp_smoke(tmp_path: Path) -> None:
    (tmp_path / "settings.gradle.kts").write_text('rootProject.name = "demo"\n', encoding="utf-8")
    src_dir = tmp_path / "src" / "main" / "kotlin"
    src_dir.mkdir(parents=True)
    kt_file = src_dir / "Main.kt"
    kt_file.write_text(
        "fun greet(name: String): String = \"Hello, $name\"\n"
        "fun main() {\n"
        "    println(greet(\"World\"))\n"
        "}\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "mcp-lsp.json"
    cfg_path.write_text(
        json.dumps(
            {
                "requestTimeoutSeconds": 120,
                "diagnosticsWaitSeconds": 10,
                "servers": {
                    "kotlin": {
                        "command": "kotlin-lsp",
                        "args": ["--stdio"],
                        "extensions": [".kt", ".kts"],
                        "rootMarkers": ["settings.gradle.kts", "settings.gradle", "build.gradle.kts", ".git"],
                        "requestTimeoutSeconds": 120,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    mcp, manager = create_server(cfg_path)
    try:
        status_before = await _call_tool_json(mcp, "lsp_status", {})
        assert status_before["configured_servers"][0]["available"] is True

        # Trigger kotlin-lsp initialization and verify it responds cleanly.
        syms = await _call_tool_json(mcp, "lsp_document_symbols", {"file_path": str(kt_file)})
        assert syms["server"] == "kotlin"
        assert syms["count"] >= 0

        diags = await _call_tool_json(mcp, "lsp_diagnostics", {"file_path": str(kt_file), "wait_seconds": 5.0})
        assert diags["server"] == "kotlin"
    finally:
        await manager.shutdown_all()


@pytest.mark.skipif(shutil.which("sourcekit-lsp") is None, reason="sourcekit-lsp not installed")
async def test_live_sourcekit_lsp_smoke(tmp_path: Path) -> None:
    (tmp_path / "Package.swift").write_text(
        '// swift-tools-version: 5.9\n'
        'import PackageDescription\n'
        'let package = Package(\n'
        '    name: "Demo",\n'
        '    targets: [.executableTarget(name: "Demo")]\n'
        ')\n',
        encoding="utf-8",
    )
    src_dir = tmp_path / "Sources" / "Demo"
    src_dir.mkdir(parents=True)
    swift_file = src_dir / "Main.swift"
    swift_file.write_text(
        'func greet(name: String) -> String {\n'
        '    return "Hello, \\(name)"\n'
        '}\n'
        'let message = greet(name: "World")\n',
        encoding="utf-8",
    )
    cfg_path = tmp_path / "mcp-lsp.json"
    cfg_path.write_text(
        json.dumps(
            {
                "requestTimeoutSeconds": 60,
                "diagnosticsWaitSeconds": 5,
                "servers": {
                    "swift": {
                        "command": "sourcekit-lsp",
                        "args": [],
                        "extensions": [".swift"],
                        "languageIds": {".swift": "swift"},
                        "rootMarkers": ["buildServer.json", "Package.swift", ".git"],
                        "requestTimeoutSeconds": 60,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    mcp, manager = create_server(cfg_path)
    try:
        syms = await _call_tool_json(mcp, "lsp_document_symbols", {"file_path": str(swift_file)})
        assert syms["server"] == "swift"
        names = {s["name"] for s in syms["symbols"]}
        assert any("greet" in n for n in names)
    finally:
        await manager.shutdown_all()


async def test_mcp_stdio_handshake_and_tools() -> None:
    env = os.environ.copy()
    env["MCP_LSP_CONFIG"] = str(GLOBAL_MCP_LSP_CONFIG)
    params = StdioServerParameters(
        command="uv",
        args=["--directory", str(PROJECT_ROOT), "run", "mcp-lsp"],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools_res = await session.list_tools()
            tool_names = {t.name for t in tools_res.tools}
            expected = {
                "lsp_status",
                "lsp_diagnostics",
                "lsp_definition",
                "lsp_references",
                "lsp_hover",
                "lsp_document_symbols",
                "lsp_workspace_symbols",
                "lsp_rename",
                "lsp_restart",
            }
            assert expected.issubset(tool_names)

            status_res = await session.call_tool("lsp_status", {})
            payload = json.loads(status_res.content[0].text)
            by_id = {s["id"]: s for s in payload["configured_servers"]}
            assert by_id["python"]["available"] is True
            assert by_id["kotlin"]["available"] is True
            assert by_id["c_cpp"]["available"] is True
            assert by_id["swift"]["available"] is True
