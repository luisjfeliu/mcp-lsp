"""Async JSON-RPC 2.0 LSP stdio client."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_lsp.config import ServerConfig
from mcp_lsp.utf16 import path_to_uri


class LspError(RuntimeError):
    """Raised when an LSP server returns an error, times out, or exits unexpectedly."""


@dataclass(slots=True)
class OpenDocument:
    uri: str
    language_id: str
    version: int
    text: str


@dataclass(slots=True)
class DiagnosticCacheEntry:
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0
    version: int | None = None
    event: asyncio.Event = field(default_factory=asyncio.Event)


class LspClient:
    """Manages one LSP server subprocess communicating via Content-Length JSON-RPC over stdio."""

    def __init__(
        self,
        config: ServerConfig,
        workspace_root: Path,
        default_timeout: float = 30.0,
    ) -> None:
        self.config = config
        self.workspace_root = workspace_root.resolve()
        self.default_timeout = (
            config.request_timeout_seconds
            if config.request_timeout_seconds is not None
            else default_timeout
        )
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_buffer: deque[str] = deque(maxlen=100)
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._open_docs: dict[str, OpenDocument] = {}
        self._diagnostics: dict[str, DiagnosticCacheEntry] = {}
        self._server_capabilities: dict[str, Any] = {}
        self._server_info: dict[str, Any] = {}
        self._registered_methods: dict[str, str] = {}
        self._pull_diag_registered = asyncio.Event()
        self._started = False
        self._closed = False

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None and not self._closed

    @property
    def capabilities(self) -> dict[str, Any]:
        return self._server_capabilities

    @property
    def server_info(self) -> dict[str, Any]:
        return self._server_info

    @property
    def supports_pull_diagnostics(self) -> bool:
        return bool(
            self._server_capabilities.get("diagnosticProvider")
            or "textDocument/diagnostic" in self._registered_methods.values()
        )

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def recent_stderr(self) -> str:
        return "\n".join(self._stderr_buffer).strip()

    async def start(self) -> None:
        """Spawn the LSP subprocess and perform the initialize/initialized handshake."""
        if self._started:
            return

        env = os.environ.copy()
        env.update(self.config.env)

        try:
            self._process = await asyncio.create_subprocess_exec(
                self.config.command,
                *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.workspace_root),
                env=env,
            )
        except FileNotFoundError as exc:
            raise LspError(
                f"LSP executable '{self.config.command}' not found on PATH for server '{self.config.id}'"
            ) from exc

        self._reader_task = asyncio.create_task(self._read_loop(), name=f"lsp-read-{self.config.id}")
        self._stderr_task = asyncio.create_task(self._stderr_loop(), name=f"lsp-err-{self.config.id}")

        root_uri = path_to_uri(self.workspace_root)
        init_params: dict[str, Any] = {
            "processId": os.getpid(),
            "clientInfo": {"name": "mcp-lsp", "version": "0.1.0"},
            "rootPath": str(self.workspace_root),
            "rootUri": root_uri,
            "workspaceFolders": [{"uri": root_uri, "name": self.workspace_root.name}],
            "capabilities": {
                "workspace": {
                    "configuration": True,
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": [],
                    },
                    "symbol": {"dynamicRegistration": True},
                },
                "textDocument": {
                    "synchronization": {
                        "dynamicRegistration": True,
                        "willSave": False,
                        "willSaveWaitUntil": False,
                        "didSave": True,
                    },
                    "hover": {
                        "dynamicRegistration": True,
                        "contentFormat": ["markdown", "plaintext"],
                    },
                    "definition": {
                        "dynamicRegistration": True,
                        "linkSupport": True,
                    },
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                    },
                    "rename": {
                        "dynamicRegistration": True,
                        "prepareSupport": True,
                    },
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "versionSupport": True,
                    },
                    "diagnostic": {
                        "dynamicRegistration": True,
                        "relatedDocumentSupport": False,
                    },
                },
                "window": {
                    "workDoneProgress": True,
                },
            },
        }
        if self.config.initialization_options:
            init_params["initializationOptions"] = self.config.initialization_options

        try:
            result = await self.request("initialize", init_params, timeout=self.default_timeout)
        except Exception:
            await self.shutdown()
            raise

        if isinstance(result, dict):
            self._server_capabilities = result.get("capabilities", {}) or {}
            self._server_info = result.get("serverInfo", {}) or {}

        await self.notify("initialized", {})
        if self.config.settings:
            await self.notify("workspace/didChangeConfiguration", {"settings": self.config.settings})

        self._started = True

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._process is None or self._process.stdin is None or self._closed:
            raise LspError(f"LSP server '{self.config.id}' is not running")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        async with self._write_lock:
            self._process.stdin.write(header + body)
            await self._process.stdin.drain()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        if self._process is None or self._process.returncode is not None:
            raise LspError(self._exit_message(f"before request '{method}'"))

        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future

        message: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params

        try:
            await self._send_raw(message)
            effective_timeout = self.default_timeout if timeout is None else timeout
            return await asyncio.wait_for(future, timeout=effective_timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            stderr_tail = self.recent_stderr
            extra = f"\nRecent stderr:\n{stderr_tail}" if stderr_tail else ""
            raise LspError(
                f"LSP request '{method}' timed out after {effective_timeout}s on '{self.config.id}'{extra}"
            ) from exc
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def notify(self, method: str, params: dict[str, Any] | list[Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send_raw(message)

    async def _reply_to_server(
        self,
        msg_id: int | str,
        result: Any = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        try:
            await self._send_raw(payload)
        except Exception:
            pass

    async def _handle_server_request(self, msg_id: int | str, method: str, params: Any) -> None:
        if method == "workspace/configuration":
            items = params.get("items", []) if isinstance(params, dict) else []
            settings = self.config.settings or {}
            response = [settings for _ in items]
            await self._reply_to_server(msg_id, result=response)
            return
        if method == "workspace/workspaceFolders":
            root_uri = path_to_uri(self.workspace_root)
            await self._reply_to_server(
                msg_id,
                result=[{"uri": root_uri, "name": self.workspace_root.name}],
            )
            return
        if method == "workspace/applyEdit":
            await self._reply_to_server(msg_id, result={"applied": False, "failureReason": "Not supported"})
            return
        if method == "client/registerCapability":
            registrations = params.get("registrations", []) if isinstance(params, dict) else []
            for reg in registrations:
                if isinstance(reg, dict) and "id" in reg and "method" in reg:
                    method_name = str(reg["method"])
                    self._registered_methods[str(reg["id"])] = method_name
                    if method_name == "textDocument/diagnostic":
                        self._pull_diag_registered.set()
            await self._reply_to_server(msg_id, result=None)
            return
        if method == "client/unregisterCapability":
            unregisterations = params.get("unregisterations", []) if isinstance(params, dict) else []
            for reg in unregisterations:
                if isinstance(reg, dict) and "id" in reg:
                    self._registered_methods.pop(str(reg["id"]), None)
            await self._reply_to_server(msg_id, result=None)
            return
        if method in {
            "window/workDoneProgress/create",
            "workspace/semanticTokens/refresh",
            "workspace/inlayHint/refresh",
            "workspace/codeLens/refresh",
            "workspace/diagnostic/refresh",
        }:
            await self._reply_to_server(msg_id, result=None)
            return
        # Default safe response so servers never deadlock waiting for client replies.
        await self._reply_to_server(msg_id, result=None)

    def _handle_notification(self, method: str, params: Any) -> None:
        if method == "textDocument/publishDiagnostics" and isinstance(params, dict):
            uri = params.get("uri")
            if isinstance(uri, str):
                entry = self._diagnostics.setdefault(uri, DiagnosticCacheEntry())
                entry.diagnostics = list(params.get("diagnostics", []) or [])
                entry.updated_at = time.monotonic()
                entry.version = params.get("version")
                entry.event.set()
        elif method == "window/logMessage" and isinstance(params, dict):
            msg = str(params.get("message", "")).strip()
            if msg:
                self._stderr_buffer.append(f"[logMessage] {msg}")

    async def _read_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        stdout = self._process.stdout
        try:
            while True:
                content_length: int | None = None
                while True:
                    line = await stdout.readline()
                    if not line:
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    decoded = line.decode("ascii", errors="ignore").strip()
                    if decoded.lower().startswith("content-length:"):
                        val = decoded.split(":", 1)[1].strip()
                        content_length = int(val)

                if content_length is None:
                    continue

                body = await stdout.readexactly(content_length)
                try:
                    message = json.loads(body.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    print(f"[mcp-lsp:{self.config.id}] Invalid JSON from server: {exc}", file=sys.stderr)
                    continue

                if not isinstance(message, dict):
                    continue

                if "method" in message and "id" in message:
                    asyncio.create_task(
                        self._handle_server_request(
                            message["id"], str(message["method"]), message.get("params")
                        )
                    )
                elif "method" in message:
                    self._handle_notification(str(message["method"]), message.get("params"))
                elif "id" in message:
                    req_id = message["id"]
                    future = self._pending.pop(req_id, None)
                    if future is not None and not future.done():
                        if "error" in message and message["error"] is not None:
                            err = message["error"]
                            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                            code = err.get("code") if isinstance(err, dict) else None
                            prefix = f"LSP error {code}: " if code is not None else "LSP error: "
                            future.set_exception(LspError(f"{prefix}{msg}"))
                        else:
                            future.set_result(message.get("result"))
        except asyncio.CancelledError:
            pass
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            self._stderr_buffer.append(f"[reader error] {exc}")
        finally:
            exit_exc = LspError(self._exit_message("unexpectedly"))
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(exit_exc)
            self._pending.clear()

    async def _stderr_loop(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        stderr = self._process.stderr
        try:
            while True:
                line = await stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_buffer.append(text)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    def _exit_message(self, context: str) -> str:
        code = self._process.returncode if self._process is not None else None
        tail = self.recent_stderr
        extra = f"\nRecent stderr:\n{tail}" if tail else ""
        return f"LSP server '{self.config.id}' exited (code={code}) {context}{extra}"

    async def ensure_synced(self, path: Path) -> str:
        """Open or update a document on the LSP server to match current disk content."""
        resolved = path.expanduser().resolve()
        uri = path_to_uri(resolved)
        text = resolved.read_text(encoding="utf-8")
        language_id = self.config.language_id_for(resolved)

        existing = self._open_docs.get(uri)
        if existing is None:
            doc = OpenDocument(uri=uri, language_id=language_id, version=1, text=text)
            self._open_docs[uri] = doc
            # Reset diagnostic event so callers can wait for the first publish.
            entry = self._diagnostics.setdefault(uri, DiagnosticCacheEntry())
            entry.event.clear()
            await self.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": language_id,
                        "version": doc.version,
                        "text": text,
                    }
                },
            )
            return text

        if existing.text != text:
            existing.version += 1
            existing.text = text
            entry = self._diagnostics.setdefault(uri, DiagnosticCacheEntry())
            entry.event.clear()
            await self.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": existing.version},
                    "contentChanges": [{"text": text}],
                },
            )
            await self.notify(
                "textDocument/didSave",
                {
                    "textDocument": {"uri": uri},
                    "text": text,
                },
            )
        return text

    async def resync_if_open(self, path: Path) -> None:
        """If `path` is already open in this client, push its latest disk content."""
        resolved = path.expanduser().resolve()
        uri = path_to_uri(resolved)
        if uri in self._open_docs and resolved.exists():
            await self.ensure_synced(resolved)

    def get_cached_diagnostics(self, uri: str) -> list[dict[str, Any]]:
        entry = self._diagnostics.get(uri)
        return list(entry.diagnostics) if entry is not None else []

    async def wait_for_diagnostics(self, uri: str, timeout: float) -> list[dict[str, Any]]:
        entry = self._diagnostics.setdefault(uri, DiagnosticCacheEntry())
        if entry.event.is_set():
            return list(entry.diagnostics)
        try:
            await asyncio.wait_for(entry.event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return list(entry.diagnostics)

    async def wait_for_diagnostics_or_pull_registration(
        self,
        uri: str,
        timeout: float,
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Wait for either push diagnostics or dynamic textDocument/diagnostic registration."""
        if self.supports_pull_diagnostics:
            return True, []
        entry = self._diagnostics.setdefault(uri, DiagnosticCacheEntry())
        if entry.event.is_set():
            return False, list(entry.diagnostics)

        push_task = asyncio.create_task(entry.event.wait())
        pull_task = asyncio.create_task(self._pull_diag_registered.wait())
        try:
            _done, pending = await asyncio.wait(
                {push_task, pull_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception:
            for task in (push_task, pull_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(push_task, pull_task, return_exceptions=True)
            raise

        return self.supports_pull_diagnostics, list(entry.diagnostics)

    async def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True

        proc = self._process
        if proc is not None and proc.returncode is None:
            try:
                req_id = self._next_id
                self._next_id += 1
                loop = asyncio.get_running_loop()
                future: asyncio.Future[Any] = loop.create_future()
                self._pending[req_id] = future
                body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "shutdown"}).encode("utf-8")
                header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                if proc.stdin is not None:
                    proc.stdin.write(header + body)
                    await proc.stdin.drain()
                await asyncio.wait_for(future, timeout=2.0)
            except Exception:
                pass

            try:
                if proc.stdin is not None:
                    body = json.dumps({"jsonrpc": "2.0", "method": "exit"}).encode("utf-8")
                    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    proc.stdin.write(header + body)
                    await proc.stdin.drain()
            except Exception:
                pass

            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass

        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
