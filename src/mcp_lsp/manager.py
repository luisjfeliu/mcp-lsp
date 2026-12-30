"""Lifecycle manager for lazy per-(language, workspace_root) LSP clients."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any

from mcp_lsp.client import LspClient, LspError
from mcp_lsp.config import AppConfig, ServerConfig, find_workspace_root


class LspManager:
    """Spawns, caches, restarts, and shuts down LspClient instances on demand."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._clients: dict[tuple[str, Path], LspClient] = {}
        self._locks: dict[tuple[str, Path], asyncio.Lock] = {}

    def _get_lock(self, key: tuple[str, Path]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def get_client_for_file(self, file_path: str) -> tuple[LspClient, Path]:
        """Resolve server config and workspace root for `file_path`, starting the LSP if needed."""
        path = Path(file_path).expanduser()
        if not path.is_absolute():
            raise ValueError(f"file_path must be an absolute path: {file_path}")
        resolved = path.resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"File not found: {resolved}")
        if not resolved.is_file():
            raise ValueError(f"Path is not a file: {resolved}")

        server_cfg = self.config.find_server_for_file(resolved)
        if server_cfg is None:
            supported = sorted({ext for s in self.config.servers for ext in s.normalized_extensions()})
            raise ValueError(
                f"No LSP server configured for extension '{resolved.suffix}'. "
                f"Supported extensions: {supported}"
            )

        root = find_workspace_root(resolved, server_cfg.root_markers)
        client = await self._get_or_start(server_cfg, root)
        return client, resolved

    async def get_client_for_workspace(
        self,
        path_str: str,
        language: str | None = None,
    ) -> LspClient:
        """Resolve an LSP client for workspace-wide queries such as workspace/symbol."""
        path = Path(path_str).expanduser()
        if not path.is_absolute():
            raise ValueError(f"path must be an absolute path: {path_str}")
        resolved = path.resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Path not found: {resolved}")

        server_cfg: ServerConfig | None = None
        if language is not None:
            server_cfg = self.config.find_server_by_id(language)
            if server_cfg is None:
                # Also allow matching by file extension / language id
                ext_probe = language.lower() if language.startswith(".") else f".{language.lower()}"
                for s in self.config.servers:
                    if ext_probe in s.normalized_extensions() or language.lower() in s.language_ids.values():
                        server_cfg = s
                        break
            if server_cfg is None:
                available = [s.id for s in self.config.servers]
                raise ValueError(f"Unknown language server '{language}'. Available: {available}")
        elif resolved.is_file():
            server_cfg = self.config.find_server_for_file(resolved)
        else:
            # Prefer an already-running client matching this workspace directory
            for (sid, root), client in self._clients.items():
                if client.is_running and (resolved == root or root in resolved.parents):
                    return client
            # Otherwise detect by marker files in the directory
            for s in self.config.servers:
                if any((resolved / marker).exists() for marker in s.root_markers if marker != ".git"):
                    server_cfg = s
                    break

        if server_cfg is None:
            available = [s.id for s in self.config.servers]
            raise ValueError(
                f"Could not determine language server for '{resolved}'. "
                f"Pass language=<server_id> from {available}."
            )

        root = find_workspace_root(resolved, server_cfg.root_markers)
        return await self._get_or_start(server_cfg, root)

    async def _get_or_start(self, server_cfg: ServerConfig, root: Path) -> LspClient:
        key = (server_cfg.id, root)
        lock = self._get_lock(key)
        async with lock:
            existing = self._clients.get(key)
            if existing is not None and existing.is_running:
                return existing
            if existing is not None:
                await existing.shutdown()
                self._clients.pop(key, None)

            client = LspClient(
                config=server_cfg,
                workspace_root=root,
                default_timeout=self.config.request_timeout_seconds,
            )
            await client.start()
            self._clients[key] = client
            return client

    async def resync_file_across_clients(self, path: Path) -> None:
        """Notify any running client that already has `path` open about updated content."""
        for client in list(self._clients.values()):
            if client.is_running:
                try:
                    await client.resync_if_open(path)
                except LspError:
                    pass

    async def restart(self, target: str | None = None) -> list[str]:
        """Shut down matching (or all) running LSP clients so they restart cleanly on next use."""
        stopped: list[str] = []
        keys_to_stop: list[tuple[str, Path]] = []
        for key in list(self._clients.keys()):
            server_id, root = key
            if target is None or target == server_id or target == str(root):
                keys_to_stop.append(key)

        for key in keys_to_stop:
            client = self._clients.pop(key, None)
            if client is not None:
                await client.shutdown()
                stopped.append(f"{key[0]}@{key[1]}")
        return stopped

    async def shutdown_all(self) -> None:
        """Gracefully terminate all managed LSP subprocesses."""
        clients = list(self._clients.values())
        self._clients.clear()
        if clients:
            await asyncio.gather(*(c.shutdown() for c in clients), return_exceptions=True)

    def status(self) -> dict[str, Any]:
        configured: list[dict[str, Any]] = []
        for s in self.config.servers:
            resolved_cmd = shutil.which(s.command)
            configured.append(
                {
                    "id": s.id,
                    "command": s.command,
                    "args": s.args,
                    "resolved_path": resolved_cmd,
                    "available": resolved_cmd is not None,
                    "extensions": s.normalized_extensions(),
                    "root_markers": s.root_markers,
                    "request_timeout_seconds": (
                        s.request_timeout_seconds
                        if s.request_timeout_seconds is not None
                        else self.config.request_timeout_seconds
                    ),
                }
            )

        running: list[dict[str, Any]] = []
        for (server_id, root), client in sorted(self._clients.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            running.append(
                {
                    "id": server_id,
                    "workspace_root": str(root),
                    "running": client.is_running,
                    "pid": client.pid,
                    "server_info": client.server_info,
                }
            )

        return {
            "config_path": str(self.config.config_path) if self.config.config_path else None,
            "configured_servers": configured,
            "running_instances": running,
        }
