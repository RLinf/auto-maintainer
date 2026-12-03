// Pure helpers for text selection, scroll-following, panel resize gestures, and code
// copying in conversation views. Kept free of React and imports so tests can run them
// directly in Node.

export interface ScrollMetrics {
  scrollHeight: number;
  scrollTop: number;
  clientHeight: number;
}

export interface SelectionNodeLike {
  contains(other: unknown): boolean;
}

export interface SelectionRangeLike {
  commonAncestorContainer?: unknown;
  intersectsNode?(node: unknown): boolean;
}

export interface SelectionLike {
  isCollapsed: boolean;
  anchorNode: unknown;
  focusNode: unknown;
  rangeCount: number;
  getRangeAt(index: number): SelectionRangeLike;
}

/** Whether ``el`` is within ``threshold`` pixels of its bottom edge. */
export function isNearBottom(el: ScrollMetrics, threshold = 48): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight < threshold;
}

/** Whether a non-collapsed text selection currently intersects ``el``. */
export function hasSelectionInside(
  el: SelectionNodeLike,
  selection: SelectionLike | null = typeof window !== "undefined" ? window.getSelection() : null,
): boolean {
  if (!selection || selection.isCollapsed) return false;
  if (selection.anchorNode && el.contains(selection.anchorNode)) return true;
  if (selection.focusNode && el.contains(selection.focusNode)) return true;
  for (let i = 0; i < selection.rangeCount; i++) {
    const range = selection.getRangeAt(i);
    if (typeof range.intersectsNode === "function" && range.intersectsNode(el)) return true;
    if (range.commonAncestorContainer && el.contains(range.commonAncestorContainer)) return true;
  }
  return false;
}

/** Whether ``useFollowBottom`` may move ``el.scrollTop`` to the bottom right now.
 *  Skips scrolling while the reader has a pointer down inside ``el`` (drag-selecting or
 *  dragging a scrollbar), holds a non-collapsed text selection touching ``el``, scrolled
 *  away from the bottom, or is already at the bottom. */
export function shouldFollowBottom(
  el: ScrollMetrics & SelectionNodeLike,
  following: boolean,
  selecting: boolean,
  selection: SelectionLike | null = typeof window !== "undefined" ? window.getSelection() : null,
): boolean {
  if (!following || selecting) return false;
  if (hasSelectionInside(el, selection)) return false;
  return el.scrollHeight - el.scrollTop - el.clientHeight > 1;
}

export type ResizeGesture = "wait" | "resize" | "cancel";

/** Decide whether pointer motion on a panel's left edge should start resizing.
 *  Small motions wait; vertical drags cancel so selecting text near the edge does not
 *  hijack the pointer; horizontal drags past ``threshold`` begin resizing. */
export function resizeGestureAction(dx: number, dy: number, threshold = 4): ResizeGesture {
  const ax = Math.abs(dx);
  const ay = Math.abs(dy);
  if (ax < threshold && ay < threshold) return "wait";
  return ax >= ay ? "resize" : "cancel";
}

/** Clamp a side panel's dragged width between ``min`` and all but a 48px strip of the viewport. */
export function clampPanelWidth(clientX: number, viewportWidth: number, min: number): number {
  return Math.round(Math.min(viewportWidth - 48, Math.max(min, viewportWidth - 12 - clientX)));
}

/** Strip the single trailing newline ``marked`` appends to fenced code blocks so pasting
 *  a copied shell command into a terminal does not run it immediately. */
export function codeBlockCopyText(text: string): string {
  return text.endsWith("\n") ? text.slice(0, -1) : text;
}
