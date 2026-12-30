"""URI conversion, UTF-16 LSP column math, and single-file TextEdit application."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname


def path_to_uri(path: Path) -> str:
    """Convert a filesystem path to a normalized file:// URI."""
    return path.expanduser().resolve().as_uri()


def uri_to_path(uri: str) -> Path:
    """Convert a file:// URI to a resolved filesystem Path."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        raise ValueError(f"Unsupported URI scheme (expected 'file'): {uri}")
    raw_path = url2pathname(unquote(parsed.path))
    return Path(raw_path).resolve()


def _split_lines_with_offsets(content: str) -> tuple[list[str], list[int]]:
    """Split text into lines (preserving no trailing newline chars) and line start offsets.

    Handles LF, CRLF, and CR line endings cleanly so LSP line indices match editors.
    """
    lines = content.splitlines(keepends=True)
    if not lines:
        return [""], [0]

    stripped: list[str] = []
    offsets: list[int] = []
    pos = 0
    for raw in lines:
        offsets.append(pos)
        if raw.endswith("\r\n"):
            stripped.append(raw[:-2])
        elif raw.endswith("\n") or raw.endswith("\r"):
            stripped.append(raw[:-1])
        else:
            stripped.append(raw)
        pos += len(raw)

    # If content ends with a newline, LSP recognizes an empty trailing line.
    if lines[-1].endswith(("\n", "\r")):
        stripped.append("")
        offsets.append(pos)

    return stripped, offsets


def char_offset_to_utf16_col(line_text: str, char_offset: int) -> int:
    """Convert a 0-indexed Python character offset within a line to a UTF-16 code unit offset."""
    if char_offset < 0:
        raise ValueError(f"Character offset must be >= 0, got {char_offset}")
    prefix = line_text[:char_offset]
    return len(prefix.encode("utf-16-le")) // 2


def utf16_col_to_char_offset(line_text: str, utf16_col: int) -> int:
    """Convert a 0-indexed LSP UTF-16 code unit offset within a line to a Python character offset."""
    if utf16_col < 0:
        raise ValueError(f"UTF-16 column must be >= 0, got {utf16_col}")
    units = 0
    for idx, ch in enumerate(line_text):
        if units >= utf16_col:
            return idx
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(line_text)


def position_to_lsp(content: str, line_1: int, col_1: int) -> dict[str, int]:
    """Convert 1-indexed (line, character column) to 0-indexed LSP UTF-16 Position."""
    if line_1 < 1:
        raise ValueError(f"line must be >= 1 (1-indexed), got {line_1}")
    if col_1 < 1:
        raise ValueError(f"column must be >= 1 (1-indexed), got {col_1}")

    lines, _ = _split_lines_with_offsets(content)
    line_idx = line_1 - 1
    if line_idx >= len(lines):
        raise ValueError(f"line {line_1} out of range (file has {len(lines)} lines)")

    line_text = lines[line_idx]
    char_offset = min(col_1 - 1, len(line_text))
    utf16_col = char_offset_to_utf16_col(line_text, char_offset)
    return {"line": line_idx, "character": utf16_col}


def lsp_to_position(content: str, lsp_pos: dict[str, Any]) -> tuple[int, int]:
    """Convert 0-indexed LSP UTF-16 Position to 1-indexed (line, character column)."""
    line_idx = int(lsp_pos["line"])
    utf16_col = int(lsp_pos["character"])

    lines, _ = _split_lines_with_offsets(content)
    if line_idx < 0:
        return (1, 1)
    if line_idx >= len(lines):
        return (len(lines), 1)

    char_offset = utf16_col_to_char_offset(lines[line_idx], utf16_col)
    return (line_idx + 1, char_offset + 1)


def _lsp_pos_to_index(lines: list[str], offsets: list[int], lsp_pos: dict[str, Any]) -> int:
    line_idx = int(lsp_pos["line"])
    utf16_col = int(lsp_pos["character"])
    if line_idx < 0:
        return 0
    if line_idx >= len(lines):
        return offsets[-1] + len(lines[-1])
    char_offset = utf16_col_to_char_offset(lines[line_idx], utf16_col)
    return offsets[line_idx] + char_offset


def apply_text_edits(content: str, edits: list[dict[str, Any]]) -> str:
    """Apply a list of LSP TextEdit objects to `content` atomically.

    Rejects overlapping edits to prevent silent corruption.
    """
    if not edits:
        return content

    lines, offsets = _split_lines_with_offsets(content)
    resolved_edits: list[tuple[int, int, str]] = []
    for edit in edits:
        edit_range = edit["range"]
        start = _lsp_pos_to_index(lines, offsets, edit_range["start"])
        end = _lsp_pos_to_index(lines, offsets, edit_range["end"])
        if end < start:
            raise ValueError(f"Invalid TextEdit range with end < start: {edit_range}")
        resolved_edits.append((start, end, str(edit.get("newText", ""))))

    # Sort descending by (start, end) so earlier offsets remain valid while replacing.
    resolved_edits.sort(key=lambda item: (item[0], item[1]), reverse=True)

    # Check for overlaps (in descending order, edit_i.end must be <= prev_edit.start).
    prev_start: int | None = None
    for start, end, _ in resolved_edits:
        if prev_start is not None and end > prev_start:
            raise ValueError(
                f"Overlapping TextEdits detected: range [{start}, {end}) overlaps [{prev_start}, ...)"
            )
        prev_start = start

    result = content
    for start, end, new_text in resolved_edits:
        result = result[:start] + new_text + result[end:]
    return result


def get_line_preview(content: str, line_1: int) -> str:
    """Return the trimmed text of a 1-indexed line, or empty string if out of bounds."""
    lines, _ = _split_lines_with_offsets(content)
    idx = line_1 - 1
    if 0 <= idx < len(lines):
        return lines[idx].strip()
    return ""
