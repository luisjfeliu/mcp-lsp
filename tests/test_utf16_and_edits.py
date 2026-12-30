"""Unit tests for UTF-16 conversion, URI round-tripping, TextEdit, and WorkspaceEdit."""

from __future__ import annotations

from pathlib import Path

import pytest

from mcp_lsp.utf16 import (
    apply_text_edits,
    char_offset_to_utf16_col,
    lsp_to_position,
    path_to_uri,
    position_to_lsp,
    uri_to_path,
    utf16_col_to_char_offset,
)
from mcp_lsp.workspace_edit import process_workspace_edit


def test_uri_round_trip(tmp_path: Path) -> None:
    target = tmp_path / "dir with spaces" / "hello.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    uri = path_to_uri(target)
    assert uri.startswith("file://")
    assert uri_to_path(uri) == target.resolve()


def test_utf16_surrogate_pairs() -> None:
    # 😀 is U+1F600 (1 Python code point, 2 UTF-16 code units)
    line = "a😀b"
    assert char_offset_to_utf16_col(line, 0) == 0
    assert char_offset_to_utf16_col(line, 1) == 1
    assert char_offset_to_utf16_col(line, 2) == 3
    assert char_offset_to_utf16_col(line, 3) == 4

    assert utf16_col_to_char_offset(line, 0) == 0
    assert utf16_col_to_char_offset(line, 1) == 1
    assert utf16_col_to_char_offset(line, 3) == 2
    assert utf16_col_to_char_offset(line, 4) == 3


def test_position_conversion_1_indexed_and_back() -> None:
    content = "x = '😀'\ny = x\n"
    # 'y' is line 2 col 1
    pos = position_to_lsp(content, 2, 1)
    assert pos == {"line": 1, "character": 0}
    assert lsp_to_position(content, pos) == (2, 1)

    # closing quote on line 1 is Python char offset 7 -> UTF-16 col 8
    pos_emoji = position_to_lsp(content, 1, 8)
    assert pos_emoji == {"line": 0, "character": 8}
    assert lsp_to_position(content, pos_emoji) == (1, 8)


def test_apply_text_edits_multiple_and_non_overlapping() -> None:
    content = "foo = 1\nbar = foo + foo\n"
    edits = [
        {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}, "newText": "renamed"},
        {"range": {"start": {"line": 1, "character": 6}, "end": {"line": 1, "character": 9}}, "newText": "renamed"},
        {"range": {"start": {"line": 1, "character": 12}, "end": {"line": 1, "character": 15}}, "newText": "renamed"},
    ]
    assert apply_text_edits(content, edits) == "renamed = 1\nbar = renamed + renamed\n"


def test_apply_text_edits_rejects_overlap() -> None:
    content = "abcdef\n"
    edits = [
        {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 4}}, "newText": "X"},
        {"range": {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 5}}, "newText": "Y"},
    ]
    with pytest.raises(ValueError, match="Overlapping"):
        apply_text_edits(content, edits)


def test_workspace_edit_dry_run_and_apply_changes(tmp_path: Path) -> None:
    f1 = tmp_path / "a.py"
    f2 = tmp_path / "b.py"
    f1.write_text("def old_fn():\n    return 1\n", encoding="utf-8")
    f2.write_text("from a import old_fn\nval = old_fn()\n", encoding="utf-8")

    ws_edit = {
        "changes": {
            path_to_uri(f1): [
                {"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}}, "newText": "new_fn"}
            ],
            path_to_uri(f2): [
                {"range": {"start": {"line": 0, "character": 14}, "end": {"line": 0, "character": 20}}, "newText": "new_fn"},
                {"range": {"start": {"line": 1, "character": 6}, "end": {"line": 1, "character": 12}}, "newText": "new_fn"},
            ],
        }
    }

    preview = process_workspace_edit(ws_edit, dry_run=True)
    assert preview.dry_run is True
    assert preview.applied is False
    assert len(preview.files) == 2
    assert "old_fn" in f1.read_text(encoding="utf-8")
    assert "-def old_fn():" in preview.files[0].diff
    assert "+def new_fn():" in preview.files[0].diff

    applied = process_workspace_edit(ws_edit, dry_run=False)
    assert applied.applied is True
    assert "def new_fn():" in f1.read_text(encoding="utf-8")
    assert "from a import new_fn\nval = new_fn()\n" == f2.read_text(encoding="utf-8")


def test_workspace_edit_document_changes_and_unsupported_op(tmp_path: Path) -> None:
    f1 = tmp_path / "x.py"
    f1.write_text("alpha = 1\n", encoding="utf-8")
    ws_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": path_to_uri(f1), "version": 1},
                "edits": [
                    {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}, "newText": "beta"}
                ],
            },
            {"kind": "rename", "oldUri": "file:///a", "newUri": "file:///b"},
        ]
    }
    res = process_workspace_edit(ws_edit, dry_run=False)
    assert res.applied is True
    assert f1.read_text(encoding="utf-8") == "beta = 1\n"
    assert len(res.unsupported_operations) == 1
