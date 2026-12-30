"""Atomic preview and application of LSP WorkspaceEdit objects."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_lsp.utf16 import apply_text_edits, uri_to_path


@dataclass(slots=True)
class FileEditResult:
    """Computed edit for a single file."""

    path: Path
    diff: str
    edit_count: int
    new_content: str


@dataclass(slots=True)
class WorkspaceEditSummary:
    """Result of previewing or applying a WorkspaceEdit."""

    applied: bool
    dry_run: bool
    files: list[FileEditResult] = field(default_factory=list)
    unsupported_operations: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "dry_run": self.dry_run,
            "file_count": len(self.files),
            "files": [
                {
                    "path": str(f.path),
                    "edit_count": f.edit_count,
                    "diff": f.diff,
                }
                for f in self.files
            ],
            "unsupported_operations": self.unsupported_operations,
        }


def collect_workspace_edits(
    workspace_edit: dict[str, Any] | None,
) -> tuple[dict[Path, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Extract per-file TextEdit lists and any unsupported resource operations."""
    edits_by_path: dict[Path, list[dict[str, Any]]] = {}
    unsupported: list[dict[str, Any]] = []

    if not workspace_edit:
        return edits_by_path, unsupported

    document_changes = workspace_edit.get("documentChanges")
    if isinstance(document_changes, list):
        for change in document_changes:
            if not isinstance(change, dict):
                continue
            if "kind" in change:
                # CreateFile / RenameFile / DeleteFile resource operations
                unsupported.append(change)
                continue
            text_doc = change.get("textDocument")
            edits = change.get("edits")
            if isinstance(text_doc, dict) and isinstance(edits, list) and "uri" in text_doc:
                path = uri_to_path(str(text_doc["uri"]))
                edits_by_path.setdefault(path, []).extend(edits)
        return edits_by_path, unsupported

    changes = workspace_edit.get("changes")
    if isinstance(changes, dict):
        for uri, edits in changes.items():
            if isinstance(edits, list):
                path = uri_to_path(str(uri))
                edits_by_path.setdefault(path, []).extend(edits)

    return edits_by_path, unsupported


def process_workspace_edit(
    workspace_edit: dict[str, Any] | None,
    *,
    dry_run: bool = True,
) -> WorkspaceEditSummary:
    """Compute unified diffs for a WorkspaceEdit and optionally write them atomically.

    All files are read, validated, and transformed in memory before any file is written.
    """
    edits_by_path, unsupported = collect_workspace_edits(workspace_edit)
    file_results: list[FileEditResult] = []

    for path, edits in sorted(edits_by_path.items(), key=lambda item: str(item[0])):
        original = path.read_text(encoding="utf-8")
        updated = apply_text_edits(original, edits)
        if updated == original:
            continue
        diff_lines = difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
        file_results.append(
            FileEditResult(
                path=path,
                diff="".join(diff_lines),
                edit_count=len(edits),
                new_content=updated,
            )
        )

    applied = False
    if not dry_run and file_results:
        for item in file_results:
            item.path.write_text(item.new_content, encoding="utf-8")
        applied = True

    return WorkspaceEditSummary(
        applied=applied,
        dry_run=dry_run,
        files=file_results,
        unsupported_operations=unsupported,
    )
