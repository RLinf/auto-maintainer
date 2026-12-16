// Pure helpers for extracting the target review thread's identifying context on
// ``thread.reply`` proposals. Kept free of JSX and package imports so unit tests run
// directly in Node.

export interface ThreadContextData {
  comment_id?: number | null;
  path?: string | null;
  line?: number | null;
  author?: string | null;
  excerpt?: string | null;
  url?: string | null;
}

export interface ThreadReplyLike {
  thread?: ThreadContextData | null;
  action?: {
    action?: {
      kind?: string;
      discriminator?: string;
      payload?: Record<string, unknown>;
    } | null;
  } | null;
}

export interface ThreadReplyContext {
  finding: string;
  commentId: number | null;
  path: string;
  line: number | null;
  location: string;
  author: string;
  excerpt: string;
  url: string;
}

function nonEmpty(v: unknown): string {
  return typeof v === "string" ? v.trim() : "";
}

function posInt(v: unknown): number | null {
  return typeof v === "number" && Number.isInteger(v) && v > 0 ? v : null;
}

function safeHttpUrl(v: unknown): string {
  const s = nonEmpty(v);
  return /^https?:\/\//i.test(s) ? s : "";
}

/** Resolve the target review thread's identifying context for a ``thread.reply`` proposal. */
export function threadReplyContext(proposal: ThreadReplyLike): ThreadReplyContext | null {
  const action = proposal.action?.action;
  if (!action || action.kind !== "thread.reply") return null;
  const payload = action.payload ?? {};
  const thread = proposal.thread ?? null;
  const finding = nonEmpty(action.discriminator);
  const commentId = posInt(thread?.comment_id) ?? posInt(payload.comment_id);
  const path = nonEmpty(thread?.path) || nonEmpty(payload.path);
  const line = posInt(thread?.line) ?? posInt(payload.line);
  const location = path ? (line != null ? `${path}:${line}` : path) : "";
  const author = nonEmpty(thread?.author) || nonEmpty(payload.author);
  const excerpt = nonEmpty(thread?.excerpt) || nonEmpty(payload.excerpt);
  const url = safeHttpUrl(thread?.url) || safeHttpUrl(payload.url);
  if (!finding && commentId == null && !location && !author && !excerpt && !url) return null;
  return { finding, commentId, path, line, location, author, excerpt, url };
}

/** Searchable text for a ``thread.reply`` proposal's target comment (finding, file/line, author, comment id, excerpt). */
export function threadReplySearchText(proposal: ThreadReplyLike): string {
  const ctx = threadReplyContext(proposal);
  if (!ctx) return "";
  return [ctx.finding, ctx.location, ctx.author, ctx.commentId != null ? `#${ctx.commentId}` : "", ctx.excerpt].filter(Boolean).join(" ");
}
