// Lazy-loaded Mermaid diagram renderer for Markdown ``mermaid`` code blocks.
// Mermaid is loaded dynamically on first diagram so pages without diagrams never pay
// its bundle cost. Diagrams render under ``securityLevel: "strict"``, with ``themeCSS``
// and ``dompurifyConfig`` locked in ``secure``, and the SVG output passes through
// ``sanitizeMermaidSvg`` before being imported into the DOM via ``document.importNode``.

import type { Mermaid } from "mermaid";
import { useEffect, useRef, useState } from "react";
import { codeBlockCopyText } from "./chatSelection";
import { CopyButton } from "./copy";
import { useT } from "./i18n";
import {
  MermaidCache,
  resolveDarkTheme,
  retargetSvgIds,
  sanitizeMermaidSvg,
} from "./mermaidSanitize";

const MERMAID_FONT = 'ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans SC", sans-serif';
const SECURE_KEYS = [
  "secure",
  "securityLevel",
  "startOnLoad",
  "maxTextSize",
  "suppressErrorRendering",
  "maxEdges",
  "themeCSS",
  "dompurifyConfig",
  "fontFamily",
];

interface CachedDiagram {
  id: string;
  svg: string;
}

const cache = new MermaidCache<CachedDiagram>(100);
let mermaidPromise: Promise<Mermaid> | null = null;
let initializedTheme: "dark" | "default" | null = null;
let renderQueue: Promise<void> = Promise.resolve();
let nextDiagramSeq = 0;

function loadMermaid(): Promise<Mermaid> {
  if (!mermaidPromise) {
    mermaidPromise = import("mermaid")
      .then((mod) => mod.default)
      .catch((err) => {
        mermaidPromise = null;
        throw err;
      });
  }
  return mermaidPromise;
}

function nextId(): string {
  return `am-mermaid-${++nextDiagramSeq}`;
}

function enqueueRender<T>(task: () => Promise<T>): Promise<T> {
  const run = renderQueue.then(task, task);
  renderQueue = run.then(
    () => undefined,
    () => undefined,
  );
  return run;
}

async function renderDiagramSvg(
  source: string,
  dark: boolean,
  isCancelled: () => boolean,
): Promise<SVGSVGElement> {
  const theme = dark ? "dark" : "default";
  const cacheKey = `${theme}\0${source}`;
  const cached = cache.get(cacheKey);
  if (cached) {
    const svg = sanitizeMermaidSvg(retargetSvgIds(cached.svg, cached.id, nextId()));
    if (svg) return svg;
  }

  return enqueueRender(async () => {
    if (isCancelled()) throw new Error("cancelled");
    const hit = cache.get(cacheKey);
    if (hit) {
      const svg = sanitizeMermaidSvg(retargetSvgIds(hit.svg, hit.id, nextId()));
      if (svg) return svg;
    }

    const mermaid = await loadMermaid();
    if (isCancelled()) throw new Error("cancelled");

    if (initializedTheme !== theme) {
      mermaid.initialize({
        startOnLoad: false,
        securityLevel: "strict",
        suppressErrorRendering: true,
        maxTextSize: 50_000,
        maxEdges: 500,
        theme,
        fontFamily: MERMAID_FONT,
        secure: SECURE_KEYS,
      });
      initializedTheme = theme;
    }

    const id = nextId();
    const { svg: rawSvg } = await mermaid.render(id, source);
    const sanitized = sanitizeMermaidSvg(rawSvg);
    if (!sanitized) throw new Error("Mermaid did not produce a valid SVG diagram.");
    cache.set(cacheKey, { id, svg: sanitized.outerHTML });
    return sanitized;
  });
}

function readDarkTheme(): boolean {
  if (typeof document === "undefined") return false;
  const attr = document.documentElement.getAttribute("data-theme");
  const prefersDark =
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches;
  return resolveDarkTheme(attr, prefersDark);
}

function useDarkTheme(): boolean {
  const [dark, setDark] = useState<boolean>(readDarkTheme);
  useEffect(() => {
    const update = () => setDark(readDarkTheme());
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
    const mq =
      typeof window !== "undefined" && typeof window.matchMedia === "function"
        ? window.matchMedia("(prefers-color-scheme: dark)")
        : null;
    mq?.addEventListener("change", update);
    update();
    return () => {
      observer.disconnect();
      mq?.removeEventListener("change", update);
    };
  }, []);
  return dark;
}

/** A fenced ``mermaid`` code block rendered as an SVG diagram, with a Source toggle
 *  and fallback to the raw code block when Mermaid cannot parse the diagram. */
export function MermaidDiagram({ code }: { code: string }) {
  const t = useT();
  const dark = useDarkTheme();
  const source = codeBlockCopyText(code);
  const trimmed = source.trim();
  const [svg, setSvg] = useState<SVGSVGElement | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showSource, setShowSource] = useState(false);
  const hostRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!trimmed) {
      setSvg(null);
      setError(null);
      return;
    }
    let cancelled = false;
    setError(null);
    void renderDiagramSvg(trimmed, dark, () => cancelled).then(
      (node) => {
        if (cancelled) return;
        setSvg(node);
        setError(null);
      },
      (err: unknown) => {
        if (cancelled) return;
        setSvg(null);
        setError(err instanceof Error ? err.message : String(err));
      },
    );
    return () => {
      cancelled = true;
    };
  }, [trimmed, dark]);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    if (svg && !showSource) {
      host.replaceChildren(document.importNode(svg, true));
    } else {
      host.replaceChildren();
    }
  }, [svg, showSource]);

  const showingDiagram = svg !== null && !showSource;

  return (
    <div className="md-code-wrap md-mermaid-wrap">
      <div className="md-code-bar">
        <span className="md-code-lang">mermaid</span>
        <div className="md-mermaid-actions">
          {svg && (
            <button
              type="button"
              className="copy-btn md-mermaid-toggle"
              onClick={() => setShowSource((v) => !v)}
              aria-pressed={showSource}
            >
              {showSource ? t("Show diagram") : t("Show source")}
            </button>
          )}
          <CopyButton text={source} className="md-code-copy" showLabel />
        </div>
      </div>
      {showingDiagram ? (
        <div className="md-mermaid" ref={hostRef} />
      ) : (
        <>
          {error && (
            <div className="md-mermaid-error" title={error}>
              {t("Could not render Mermaid diagram.")}
            </div>
          )}
          <pre className="md-code" data-lang="mermaid">
            <code>{code}</code>
          </pre>
        </>
      )}
    </div>
  );
}
