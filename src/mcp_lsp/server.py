"""MCPServer stdio server exposing LSP intelligence tools."""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from mcp_lsp.config import load_config
from mcp_lsp.manager import LspManager
from mcp_lsp.utf16 import get_line_preview, lsp_to_position, path_to_uri, position_to_lsp, uri_to_path
from mcp_lsp.workspace_edit import process_workspace_edit

SEVERITY_NAMES = {
    1: "error",
    2: "warning",
    3: "information",
    4: "hint",
}

SYMBOL_KIND_NAMES = {
    1: "File",
    2: "Module",
    3: "Namespace",
    4: "Package",
    5: "Class",
    6: "Method",
    7: "Property",
    8: "Field",
    9: "Constructor",
    10: "Enum",
    11: "Interface",
    12: "Function",
    13: "Variable",
    14: "Constant",
    15: "String",
    16: "Number",
    17: "Boolean",
    18: "Array",
    19: "Object",
    20: "Key",
    21: "Null",
    22: "EnumMember",
    23: "Struct",
    24: "Event",
    25: "Operator",
    26: "TypeParameter",
}


def _read_text_cached(path: Path, cache: dict[Path, str]) -> str:
    if path not in cache:
        try:
            cache[path] = path.read_text(encoding="utf-8")
        except OSError:
            cache[path] = ""
    return cache[path]


def _format_location(
    uri: str,
    lsp_range: dict[str, Any],
    content_cache: dict[Path, str],
) -> dict[str, Any]:
    path = uri_to_path(uri)
    content = _read_text_cached(path, content_cache)
    start_line, start_col = lsp_to_position(content, lsp_range["start"])
    end_line, end_col = lsp_to_position(content, lsp_range["end"])
    return {
        "path": str(path),
        "line": start_line,
        "column": start_col,
        "end_line": end_line,
        "end_column": end_col,
        "preview": get_line_preview(content, start_line),
    }


def _format_diagnostic(diag: dict[str, Any], content: str) -> dict[str, Any]:
    lsp_range = diag.get("range", {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}})
    start_line, start_col = lsp_to_position(content, lsp_range["start"])
    end_line, end_col = lsp_to_position(content, lsp_range["end"])
    severity_num = diag.get("severity")
    entry: dict[str, Any] = {
        "severity": SEVERITY_NAMES.get(severity_num, str(severity_num) if severity_num is not None else "unknown"),
        "line": start_line,
        "column": start_col,
        "end_line": end_line,
        "end_column": end_col,
        "message": str(diag.get("message", "")),
    }
    if diag.get("code") is not None:
        entry["code"] = diag["code"]
    if diag.get("source") is not None:
        entry["source"] = diag["source"]
    return entry


def _flatten_document_symbols(
    items: list[dict[str, Any]],
    content: str,
    container: str | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get("name", ""))
        kind_num = item.get("kind")
        kind = SYMBOL_KIND_NAMES.get(kind_num, str(kind_num))
        if "range" in item and "selectionRange" in item:
            # DocumentSymbol (hierarchical)
            sel = item["selectionRange"]
            full = item["range"]
            line, col = lsp_to_position(content, sel["start"])
            end_line, _ = lsp_to_position(content, full["end"])
            entry: dict[str, Any] = {
                "name": name,
                "kind": kind,
                "line": line,
                "column": col,
                "end_line": end_line,
            }
            detail = item.get("detail")
            if detail:
                entry["detail"] = detail
            if container:
                entry["container"] = container
            result.append(entry)
            children = item.get("children")
            if isinstance(children, list) and children:
                result.extend(_flatten_document_symbols(children, content, container=name))
        elif "location" in item:
            # SymbolInformation (flat)
            loc = item["location"]
            loc_range = loc.get("range", {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}})
            line, col = lsp_to_position(content, loc_range["start"])
            end_line, _ = lsp_to_position(content, loc_range["end"])
            entry = {
                "name": name,
                "kind": kind,
                "line": line,
                "column": col,
                "end_line": end_line,
            }
            cont = item.get("containerName") or container
            if cont:
                entry["container"] = cont
            result.append(entry)
    return result


def _extract_hover_text(contents: Any) -> str:
    if contents is None:
        return ""
    if isinstance(contents, str):
        return contents
    if isinstance(contents, dict):
        if "value" in contents:
            return str(contents["value"])
        return str(contents)
    if isinstance(contents, list):
        parts = [_extract_hover_text(part) for part in contents]
        return "\n\n".join(p for p in parts if p)
    return str(contents)


