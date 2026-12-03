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

"""Text selection, scroll-following, panel-resize, and copy invariants for chat UI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

UI_SRC = Path(__file__).resolve().parents[1] / "ui" / "src"
CHAT_SELECTION_TS = UI_SRC / "chatSelection.ts"
STYLES_CSS = UI_SRC / "styles.css"


def _node_ts_argv() -> list[str] | None:
    node = shutil.which("node")
    if node is None:
        return None
    for flags in (
        ["--input-type=module-typescript"],
        ["--experimental-strip-types", "--input-type=module-typescript"],
    ):
        probe = subprocess.run(
            [node, *flags, "-e", "const x: number = 1; void x;"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return [node, *flags]
    return None


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _extract_blocks(css: str) -> list[tuple[str | None, str, str]]:
    text = _strip_css_comments(css)
    out: list[tuple[str | None, str, str]] = []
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
        if prelude.startswith("@media"):
            for _, sel, decls in _extract_blocks(body):
                out.append((prelude, sel, decls))
        elif not prelude.startswith("@"):
            out.append((None, prelude, body))
        i = j
    return out


def _decls_for(
    blocks: list[tuple[str | None, str, str]],
    target: str,
    media_filter: str | None = None,
) -> dict[str, str]:
    props: dict[str, str] = {}
    for media, selector_list, body in blocks:
        if media_filter is None and media is not None:
            continue
        if media_filter is not None and (media is None or media_filter not in media):
            continue
        selectors = [" ".join(s.split()) for s in selector_list.split(",")]
        if target not in selectors:
            continue
        for item in body.split(";"):
            if ":" not in item:
                continue
            k, v = item.split(":", 1)
            props[k.strip()] = " ".join(v.split())
    return props


def test_chat_selection_scroll_follow_and_resize_helpers() -> None:
    argv = _node_ts_argv()
    if argv is None:
        pytest.skip("needs Node.js with TypeScript support")
    module_url = f"file://{quote(str(CHAT_SELECTION_TS))}"
    script = f"""
import assert from "node:assert/strict";
import {{
  clampPanelWidth,
  codeBlockCopyText,
  hasSelectionInside,
  isNearBottom,
  resizeGestureAction,
  shouldFollowBottom,
}} from {module_url!r};

const insideNode = {{ id: "inside" }};
const outsideNode = {{ id: "outside" }};
const container = {{
  scrollHeight: 800,
  scrollTop: 320,
  clientHeight: 400,
  contains: (n: unknown) => n === insideNode || n === container,
}};

// isNearBottom tracks the 48px threshold.
assert.equal(isNearBottom({{ scrollHeight: 800, scrollTop: 360, clientHeight: 400 }}), true);
assert.equal(isNearBottom({{ scrollHeight: 800, scrollTop: 352, clientHeight: 400 }}), false);

// hasSelectionInside ignores null, collapsed selections, and selections strictly outside.
assert.equal(hasSelectionInside(container, null), false);
assert.equal(
  hasSelectionInside(container, {{
    isCollapsed: true,
    anchorNode: insideNode,
    focusNode: insideNode,
    rangeCount: 1,
    getRangeAt: () => ({{ commonAncestorContainer: insideNode, intersectsNode: () => true }}),
  }}),
  false,
);
assert.equal(
  hasSelectionInside(container, {{
    isCollapsed: false,
    anchorNode: outsideNode,
    focusNode: outsideNode,
    rangeCount: 1,
    getRangeAt: () => ({{ commonAncestorContainer: outsideNode, intersectsNode: () => false }}),
  }}),
  false,
);

// Non-collapsed selections anchored inside, ending inside, or spanning across container pause following.
const anchoredInside = {{
  isCollapsed: false,
  anchorNode: insideNode,
  focusNode: outsideNode,
  rangeCount: 1,
  getRangeAt: () => ({{ commonAncestorContainer: outsideNode, intersectsNode: () => true }}),
}};
const focusedInside = {{
  isCollapsed: false,
  anchorNode: outsideNode,
  focusNode: insideNode,
  rangeCount: 1,
  getRangeAt: () => ({{ commonAncestorContainer: outsideNode, intersectsNode: () => true }}),
}};
const spanningAcross = {{
  isCollapsed: false,
  anchorNode: outsideNode,
  focusNode: outsideNode,
  rangeCount: 1,
  getRangeAt: () => ({{ commonAncestorContainer: outsideNode, intersectsNode: (n: unknown) => n === container }}),
}};
assert.equal(hasSelectionInside(container, anchoredInside), true);
assert.equal(hasSelectionInside(container, focusedInside), true);
assert.equal(hasSelectionInside(container, spanningAcross), true);

// shouldFollowBottom pauses during active pointer drag, non-collapsed selection inside,
// scrolled-up state, or when already at the bottom.
assert.equal(shouldFollowBottom(container, true, false, null), true);
assert.equal(shouldFollowBottom(container, false, false, null), false);
assert.equal(shouldFollowBottom(container, true, true, null), false);
assert.equal(shouldFollowBottom(container, true, false, anchoredInside), false);
assert.equal(shouldFollowBottom(container, true, false, spanningAcross), false);
assert.equal(
  shouldFollowBottom({{ ...container, scrollTop: 400 }}, true, false, null),
  false,
);

// Selection outside the scrolling box does not stop live auto-follow.
const outsideSel = {{
  isCollapsed: false,
  anchorNode: outsideNode,
  focusNode: outsideNode,
  rangeCount: 1,
  getRangeAt: () => ({{ commonAncestorContainer: outsideNode, intersectsNode: () => false }}),
}};
assert.equal(shouldFollowBottom(container, true, false, outsideSel), true);

