# mcp-lsp

A lightweight Python stdio [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server that bridges AI coding agents to [Language Server Protocol (LSP)](https://microsoft.github.io/language-server-protocol/) servers for compiler-accurate diagnostics, go-to-definition, references, hover types, symbol search, and safe dry-run symbol renames.

## Features

- **Zero extra MCP middleware:** Uses the official `mcp` Python SDK (`MCPServer`, v2+) talking directly over stdio JSON-RPC to your local LSP servers.
- **Lazy per-(language, workspace root) lifecycle:** Spawns LSP subprocesses on demand and caches them across queries, prioritizing repo-level root markers (e.g., `settings.gradle.kts` over nested `build.gradle.kts` for Kotlin Multiplatform projects).
- **Safe renames with diff previews:** `lsp_rename` defaults to `dry_run=true`, validates all edits in memory before writing anything to disk, and returns unified diffs.
- **Accurate UTF-16 & URI handling:** Converts between 1-indexed `(line, column)` positions and 0-indexed LSP UTF-16 positions cleanly (including non-BMP characters).
- **Push & pull diagnostics:** Supports `textDocument/diagnostic` when advertised and falls back to waiting for `textDocument/publishDiagnostics`.

## Prerequisites

- Python `>=3.10` and [`uv`](https://docs.astral.sh/uv/)
- Language servers installed on your `PATH`, for example:
  - **Python:** `brew install pyright` (`pyright-langserver --stdio`)
  - **Kotlin / KMP:** `brew install --cask kotlin-lsp` (`kotlin-lsp --stdio`)
  - **C / C++:** `clangd` (ships with Xcode Command Line Tools on macOS)
  - **Swift (optional):** `sourcekit-lsp` (ships with Xcode on macOS)

## Installation

```bash
git clone https://github.com/luisjfeliu/mcp-lsp.git
cd mcp-lsp
uv sync
```

## Configuration

`mcp-lsp` reads its configuration from:
1. `--config <path>` CLI argument, or
2. `MCP_LSP_CONFIG` environment variable, or
3. `~/.gemini/config/mcp-lsp.json` (default).

If none of these exist, it falls back to built-in defaults for `python` (`pyright-langserver`), `kotlin` (`kotlin-lsp`), and `c_cpp` (`clangd`).

Example `mcp-lsp.json`:

```json
{
  "requestTimeoutSeconds": 30,
  "diagnosticsWaitSeconds": 3,
  "servers": {
    "python": {
      "command": "pyright-langserver",
      "args": ["--stdio"],
      "extensions": [".py", ".pyi"],
      "languageIds": { ".py": "python", ".pyi": "python" },
      "rootMarkers": ["pyproject.toml", "pyrightconfig.json", "setup.py", "setup.cfg", "requirements.txt", ".git"],
      "requestTimeoutSeconds": 30
    },
    "kotlin": {
      "command": "kotlin-lsp",
      "args": ["--stdio"],
      "extensions": [".kt", ".kts"],
      "languageIds": { ".kt": "kotlin", ".kts": "kotlin" },
      "rootMarkers": ["settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle", ".git"],
      "requestTimeoutSeconds": 120
    },
    "c_cpp": {
      "command": "clangd",
      "args": ["--background-index"],
      "extensions": [".c", ".h", ".cpp", ".hpp", ".cc", ".hh", ".cxx", ".hxx"],
      "languageIds": {
        ".c": "c",
        ".h": "c",
        ".cpp": "cpp",
        ".hpp": "cpp",
        ".cc": "cpp",
        ".hh": "cpp",
        ".cxx": "cpp",
        ".hxx": "cpp"
      },
      "rootMarkers": ["compile_commands.json", "compile_flags.txt", ".clangd", "CMakeLists.txt", "Makefile", ".git"],
      "requestTimeoutSeconds": 30
    },
    "swift": {
      "command": "sourcekit-lsp",
      "args": [],
      "extensions": [".swift"],
      "languageIds": { ".swift": "swift" },
      "rootMarkers": ["buildServer.json", "Package.swift", ".git"],
      "requestTimeoutSeconds": 60
    }
  }
}
```

> **Tip for Xcode / KMP iOS projects:** `sourcekit-lsp` indexes SwiftPM packages (`Package.swift`) out of the box. For `.xcodeproj` / `.xcworkspace` iOS targets in KMP repos, generate a `buildServer.json` (for example with `brew install xcode-build-server` and `xcode-build-server config -project ...`) so `sourcekit-lsp` resolves Xcode build settings and Kotlin/Native XCFrameworks.

### Registering with an MCP Client

Add the following entry to your MCP client config (for example `~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "mcp-lsp": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/mcp-lsp",
        "run",
        "mcp-lsp"
      ],
      "env": {
        "MCP_LSP_CONFIG": "/path/to/mcp-lsp.json"
      },
      "disabled": false
    }
  }
}
```

## Exposed MCP Tools

All positions use **absolute file paths** and **1-indexed** `line` and `column` numbers.

| Tool | Description |
| --- | --- |
| `lsp_status` | Show configured servers (with `PATH` availability) and running instances |
| `lsp_diagnostics` | Fetch compiler/type-checker diagnostics for a file |
| `lsp_definition` | Jump to definition location(s) with target line preview |
| `lsp_references` | Find all references across the workspace (configurable limit) |
| `lsp_hover` | Get type signature and documentation at a position |
| `lsp_document_symbols` | List flattened symbols (classes, functions, methods, fields) in a file |
| `lsp_workspace_symbols` | Search symbols across a workspace |
| `lsp_rename` | Rename a symbol with `dry_run=true` unified diff preview by default |
| `lsp_restart` | Restart a specific or all running LSP servers |

## Running Tests

```bash
uv run pytest -v
```

## License

MIT
