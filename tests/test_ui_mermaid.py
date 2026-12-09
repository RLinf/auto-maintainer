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

"""Mermaid diagram rendering, SVG/CSS sanitization, styling, and wiring invariants."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

UI_SRC = Path(__file__).resolve().parents[1] / "ui" / "src"
MERMAID_SANITIZE_TS = UI_SRC / "mermaidSanitize.ts"
MERMAID_TSX = UI_SRC / "mermaid.tsx"
MARKDOWN_TSX = UI_SRC / "markdown.tsx"
STYLES_CSS = UI_SRC / "styles.css"
I18N_TSX = UI_SRC / "i18n.tsx"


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


def _decls_for(css: str, target: str) -> dict[str, str]:
    text = _strip_css_comments(css)
    props: dict[str, str] = {}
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
            selectors = [" ".join(s.split()) for s in prelude.split(",")]
            if target in selectors:
                for item in body.split(";"):
                    if ":" not in item:
                        continue
                    k, v = item.split(":", 1)
                    props[k.strip()] = " ".join(v.split())
        i = j
    return props


def test_mermaid_sanitize_helpers_and_svg_tree() -> None:
    argv = _node_ts_argv()
    if argv is None:
        pytest.skip("needs Node.js with TypeScript support")
    module_url = f"file://{quote(str(MERMAID_SANITIZE_TS))}"
    script = f"""
import assert from "node:assert/strict";
import {{
  HTML_NS,
  MATH_NS,
  MermaidCache,
  SVG_NS,
  isMermaidLang,
  resolveDarkTheme,
  retargetSvgIds,
  sanitizeCssText,
  sanitizeSvgTree,
}} from {module_url!r};

// Language detection accepts mermaid case-insensitively and ignores other languages.
assert.equal(isMermaidLang("mermaid"), true);
assert.equal(isMermaidLang("Mermaid"), true);
assert.equal(isMermaidLang(" MERMAID "), true);
assert.equal(isMermaidLang(undefined), false);
assert.equal(isMermaidLang("python"), false);
assert.equal(isMermaidLang("math"), false);
assert.equal(isMermaidLang("mermaidjs"), false);

// Theme resolution respects explicit data-theme and falls back to system preference.
assert.equal(resolveDarkTheme("dark", false), true);
assert.equal(resolveDarkTheme("light", true), false);
assert.equal(resolveDarkTheme(null, true), true);
assert.equal(resolveDarkTheme(null, false), false);

// CSS sanitization keeps valid Mermaid rules and local fragment url(#...) references.
const validCss = "#am-mermaid-1 .edgePath path {{ stroke: #333; marker-end: url(#am-mermaid-1_pointEnd); filter: url('#drop-shadow'); }}";
assert.equal(sanitizeCssText(validCss), validCss);

