// Pure helpers for Mermaid code-block detection, theme resolution, caching, and
// defense-in-depth SVG/CSS sanitization. Kept free of React and mermaid imports so
// unit tests can run them directly in Node.

export const SVG_NS = "http://www.w3.org/2000/svg";
export const HTML_NS = "http://www.w3.org/1999/xhtml";
export const MATH_NS = "http://www.w3.org/1998/Math/MathML";

const SAFE_FRAGMENT_HREF = /^#[A-Za-z0-9_.:-]+$/;
const SAFE_LINK_HREF = /^(https?:\/\/|mailto:|#)/i;

/** SVG elements Mermaid emits for diagrams, markers, gradients, filters, and labels.
 *  Explicitly excludes script, image, feImage, animate*, set, handler, etc. */
export const SVG_TAGS = new Set([
  "svg",
  "g",
  "defs",
  "symbol",
  "use",
  "title",
  "desc",
  "metadata",
  "switch",
  "foreignobject",
  "path",
  "rect",
  "circle",
  "ellipse",
  "line",
  "polyline",
  "polygon",
  "text",
  "tspan",
  "textpath",
  "marker",
  "clippath",
  "mask",
  "lineargradient",
  "radialgradient",
  "stop",
  "pattern",
  "filter",
  "feblend",
  "fecolormatrix",
  "fecomponenttransfer",
  "fecomposite",
  "feconvolvematrix",
  "fediffuselighting",
  "fedisplacementmap",
  "fedropshadow",
  "feflood",
  "fefunca",
  "fefuncb",
  "fefuncg",
  "fefuncr",
  "fegaussianblur",
  "femerge",
  "femergenode",
  "femorphology",
  "feoffset",
  "fepointlight",
  "fespecularlighting",
  "fespotlight",
  "fetile",
  "feturbulence",
  "a",
  "style",
]);

/** Safe HTML tags allowed inside SVG ``<foreignObject>`` labels. */
export const HTML_TAGS = new Set([
  "div",
  "span",
  "p",
  "br",
  "b",
  "i",
  "u",
  "s",
  "em",
  "strong",
  "small",
  "sub",
  "sup",
  "code",
  "pre",
  "del",
  "ins",
  "mark",
  "ul",
  "ol",
  "li",
  "dl",
  "dt",
  "dd",
  "table",
  "thead",
  "tbody",
  "tfoot",
  "tr",
  "th",
  "td",
  "blockquote",
  "hr",
  "a",
  "h1",
  "h2",
  "h3",
  "h4",
  "h5",
  "h6",
  "center",
  "kbd",
  "abbr",
  "q",
  "samp",
  "var",
]);

/** Safe MathML tags allowed when Mermaid renders KaTeX math inside labels. */
export const MATH_TAGS = new Set([
  "math",
  "semantics",
  "mrow",
  "mi",
  "mo",
  "mn",
  "ms",
  "mtext",
  "mspace",
  "msup",
  "msub",
  "msubsup",
  "mfrac",
  "msqrt",
  "mroot",
  "mstyle",
  "mpadded",
  "mphantom",
  "menclose",
  "mover",
  "munder",
  "munderover",
  "mtable",
  "mtr",
  "mtd",
  "mlabeledtr",
  "merror",
]);

/** Attributes always stripped regardless of tag (in addition to all ``on*`` handlers). */
export const FORBIDDEN_ATTRS = new Set([
  "src",
  "srcdoc",
  "srcset",
  "formaction",
  "action",
  "ping",
  "poster",
  "background",
  "dynsrc",
  "lowsrc",
  "data",
  "xlink:actuate",
  "xlink:show",
  "xlink:role",
  "xlink:arcrole",
]);

/** Whether a fenced code block language tag selects Mermaid rendering. */
export function isMermaidLang(lang: string | undefined): boolean {
  return lang?.trim().toLowerCase() === "mermaid";
}

/** Resolve whether the dashboard is currently showing the dark theme from
 *  ``<html data-theme>`` and the system ``prefers-color-scheme: dark`` media query. */
export function resolveDarkTheme(dataTheme: string | null, prefersDark: boolean): boolean {
  if (dataTheme === "dark") return true;
  if (dataTheme === "light") return false;
  return prefersDark;
}

export function isSafeFragmentHref(value: string): boolean {
  return SAFE_FRAGMENT_HREF.test(value.trim());
}

export function isSafeLinkHref(value: string): boolean {
  return SAFE_LINK_HREF.test(value.trim());
}

function decodeCssEscapes(css: string): string {
  return css
    .replace(/\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?/g, (_, hex: string) => {
      const code = Number.parseInt(hex, 16);
      return Number.isFinite(code) && code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : "";
    })
    .replace(/\\([^\r\n\f])/g, "$1");
}

function unquoteCssUrl(raw: string): string {
  const s = raw.trim();
  if ((s.startsWith('"') && s.endsWith('"')) || (s.startsWith("'") && s.endsWith("'"))) {
    return s.slice(1, -1).trim();
  }
  return s;
}

function hasBannedCssConstruct(css: string): boolean {
  const clean = css.replace(/\/\*[\s\S]*?\*\//g, "");
  if (/@import\b|expression\s*\(|behavior\s*:|-moz-binding\s*:|(?:java|vb)script\s*:|(?:-webkit-)?image-set\s*\(/i.test(clean)) {
    return true;
  }
  const urlRe = /url\s*\(([^)]*)\)/gi;
  let match: RegExpExecArray | null;
  while ((match = urlRe.exec(clean)) !== null) {
    if (!isSafeFragmentHref(unquoteCssUrl(match[1]))) return true;
  }
  return false;
}

/** Sanitize CSS inside a Mermaid ``<style>`` element or ``style``/paint attribute.
 *  Keeps local ``url(#id)`` references Mermaid uses for markers and filters, and strips
 *  ``@import``, external/data ``url(...)``, ``image-set(...)``, ``expression(...)``,
 *  ``behavior``, and ``-moz-binding``. Rejects the block if backslash escapes conceal
 *  any banned construct. */
export function sanitizeCssText(css: string): string {
  let out = css.replace(/\/\*[\s\S]*?\*\//g, "");
  out = out.replace(/@import\b[^;}\n]*(?:;|$)/gi, "");
  out = out.replace(/url\s*\(([^)]*)\)/gi, (full, inner: string) => {
    const target = unquoteCssUrl(inner);
    return isSafeFragmentHref(target) ? full : "none";
  });
  out = out.replace(/(?:-webkit-)?image-set\s*\(/gi, "none(");
  out = out.replace(/expression\s*\(/gi, "none(");
  out = out.replace(/(?:java|vb)script\s*:/gi, "none:");
  out = out.replace(/\b(?:behavior|-moz-binding)\s*:[^;{}]*/gi, "");
  // Guard against backslash-escape obfuscation (e.g. ``\75rl(https://...)``).
  if (hasBannedCssConstruct(decodeCssEscapes(out))) return "";
  return out;
}

export interface AttrLike {
  name: string;
  value: string;
}

export interface NodeLike {
  nodeType: number;
  remove(): void;
}

export interface ElementLike extends NodeLike {
  localName: string;
  namespaceURI: string | null;
  attributes: ArrayLike<AttrLike>;
  childNodes: ArrayLike<NodeLike>;
  textContent: string | null;
  removeAttribute(name: string): void;
  setAttribute(name: string, value: string): void;
}

function isAllowedElement(el: ElementLike): boolean {
  const tag = el.localName.toLowerCase();
  if (el.namespaceURI === SVG_NS) return SVG_TAGS.has(tag);
  if (el.namespaceURI === HTML_NS || el.namespaceURI === null) return HTML_TAGS.has(tag);
  if (el.namespaceURI === MATH_NS) return MATH_TAGS.has(tag);
  return false;
}

function sanitizeElement(el: ElementLike): void {
  const tag = el.localName.toLowerCase();
  const isAnchor = tag === "a";
  let externalLink = false;

  for (const attr of Array.from(el.attributes)) {
    const name = attr.name;
    const lname = name.toLowerCase();
    const val = attr.value;

    if (lname.startsWith("on") || FORBIDDEN_ATTRS.has(lname) || lname === "target" || lname === "rel") {
      el.removeAttribute(name);
      continue;
    }

    if (lname === "href" || lname === "xlink:href") {
      if (isAnchor) {
        const trimmed = val.trim();
        if (!isSafeLinkHref(trimmed)) {
          el.removeAttribute(name);
        } else {
          el.setAttribute(name, trimmed);
          if (!trimmed.startsWith("#")) externalLink = true;
        }
      } else if (!isSafeFragmentHref(val)) {
        el.removeAttribute(name);
      }
      continue;
    }

    if (lname === "style") {
      const cleaned = sanitizeCssText(val).trim();
      if (cleaned) el.setAttribute(name, cleaned);
      else el.removeAttribute(name);
      continue;
    }

    if (/url\s*\(|\/\*|\\/i.test(val) && hasBannedCssConstruct(decodeCssEscapes(val))) {
      const cleaned = sanitizeCssText(val).trim();
      if (cleaned) el.setAttribute(name, cleaned);
      else el.removeAttribute(name);
    }
  }

  if (isAnchor && externalLink) {
    el.setAttribute("target", "_blank");
    el.setAttribute("rel", "noreferrer noopener");
  }

  if (tag === "style" && el.namespaceURI === SVG_NS) {
    el.textContent = sanitizeCssText(el.textContent ?? "");
    return;
  }

  for (const child of Array.from(el.childNodes)) {
    if (child.nodeType === 3) continue; // TEXT_NODE
    if (child.nodeType !== 1) {
      child.remove(); // comments, processing instructions
      continue;
    }
    const childEl = child as ElementLike;
    if (!isAllowedElement(childEl)) {
      childEl.remove();
      continue;
    }
    sanitizeElement(childEl);
  }
}

/** Sanitize a parsed ``<svg>`` root element in place. Returns false if ``root`` is not an
 *  SVG ``<svg>`` element. */
export function sanitizeSvgTree(root: ElementLike): boolean {
  if (root.namespaceURI !== SVG_NS || root.localName.toLowerCase() !== "svg") return false;
  sanitizeElement(root);
  return true;
}

/** Parse Mermaid's SVG output in an inert HTML document and sanitize the resulting
 *  ``<svg>`` tree before it can be imported into the live DOM. */
export function sanitizeMermaidSvg(svgText: string): SVGSVGElement | null {
  const doc = new DOMParser().parseFromString(svgText, "text/html");
  const svg = doc.body.querySelector("svg");
  if (!svg || svg.namespaceURI !== SVG_NS) return null;
  return sanitizeSvgTree(svg as unknown as ElementLike) ? (svg as unknown as SVGSVGElement) : null;
}

/** Rewrite a unique diagram id prefix (e.g. ``am-mermaid-1``) to ``toId`` without
 *  clobbering longer ids that share the prefix (e.g. ``am-mermaid-10``). */
export function retargetSvgIds(svgHtml: string, fromId: string, toId: string): string {
  if (!fromId || fromId === toId) return svgHtml;
  const escaped = fromId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return svgHtml.replace(new RegExp(`${escaped}(?!\\d)`, "g"), toId);
}

/** Small bounded LRU cache for rendered diagrams. */
export class MermaidCache<T> {
  private readonly max: number;
  private readonly map = new Map<string, T>();

  constructor(max = 100) {
    this.max = max;
  }

  get(key: string): T | undefined {
    const val = this.map.get(key);
    if (val === undefined) return undefined;
    this.map.delete(key);
    this.map.set(key, val);
    return val;
  }

  set(key: string, value: T): void {
    if (this.map.has(key)) this.map.delete(key);
    this.map.set(key, value);
    if (this.map.size > this.max) {
      const oldest = this.map.keys().next().value;
      if (oldest !== undefined) this.map.delete(oldest);
    }
  }

  get size(): number {
    return this.map.size;
  }
}