def create_server(config_path: str | Path | None = None) -> tuple[MCPServer, LspManager]:
    """Create the MCPServer instance and backing LspManager."""
    app_config = load_config(config_path)
    manager = LspManager(app_config)

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await manager.shutdown_all()

    mcp = MCPServer("mcp-lsp", lifespan=lifespan)

    @mcp.tool()
    async def lsp_status() -> dict[str, Any]:
        """Show configured LSP servers (with PATH availability) and currently running instances."""
        return manager.status()

    @mcp.tool()
    async def lsp_diagnostics(file_path: str, wait_seconds: float | None = None) -> dict[str, Any]:
        """Get compiler/type-checker diagnostics for a file.

        Args:
            file_path: Absolute path to the source file.
            wait_seconds: Optional max time to wait for push diagnostics (defaults to config setting).
        """
        client, resolved = await manager.get_client_for_file(file_path)
        content = await client.ensure_synced(resolved)
        uri = path_to_uri(resolved)
        timeout = app_config.diagnostics_wait_seconds if wait_seconds is None else float(wait_seconds)

        use_pull, push_diags = await client.wait_for_diagnostics_or_pull_registration(uri, timeout=timeout)
        raw_diags: list[dict[str, Any]] | None = None
        if use_pull:
            try:
                pulled = await client.request(
                    "textDocument/diagnostic",
                    {"textDocument": {"uri": uri}},
                )
                if isinstance(pulled, dict) and pulled.get("kind") == "full":
                    raw_diags = list(pulled.get("items", []) or [])
            except Exception:
                raw_diags = None

        if raw_diags is None:
            raw_diags = push_diags if push_diags else await client.wait_for_diagnostics(uri, timeout=timeout)

        formatted = [_format_diagnostic(d, content) for d in raw_diags]
        return {
            "path": str(resolved),
            "server": client.config.id,
            "workspace_root": str(client.workspace_root),
            "count": len(formatted),
            "diagnostics": formatted,
        }

    @mcp.tool()
    async def lsp_definition(file_path: str, line: int, column: int) -> dict[str, Any]:
        """Find definition location(s) for the symbol at a 1-indexed position.

        Args:
            file_path: Absolute path to the source file.
            line: 1-indexed line number.
            column: 1-indexed character column number.
        """
        client, resolved = await manager.get_client_for_file(file_path)
        content = await client.ensure_synced(resolved)
        pos = position_to_lsp(content, line, column)
        result = await client.request(
            "textDocument/definition",
            {
                "textDocument": {"uri": path_to_uri(resolved)},
                "position": pos,
            },
        )

        content_cache: dict[Path, str] = {resolved: content}
        locations: list[dict[str, Any]] = []
        if isinstance(result, dict):
            if "targetUri" in result:
                target_range = result.get("targetSelectionRange") or result["targetRange"]
                locations.append(_format_location(str(result["targetUri"]), target_range, content_cache))
            elif "uri" in result:
                locations.append(_format_location(str(result["uri"]), result["range"], content_cache))
        elif isinstance(result, list):
            for item in result:
                if not isinstance(item, dict):
                    continue
                if "targetUri" in item:
                    target_range = item.get("targetSelectionRange") or item["targetRange"]
                    locations.append(_format_location(str(item["targetUri"]), target_range, content_cache))
                elif "uri" in item:
                    locations.append(_format_location(str(item["uri"]), item["range"], content_cache))

        return {
            "server": client.config.id,
            "count": len(locations),
            "definitions": locations,
        }

    @mcp.tool()
    async def lsp_references(
        file_path: str,
        line: int,
        column: int,
        include_declaration: bool = True,
        max_results: int = 100,
    ) -> dict[str, Any]:
        """Find all references to the symbol at a 1-indexed position.

        Args:
            file_path: Absolute path to the source file.
            line: 1-indexed line number.
            column: 1-indexed character column number.
            include_declaration: Whether to include the symbol's declaration in results.
            max_results: Maximum number of reference locations to return.
        """
        client, resolved = await manager.get_client_for_file(file_path)
        content = await client.ensure_synced(resolved)
        pos = position_to_lsp(content, line, column)
        result = await client.request(
            "textDocument/references",
            {
                "textDocument": {"uri": path_to_uri(resolved)},
                "position": pos,
                "context": {"includeDeclaration": include_declaration},
            },
        )

        items = result if isinstance(result, list) else []
        total = len(items)
        content_cache: dict[Path, str] = {resolved: content}
        formatted = [
            _format_location(str(item["uri"]), item["range"], content_cache)
            for item in items[:max(0, max_results)]
            if isinstance(item, dict) and "uri" in item and "range" in item
        ]
        return {
            "server": client.config.id,
            "total_count": total,
            "returned_count": len(formatted),
            "truncated": total > len(formatted),
            "references": formatted,
        }

    @mcp.tool()
    async def lsp_hover(file_path: str, line: int, column: int) -> dict[str, Any]:
        """Get type signature and documentation hover info at a 1-indexed position.

        Args:
            file_path: Absolute path to the source file.
            line: 1-indexed line number.
            column: 1-indexed character column number.
        """
        client, resolved = await manager.get_client_for_file(file_path)
        content = await client.ensure_synced(resolved)
        pos = position_to_lsp(content, line, column)
        result = await client.request(
            "textDocument/hover",
            {
                "textDocument": {"uri": path_to_uri(resolved)},
                "position": pos,
            },
        )
        if not isinstance(result, dict):
            return {"server": client.config.id, "contents": ""}

        response: dict[str, Any] = {
            "server": client.config.id,
            "contents": _extract_hover_text(result.get("contents")),
        }
        if isinstance(result.get("range"), dict):
            s_line, s_col = lsp_to_position(content, result["range"]["start"])
            e_line, e_col = lsp_to_position(content, result["range"]["end"])
            response["range"] = {
                "line": s_line,
                "column": s_col,
                "end_line": e_line,
                "end_column": e_col,
            }
        return response

    @mcp.tool()
    async def lsp_document_symbols(file_path: str) -> dict[str, Any]:
        """List all symbols (classes, functions, methods, fields) defined in a file.

        Args:
            file_path: Absolute path to the source file.
        """
        client, resolved = await manager.get_client_for_file(file_path)
        content = await client.ensure_synced(resolved)
        result = await client.request(
            "textDocument/documentSymbol",
            {"textDocument": {"uri": path_to_uri(resolved)}},
        )
        raw_items = result if isinstance(result, list) else []
        symbols = _flatten_document_symbols(raw_items, content)
        return {
            "path": str(resolved),
            "server": client.config.id,
            "count": len(symbols),
            "symbols": symbols,
        }

    @mcp.tool()
    async def lsp_workspace_symbols(
        path: str,
        query: str,
        language: str | None = None,
        max_results: int = 50,
    ) -> dict[str, Any]:
        """Search symbols across a workspace matching `query`.

        Args:
            path: Absolute path to a file or directory inside the workspace.
            query: Symbol search query string.
            language: Optional configured server id (e.g. 'python', 'kotlin', 'c_cpp').
            max_results: Maximum number of matching symbols to return.
        """
        client = await manager.get_client_for_workspace(path, language=language)
        result = await client.request("workspace/symbol", {"query": query})
        raw_items = result if isinstance(result, list) else []
        total = len(raw_items)
        content_cache: dict[Path, str] = {}
        symbols: list[dict[str, Any]] = []
        for item in raw_items[:max(0, max_results)]:
            if not isinstance(item, dict):
                continue
            loc = item.get("location")
            if not isinstance(loc, dict) or "uri" not in loc:
                continue
            loc_range = loc.get("range", {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}})
            formatted_loc = _format_location(str(loc["uri"]), loc_range, content_cache)
            kind_num = item.get("kind")
            entry: dict[str, Any] = {
                "name": str(item.get("name", "")),
                "kind": SYMBOL_KIND_NAMES.get(kind_num, str(kind_num)),
                **formatted_loc,
            }
            if item.get("containerName"):
                entry["container"] = item["containerName"]
            symbols.append(entry)

        return {
            "server": client.config.id,
            "workspace_root": str(client.workspace_root),
            "total_count": total,
            "returned_count": len(symbols),
            "truncated": total > len(symbols),
            "symbols": symbols,
        }

    @mcp.tool()
    async def lsp_rename(
        file_path: str,
        line: int,
        column: int,
        new_name: str,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Rename a symbol across the workspace with optional dry-run unified diff preview.

        Args:
            file_path: Absolute path to the source file.
            line: 1-indexed line number.
            column: 1-indexed character column number.
            new_name: New identifier name for the symbol.
            dry_run: If True (default), returns unified diffs without modifying files.
        """
        client, resolved = await manager.get_client_for_file(file_path)
        content = await client.ensure_synced(resolved)
        pos = position_to_lsp(content, line, column)
        doc_id = {"uri": path_to_uri(resolved)}

        rename_cap = client.capabilities.get("renameProvider")
        if isinstance(rename_cap, dict) and rename_cap.get("prepareSupport"):
            prep = await client.request(
                "textDocument/prepareRename",
                {"textDocument": doc_id, "position": pos},
            )
            if prep is None:
                return {
                    "applied": False,
                    "dry_run": dry_run,
                    "server": client.config.id,
                    "error": "Symbol at this position cannot be renamed.",
                    "files": [],
                }

        workspace_edit = await client.request(
            "textDocument/rename",
            {"textDocument": doc_id, "position": pos, "newName": new_name},
        )
        summary = process_workspace_edit(workspace_edit, dry_run=dry_run)
        if summary.applied:
            for item in summary.files:
                await manager.resync_file_across_clients(item.path)

        payload = summary.to_dict()
        payload["server"] = client.config.id
        return payload

    @mcp.tool()
    async def lsp_restart(target: str | None = None) -> dict[str, Any]:
        """Restart running LSP server(s).

        Args:
            target: Optional server id (e.g. 'python', 'kotlin') or workspace root path.
                    If omitted, stops all running servers so they restart lazily on next request.
        """
        stopped = await manager.restart(target)
        return {"stopped": stopped, "count": len(stopped)}

    return mcp, manager


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Stdio MCP server bridging to LSP servers")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to mcp-lsp.json (overrides MCP_LSP_CONFIG and ~/.gemini/config/mcp-lsp.json)",
    )
    args = parser.parse_args(argv)
    mcp, _ = create_server(config_path=args.config)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