// CSS sanitization strips @import, external/data/script URLs, expression, behavior, -moz-binding, image-set.
const maliciousCss = `
  @import url("https://evil.example/a.css");
  .a {{ background: url(https://evil.example/track.png); }}
  .b {{ background: url(//evil.example/x.png); }}
  .c {{ background: url(data:image/svg+xml,<svg/>); }}
  .d {{ width: expression(alert(1)); behavior: url(#default#VML); -moz-binding: url(https://evil.example/x.xml); }}
  .e {{ background-image: image-set(url(https://evil.example/a.png) 1x); }}
  .f {{ background: u/*comment*/rl(https://evil.example/smuggled.png); }}
`;
const cleanedCss = sanitizeCssText(maliciousCss);
assert.doesNotMatch(cleanedCss, /@import/i);
assert.doesNotMatch(cleanedCss, /evil\\.example/i);
assert.doesNotMatch(cleanedCss, /data:/i);
assert.doesNotMatch(cleanedCss, /expression\\s*\\(/i);
assert.doesNotMatch(cleanedCss, /behavior\\s*:/i);
assert.doesNotMatch(cleanedCss, /-moz-binding\\s*:/i);
assert.doesNotMatch(cleanedCss, /image-set\\s*\\(/i);

// Backslash-escape obfuscated CSS blocks are rejected outright.
assert.equal(sanitizeCssText(".x {{ background: \\\\75rl(https://evil.example/p.png); }}"), "");
assert.equal(sanitizeCssText("@\\\\69mport 'https://evil.example/a.css';"), "");

// Minimal DOM mock implementing ElementLike for tree sanitization tests.
class MockNode {{
  nodeType: number;
  parent: MockEl | null = null;
  constructor(nodeType: number) {{ this.nodeType = nodeType; }}
  remove() {{
    if (!this.parent) return;
    const idx = this.parent.children.indexOf(this);
    if (idx >= 0) this.parent.children.splice(idx, 1);
    this.parent = null;
  }}
}}

class MockEl extends MockNode {{
  localName: string;
  namespaceURI: string | null;
  attrs: Map<string, string>;
  children: MockNode[];
  textContent: string | null;
  constructor(
    localName: string,
    namespaceURI: string | null,
    attrs: Record<string, string> = {{}},
    children: MockNode[] = [],
    textContent: string | null = null,
  ) {{
    super(1);
    this.localName = localName;
    this.namespaceURI = namespaceURI;
    this.attrs = new Map(Object.entries(attrs));
    this.children = [];
    this.textContent = textContent;
    for (const c of children) {{
      c.parent = this;
      this.children.push(c);
    }}
  }}
  get attributes() {{
    return Array.from(this.attrs.entries(), ([name, value]) => ({{ name, value }}));
  }}
  get childNodes() {{ return this.children; }}
  removeAttribute(name: string) {{ this.attrs.delete(name); }}
  setAttribute(name: string, value: string) {{ this.attrs.set(name, value); }}
}}

// Non-SVG roots are rejected.
assert.equal(sanitizeSvgTree(new MockEl("div", HTML_NS)), false);

const styleEl = new MockEl("style", SVG_NS, {{}}, [], "@import 'https://evil.example/x.css'; #am-mermaid-1 path {{ marker-end: url(#m1); fill: url(https://evil.example/f); }}");
const safeLink = new MockEl("a", SVG_NS, {{ href: "https://example.com/docs", onclick: "alert(1)", target: "_top" }}, [new MockEl("text", SVG_NS, {{}}, [new MockNode(3)])]);
const badLink = new MockEl("a", SVG_NS, {{ href: "javascript:alert(1)", target: "_blank" }}, []);
const hashLink = new MockEl("a", SVG_NS, {{ href: "#node-1", target: "_blank" }}, []);
const safeUse = new MockEl("use", SVG_NS, {{ "xlink:href": "#icon-1" }});
const externalUse = new MockEl("use", SVG_NS, {{ href: "https://evil.example/s.svg#x" }});
const pathEl = new MockEl("path", SVG_NS, {{
  d: "M0 0 L10 10",
  "marker-end": "url(#am-mermaid-1_pointEnd)",
  filter: "url(https://evil.example/f.svg#x)",
  style: "stroke: #333; background: url(https://evil.example/leak.png)",
  onload: "alert(1)",
}});
const htmlStyleInFo = new MockEl("style", HTML_NS, {{}}, [], "body {{ display: none; }}");
const imgInFo = new MockEl("img", HTML_NS, {{ src: "https://evil.example/p.png", onerror: "alert(1)" }});
const labelDiv = new MockEl("div", HTML_NS, {{ class: "nodeLabel", onmouseover: "alert(1)" }}, [
  new MockEl("span", HTML_NS, {{}}, [new MockNode(3)]),
  htmlStyleInFo,
  imgInFo,
]);
const mathEl = new MockEl("math", MATH_NS, {{}}, [new MockEl("mi", MATH_NS, {{}}, [new MockNode(3)])]);
const foreignObj = new MockEl("foreignObject", SVG_NS, {{ width: "80", height: "24" }}, [labelDiv, mathEl]);

const root = new MockEl("svg", SVG_NS, {{ id: "am-mermaid-1", viewBox: "0 0 100 50", onload: "alert(1)" }}, [
  new MockNode(8), // comment
  styleEl,
  new MockEl("script", SVG_NS, {{}}, [], "alert(1)"),
  new MockEl("image", SVG_NS, {{ href: "https://evil.example/x.png" }}),
  new MockEl("feImage", SVG_NS, {{ href: "https://evil.example/x.png" }}),
  new MockEl("animate", SVG_NS, {{ attributeName: "href", to: "javascript:alert(1)" }}),
  new MockEl("iframe", HTML_NS, {{ src: "https://evil.example" }}),
  safeLink,
  badLink,
  hashLink,
  safeUse,
  externalUse,
  pathEl,
  foreignObj,
]);

assert.equal(sanitizeSvgTree(root), true);
assert.equal(root.attrs.has("onload"), false);
assert.equal(root.attrs.get("viewBox"), "0 0 100 50");

// Disallowed tags and comments are removed from the SVG root.
const childTags = root.children.map((c) => (c as MockEl).localName);
assert.deepEqual(childTags, ["style", "a", "a", "a", "use", "use", "path", "foreignObject"]);

// SVG <style> keeps local marker url(#m1) and strips @import and external url(...).
assert.doesNotMatch(styleEl.textContent ?? "", /@import|evil\\.example/i);
assert.match(styleEl.textContent ?? "", /url\\(#m1\\)/);

// Links enforce allowlist and safe target/rel.
assert.equal(safeLink.attrs.get("href"), "https://example.com/docs");
assert.equal(safeLink.attrs.get("target"), "_blank");
assert.equal(safeLink.attrs.get("rel"), "noreferrer noopener");
assert.equal(safeLink.attrs.has("onclick"), false);
assert.equal(badLink.attrs.has("href"), false);
assert.equal(badLink.attrs.has("target"), false);
assert.equal(hashLink.attrs.get("href"), "#node-1");
assert.equal(hashLink.attrs.has("target"), false);

// <use> keeps local fragment refs and strips external hrefs.
assert.equal(safeUse.attrs.get("xlink:href"), "#icon-1");
assert.equal(externalUse.attrs.has("href"), false);

// <path> keeps valid local marker-end, neutralizes external filter/style URLs, drops onload.
assert.equal(pathEl.attrs.get("marker-end"), "url(#am-mermaid-1_pointEnd)");
assert.doesNotMatch(pathEl.attrs.get("filter") ?? "", /evil\\.example/i);
assert.doesNotMatch(pathEl.attrs.get("style") ?? "", /evil\\.example/i);
assert.match(pathEl.attrs.get("style") ?? "", /stroke: #333/);
assert.equal(pathEl.attrs.has("onload"), false);

// <foreignObject> keeps safe HTML and MathML labels while dropping HTML <style>, <img>, and on*.
assert.equal(labelDiv.attrs.has("onmouseover"), false);
assert.deepEqual(labelDiv.children.map((c) => (c as MockEl).localName), ["span"]);
assert.equal(foreignObj.children.length, 2);

// retargetSvgIds rewrites exact diagram ids without clobbering longer prefixes.
const retargeted = retargetSvgIds(
  '<svg id="am-mermaid-1"><style>#am-mermaid-1 path{{}} #am-mermaid-10 path{{}}</style><path marker-end="url(#am-mermaid-1_end)"/></svg>',
  "am-mermaid-1",
  "am-mermaid-42",
);
assert.match(retargeted, /id="am-mermaid-42"/);
assert.match(retargeted, /#am-mermaid-42 path/);
assert.match(retargeted, /#am-mermaid-10 path/);
assert.match(retargeted, /url\\(#am-mermaid-42_end\\)/);

// MermaidCache enforces bounded LRU eviction.
const cache = new MermaidCache<string>(2);
cache.set("a", "1");
cache.set("b", "2");
assert.equal(cache.get("a"), "1"); // refreshes "a"
cache.set("c", "3"); // evicts "b"
assert.equal(cache.size, 2);
assert.equal(cache.get("b"), undefined);
assert.equal(cache.get("a"), "1");
assert.equal(cache.get("c"), "3");
"""
    proc = subprocess.run([*argv, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_mermaid_css_layout_invariants() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert _decls_for(css, ".md-mermaid-wrap").get("white-space") == "normal"
    mermaid = _decls_for(css, ".md-mermaid")
    assert mermaid.get("overflow-x") == "auto"
    assert mermaid.get("background") == "var(--surface)"
    svg = _decls_for(css, ".md-mermaid svg")
    assert svg.get("max-width") == "100%"
    assert svg.get("height") == "auto"
    assert _decls_for(css, ".md-mermaid-error").get("color") == "var(--bad)"


def test_mermaid_wiring_security_lazy_load_and_i18n() -> None:
    md_src = MARKDOWN_TSX.read_text(encoding="utf-8")
    assert 'from "./mermaid"' in md_src
    assert 'from "./mermaidSanitize"' in md_src
    assert "isMermaidLang(lang)" in md_src
    assert "<MermaidDiagram" in md_src

    mermaid_src = MERMAID_TSX.read_text(encoding="utf-8")
    # Lazy dynamic import only: never a static runtime import of mermaid.
    assert 'import("mermaid")' in mermaid_src
    assert not re.search(
        r'^\s*import\s+(?!type\b)[^;]+\s+from\s+["\']mermaid["\']',
        mermaid_src,
        re.MULTILINE,
    )
    # Strict security posture and zero dangerouslySetInnerHTML.
    assert 'securityLevel: "strict"' in mermaid_src
    assert "startOnLoad: false" in mermaid_src
    assert "suppressErrorRendering: true" in mermaid_src
    assert '"themeCSS"' in mermaid_src
    assert '"dompurifyConfig"' in mermaid_src
    assert "dangerouslySetInnerHTML" not in mermaid_src
    assert "sanitizeMermaidSvg" in mermaid_src
    assert "document.importNode" in mermaid_src
    assert "CopyButton" in mermaid_src
    assert "codeBlockCopyText" in mermaid_src

    # Every t("...") string in mermaid.tsx has a Chinese translation in i18n.tsx.
    i18n_src = I18N_TSX.read_text(encoding="utf-8")
    zh_map: dict[str, str] = {}
    for m in re.finditer(
        r'^\s*(?:"((?:\\.|[^"\\])*)"|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*"((?:\\.|[^"\\])+)"',
        i18n_src,
        re.MULTILINE,
    ):
        key = json.loads(f'"{m.group(1)}"') if m.group(1) is not None else m.group(2)
        zh_map[key] = json.loads(f'"{m.group(3)}"')
    keys = [
        m.group(1).replace('\\"', '"')
        for m in re.finditer(r'\bt\(\s*"((?:\\.|[^"\\])*)"\s*\)', mermaid_src)
    ]
    assert keys, "Expected translated labels in ui/src/mermaid.tsx"
    for key in keys:
        assert key in zh_map, f"Missing translation for {key!r}"
