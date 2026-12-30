"""Configuration loading and workspace root discovery for mcp-lsp."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".gemini" / "config" / "mcp-lsp.json"


@dataclass(slots=True)
class ServerConfig:
    """Configuration for a single LSP server."""

    id: str
    command: str
    args: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)
    language_ids: dict[str, str] = field(default_factory=dict)
    root_markers: list[str] = field(default_factory=list)
    initialization_options: dict[str, Any] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    request_timeout_seconds: float | None = None

    def normalized_extensions(self) -> list[str]:
        return [ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in self.extensions]

    def language_id_for(self, path: Path) -> str:
        ext = path.suffix.lower()
        if ext in self.language_ids:
            return self.language_ids[ext]
        ext_no_dot = ext.lstrip(".")
        if ext_no_dot in self.language_ids:
            return self.language_ids[ext_no_dot]
        if len(self.language_ids) == 1:
            return next(iter(self.language_ids.values()))
        # Sensible defaults based on extension
        defaults = {
            ".py": "python",
            ".pyi": "python",
            ".kt": "kotlin",
            ".kts": "kotlin",
            ".c": "c",
            ".h": "c",
            ".cpp": "cpp",
            ".hpp": "cpp",
            ".cc": "cpp",
            ".hh": "cpp",
            ".cxx": "cpp",
            ".hxx": "cpp",
            ".swift": "swift",
        }
        return defaults.get(ext, self.id)


@dataclass(slots=True)
class AppConfig:
    """Top-level configuration for mcp-lsp."""

    request_timeout_seconds: float = 30.0
    diagnostics_wait_seconds: float = 3.0
    servers: list[ServerConfig] = field(default_factory=list)
    config_path: Path | None = None

    def find_server_for_file(self, path: Path) -> ServerConfig | None:
        ext = path.suffix.lower()
        for server in self.servers:
            if ext in server.normalized_extensions():
                return server
        return None

    def find_server_by_id(self, server_id: str) -> ServerConfig | None:
        for server in self.servers:
            if server.id == server_id:
                return server
        return None


def default_servers() -> list[ServerConfig]:
    """Built-in fallback server definitions used when no config file exists."""
    return [
        ServerConfig(
            id="python",
            command="pyright-langserver",
            args=["--stdio"],
            extensions=[".py", ".pyi"],
            language_ids={".py": "python", ".pyi": "python"},
            root_markers=["pyproject.toml", "pyrightconfig.json", "setup.py", "setup.cfg", "requirements.txt", ".git"],
            request_timeout_seconds=30.0,
        ),
        ServerConfig(
            id="kotlin",
            command="kotlin-lsp",
            args=["--stdio"],
            extensions=[".kt", ".kts"],
            language_ids={".kt": "kotlin", ".kts": "kotlin"},
            root_markers=["settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle", ".git"],
            request_timeout_seconds=120.0,
        ),
        ServerConfig(
            id="c_cpp",
            command="clangd",
            args=["--background-index"],
            extensions=[".c", ".h", ".cpp", ".hpp", ".cc", ".hh", ".cxx", ".hxx"],
            language_ids={
                ".c": "c",
                ".h": "c",
                ".cpp": "cpp",
                ".hpp": "cpp",
                ".cc": "cpp",
                ".hh": "cpp",
                ".cxx": "cpp",
                ".hxx": "cpp",
            },
            root_markers=["compile_commands.json", "compile_flags.txt", ".clangd", "CMakeLists.txt", "Makefile", ".git"],
            request_timeout_seconds=30.0,
        ),
        ServerConfig(
            id="swift",
            command="sourcekit-lsp",
            args=[],
            extensions=[".swift"],
            language_ids={".swift": "swift"},
            root_markers=["buildServer.json", "Package.swift", ".git"],
            request_timeout_seconds=60.0,
        ),
    ]


def _parse_language_ids(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        result: dict[str, str] = {}
        for k, v in raw.items():
            key = str(k).lower()
            if not key.startswith("."):
                key = f".{key}"
            result[key] = str(v)
        return result
    if isinstance(raw, list):
        return {f".{i}": str(v) for i, v in enumerate(raw)} if len(raw) > 1 else (
            {"__default__": str(raw[0])} if raw else {}
        )
    raise ValueError(f"Invalid languageIds value: {raw!r}")


def _parse_server(raw_id: str | None, data: dict[str, Any]) -> ServerConfig:
    server_id = raw_id or data.get("id")
    if not server_id or not isinstance(server_id, str):
        raise ValueError(f"Server entry missing string 'id': {data!r}")
    command = data.get("command")
    if not command or not isinstance(command, str):
        raise ValueError(f"Server '{server_id}' missing string 'command'")
    args = data.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError(f"Server '{server_id}' 'args' must be a list of strings")
    extensions = data.get("extensions", [])
    if not isinstance(extensions, list) or not all(isinstance(e, str) for e in extensions):
        raise ValueError(f"Server '{server_id}' 'extensions' must be a list of strings")
    root_markers = data.get("rootMarkers", data.get("root_markers", [".git"]))
    if not isinstance(root_markers, list) or not all(isinstance(m, str) for m in root_markers):
        raise ValueError(f"Server '{server_id}' 'rootMarkers' must be a list of strings")
    raw_lang_ids = data.get("languageIds", data.get("language_ids"))
    language_ids = _parse_language_ids(raw_lang_ids)
    # If single string languageIds was passed as a 1-item list, bind to all extensions
    if "__default__" in language_ids:
        lang = language_ids["__default__"]
        language_ids = {
            (e.lower() if e.startswith(".") else f".{e.lower()}"): lang for e in extensions
        }
    timeout = data.get("requestTimeoutSeconds", data.get("request_timeout_seconds"))
    if timeout is not None:
        timeout = float(timeout)
    init_opts = data.get("initializationOptions", data.get("initialization_options", {}))
    settings = data.get("settings", {})
    env = data.get("env", {})
    if not isinstance(env, dict):
        raise ValueError(f"Server '{server_id}' 'env' must be an object")

    return ServerConfig(
        id=server_id,
        command=command,
        args=list(args),
        extensions=list(extensions),
        language_ids=language_ids,
        root_markers=list(root_markers),
        initialization_options=init_opts if isinstance(init_opts, dict) else {},
        settings=settings if isinstance(settings, dict) else {},
        env={str(k): str(v) for k, v in env.items()},
        request_timeout_seconds=timeout,
    )


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load configuration from an explicit path, MCP_LSP_CONFIG, or default path.

    If an explicit path or MCP_LSP_CONFIG is provided and missing, raises FileNotFoundError.
    If neither is set and DEFAULT_CONFIG_PATH does not exist, falls back to built-in defaults.
    """
    explicit = config_path is not None or bool(os.environ.get("MCP_LSP_CONFIG"))
    target = Path(config_path) if config_path is not None else Path(
        os.environ.get("MCP_LSP_CONFIG") or DEFAULT_CONFIG_PATH
    )
    target = target.expanduser()

    if not target.exists():
        if explicit:
            raise FileNotFoundError(f"mcp-lsp config file not found: {target}")
        return AppConfig(servers=default_servers(), config_path=None)

    raw_text = target.read_text(encoding="utf-8")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in mcp-lsp config {target}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"mcp-lsp config root must be a JSON object: {target}")

    req_timeout = float(data.get("requestTimeoutSeconds", data.get("request_timeout_seconds", 30.0)))
    diag_wait = float(data.get("diagnosticsWaitSeconds", data.get("diagnostics_wait_seconds", 3.0)))

    raw_servers = data.get("servers")
    servers: list[ServerConfig] = []
    if raw_servers is None:
        servers = default_servers()
    elif isinstance(raw_servers, dict):
        for sid, sdata in raw_servers.items():
            if not isinstance(sdata, dict):
                raise ValueError(f"Server '{sid}' config must be an object")
            servers.append(_parse_server(str(sid), sdata))
    elif isinstance(raw_servers, list):
        for item in raw_servers:
            if not isinstance(item, dict):
                raise ValueError(f"Each entry in 'servers' must be an object: {item!r}")
            servers.append(_parse_server(None, item))
    else:
        raise ValueError("'servers' must be an object or array")

    return AppConfig(
        request_timeout_seconds=req_timeout,
        diagnostics_wait_seconds=diag_wait,
        servers=servers,
        config_path=target.resolve(),
    )


def find_workspace_root(file_path: Path, root_markers: list[str]) -> Path:
    """Resolve workspace root for a file, prioritizing markers in order.

    For each marker in `root_markers`, walks ancestors from `start_dir` up to the
    filesystem root and returns the first ancestor containing that marker.
    This ensures e.g. a KMP root `settings.gradle.kts` wins over a nested module's
    `build.gradle.kts`, and `pyproject.toml` wins over `.git`.
    """
    resolved = file_path.expanduser().resolve()
    start_dir = resolved if resolved.is_dir() else resolved.parent
    ancestors = [start_dir, *start_dir.parents]

    for marker in root_markers:
        for ancestor in ancestors:
            if (ancestor / marker).exists():
                return ancestor

    return start_dir