// Resize gesture requires horizontal movement past threshold and cancels on vertical drag.
assert.equal(resizeGestureAction(0, 0), "wait");
assert.equal(resizeGestureAction(3, 2), "wait");
assert.equal(resizeGestureAction(2, 6), "cancel");
assert.equal(resizeGestureAction(1, -5), "cancel");
assert.equal(resizeGestureAction(4, 1), "resize");
assert.equal(resizeGestureAction(-6, 4), "resize");

// clampPanelWidth respects min and keeps a 48px page strip.
assert.equal(clampPanelWidth(1200, 1280, 360), 360);
assert.equal(clampPanelWidth(800, 1280, 360), 468);
assert.equal(clampPanelWidth(10, 1280, 360), 1232);

// codeBlockCopyText removes only one trailing newline from fenced code blocks.
assert.equal(codeBlockCopyText("uv run pytest\\n"), "uv run pytest");
assert.equal(codeBlockCopyText("line1\\nline2\\n"), "line1\\nline2");
assert.equal(codeBlockCopyText("line1\\n\\n"), "line1\\n");
assert.equal(codeBlockCopyText("no-newline"), "no-newline");
assert.equal(codeBlockCopyText(""), "");
"""
    proc = subprocess.run([*argv, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_chat_selection_css_contrast_resize_and_non_selectable_chrome() -> None:
    blocks = _extract_blocks(STYLES_CSS.read_text(encoding="utf-8"))

    # User bubble selection overrides the low-contrast global var(--ring) background.
    for sel in (".bubble.user::selection", ".bubble.user *::selection"):
        decls = _decls_for(blocks, sel)
        assert decls.get("background") == "var(--accent-text)", sel
        assert decls.get("color") == "var(--accent)", sel

    # Resize handle straddles the outside edge of the panel and leaves extra left padding.
    assert _decls_for(blocks, ".agent-panel").get("overflow") == "visible"
    assert _decls_for(blocks, ".job-panel").get("overflow") == "visible"
    resize = _decls_for(blocks, ".panel-resize")
    assert resize.get("left") == "-5px"
    assert resize.get("user-select") == "none"
    assert (
        _decls_for(blocks, ".agent-panel:not(.flat) .agent-body").get("padding-left")
        == "20px"
    )
    assert (
        _decls_for(blocks, ".job-panel:not(.flat) .agent-body").get("padding-left")
        == "20px"
    )
    assert _decls_for(blocks, "body.panel-resizing").get("user-select") == "none"

    # Non-body labels and copy controls stay out of text selection.
    for sel in (
        ".bubble-head",
        ".bubble-meta",
        ".bubble button",
        "button.copy-btn",
        ".md-code-bar",
    ):
        assert _decls_for(blocks, sel).get("user-select") == "none", sel

    # Code blocks keep horizontal scroll on .md-code and reset outer margins inside .md-code-wrap.
    assert _decls_for(blocks, ".md-code").get("overflow-x") == "auto"
    assert _decls_for(blocks, ".md-code-wrap > .md-code").get("border") == "0"

    # Touch devices keep the bubble copy button reachable without hover.
    assert (
        _decls_for(blocks, "button.copy-btn.bubble-copy", "hover: none").get("opacity")
        == "0.75"
    )


def test_chat_copy_and_selection_wiring_across_conversations_and_markdown() -> None:
    # CopyButton reuses clipboard.copyText, stays type="button", and has zh translations.
    copy_src = (UI_SRC / "copy.tsx").read_text(encoding="utf-8")
    assert 'from "./clipboard"' in copy_src
    assert "copyText(text)" in copy_src
    assert 'type="button"' in copy_src
    assert 'className="bubble-meta"' in copy_src

    i18n_src = (UI_SRC / "i18n.tsx").read_text(encoding="utf-8")
    zh_map: dict[str, str] = {}
    for m in re.finditer(
        r'^\s*(?:"((?:\\.|[^"\\])*)"|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*"((?:\\.|[^"\\])+)"',
        i18n_src,
        re.MULTILINE,
    ):
        key = json.loads(f'"{m.group(1)}"') if m.group(1) is not None else m.group(2)
        zh_map[key] = json.loads(f'"{m.group(3)}"')
    for m in re.finditer(r'\bt\(\s*"((?:\\.|[^"\\])*)"\s*\)', copy_src):
        key = m.group(1).replace('\\"', '"')
        assert key in zh_map, f"Missing translation for {key!r}"

    # All three conversation components render messages through MessageBubble.
    for rel in ("agent.tsx", "reviewTalk.tsx", "talk.tsx"):
        src = (UI_SRC / rel).read_text(encoding="utf-8")
        assert "<MessageBubble" in src, rel
        assert 'className="bubble user"' not in src, rel
        assert 'className="bubble assistant"' not in src, rel

    # Markdown code blocks wrap <pre className="md-code"> with CopyButton and codeBlockCopyText.
    md_src = (UI_SRC / "markdown.tsx").read_text(encoding="utf-8")
    assert "function CodeBlock" in md_src
    assert "CopyButton" in md_src
    assert "codeBlockCopyText" in md_src
    assert 'className="md-code-wrap"' in md_src

    # useFollowBottom pauses during pointer selection and active selections.
    ui_src = (UI_SRC / "ui.tsx").read_text(encoding="utf-8")
    assert "shouldFollowBottom" in ui_src
    assert '"pointerdown"' in ui_src
    assert '"pointerup"' in ui_src
    assert '"pointercancel"' in ui_src

    # ResizeEdge handler does not call preventDefault on pointerdown and checks button + threshold.
    panel_src = (UI_SRC / "panelLayout.tsx").read_text(encoding="utf-8")
    assert "e.preventDefault()" not in panel_src
    assert "e.button !== 0" in panel_src
    assert "resizeGestureAction" in panel_src
