# Copyright 2026 The RLinf Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Horizontal-scroll background invariants for the dashboard ``Diff`` component."""

from __future__ import annotations

import re
from pathlib import Path

UI_SRC = Path(__file__).resolve().parents[1] / "ui" / "src"
STYLES_CSS = UI_SRC / "styles.css"
COMPONENTS_TSX = UI_SRC / "components.tsx"


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _extract_top_level_blocks(css: str) -> list[tuple[str, str]]:
    """Return ``(selector_list, declarations)`` for top-level rules in stylesheet order."""
    text = _strip_css_comments(css)
    out: list[tuple[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        brace = text.find("{", i)
        if brace == -1:
            break
        prelude = " ".join(text[i:brace].split())
        depth = 1
        j = brace + 1
        while j < n and depth > 0:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
            j += 1
        body = text[brace + 1 : j - 1]
        if not prelude.startswith("@"):
            out.append((prelude, body))
        i = j
    return out


def _decls_for(blocks: list[tuple[str, str]], target: str) -> dict[str, str]:
    """Cascade top-level declarations whose selector list contains ``target``."""
    props: dict[str, str] = {}
    for selector_list, body in blocks:
        selectors = [" ".join(s.split()) for s in selector_list.split(",")]
        if target not in selectors:
            continue
        for item in body.split(";"):
            if ":" not in item:
                continue
            k, v = item.split(":", 1)
            props[k.strip()] = " ".join(v.split())
    return props


def test_diff_css_extends_line_backgrounds_across_full_scroll_width() -> None:
    blocks = _extract_top_level_blocks(STYLES_CSS.read_text(encoding="utf-8"))

    # The outer scroll box keeps preformatted non-wrapping horizontal scrolling and default
    # padding for plain <pre className="diff"> callers.
    pre_diff = _decls_for(blocks, "pre.diff")
    assert pre_diff.get("white-space") == "pre"
    assert pre_diff.get("word-break") == "normal"
    assert pre_diff.get("overflow-x") == "auto"
    assert pre_diff.get("max-width") == "100%"
    assert pre_diff.get("padding") == "10px 12px"

    # When <Diff> renders .diff-body, horizontal padding moves onto .diff-line so add/del
    # backgrounds span edge-to-edge across the entire scrollable width.
    assert _decls_for(blocks, "pre.diff:has(> .diff-body)").get("padding") == "10px 0"
    diff_body = _decls_for(blocks, ".diff-body")
    assert diff_body.get("display") == "block"
    assert diff_body.get("min-width") == "100%"
    assert diff_body.get("width") == "max-content"
    assert _decls_for(blocks, ".diff-line").get("padding") == "0 12px"
    assert _decls_for(blocks, ".diff-add").get("background") == "var(--add-bg)"
    assert _decls_for(blocks, ".diff-del").get("background") == "var(--del-bg)"


def test_diff_component_wraps_lines_in_diff_body() -> None:
    src = COMPONENTS_TSX.read_text(encoding="utf-8")
    diff_fn = src[
        src.index("export function Diff(") : src.index("export function Pre(")
    ]

    pre_idx = diff_fn.index('<pre className="diff">')
    body_idx = diff_fn.index('<div className="diff-body">', pre_idx)
    map_idx = diff_fn.index('text.split("\\n").map(', body_idx)
    line_idx = diff_fn.index('className={`diff-line${cls ? ` ${cls}` : ""}`}', map_idx)
    assert pre_idx < body_idx < map_idx < line_idx
    assert '"diff-add"' in diff_fn
    assert '"diff-del"' in diff_fn
    assert '"diff-hunk"' in diff_fn
    assert '"diff-file"' in diff_fn
