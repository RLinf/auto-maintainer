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
      repo?: string;
      number?: number | null;
      discriminator?: string;
      payload?: Record<string, unknown>;
    } | null;
  } | null;
}

export interface ThreadReplyGroupable extends ThreadReplyLike {
  id: string;
  state?: string;
  can_decide?: boolean;
}

export type ProposalGroupEntry<T extends ThreadReplyGroupable> =
  | { kind: "single"; proposal: T }
  | {
      kind: "thread_reply_batch";
      key: string;
      repo: string;
      number: number;
      proposals: T[];
    };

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

function threadReplyBatchKey(proposal: ThreadReplyGroupable): { key: string; repo: string; number: number } | null {
  if (proposal.state !== "pending") return null;
  const action = proposal.action?.action;
  if (!action || action.kind !== "thread.reply") return null;
  const repo = nonEmpty(action.repo);
  const number = typeof action.number === "number" && Number.isInteger(action.number) ? action.number : null;
  if (!repo || number == null) return null;
  return { key: `${repo}#${number}`, repo, number };
}

/** Group 2+ pending ``thread.reply`` proposals targeting the same PR into one batch entry
 *  at the position of the first member, leaving single replies and other kinds ungrouped. */
export function groupThreadReplyProposals<T extends ThreadReplyGroupable>(proposals: readonly T[]): ProposalGroupEntry<T>[] {
  const buckets = new Map<string, { repo: string; number: number; items: T[] }>();
  for (const proposal of proposals) {
    const info = threadReplyBatchKey(proposal);
    if (!info) continue;
    const existing = buckets.get(info.key);
    if (existing) existing.items.push(proposal);
    else buckets.set(info.key, { repo: info.repo, number: info.number, items: [proposal] });
  }
  const emitted = new Set<string>();
  const out: ProposalGroupEntry<T>[] = [];
  for (const proposal of proposals) {
    const info = threadReplyBatchKey(proposal);
    const bucket = info ? buckets.get(info.key) : undefined;
    if (info && bucket && bucket.items.length >= 2) {
      if (!emitted.has(info.key)) {
        emitted.add(info.key);
        out.push({
          kind: "thread_reply_batch",
          key: `thread-reply-batch:${info.key}`,
          repo: bucket.repo,
          number: bucket.number,
          proposals: bucket.items,
        });
      }
      continue;
    }
    out.push({ kind: "single", proposal });
  }
  return out;
}

/** Whether a ``thread.reply`` proposal in a batch can be selected and decided by the viewer. */
export function isDecidableThreadReply(proposal: ThreadReplyGroupable): boolean {
  return proposal.state === "pending" && proposal.can_decide !== false;
}

/** Selected proposal ids in a batch: every pending decidable item is selected by default
 *  unless explicitly present in ``unchecked``. */
export function selectedThreadReplyIds<T extends ThreadReplyGroupable>(
  proposals: readonly T[],
  unchecked: ReadonlySet<string>,
): string[] {
  return proposals.filter((p) => isDecidableThreadReply(p) && !unchecked.has(p.id)).map((p) => p.id);
}

/** Toggle one item's unchecked state without mutating the input set. */
export function toggleThreadReplySelected(unchecked: ReadonlySet<string>, id: string): Set<string> {
  const next = new Set(unchecked);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

/** Toggle all decidable items in a batch: deselect all when every item is selected, else select all. */
export function toggleAllThreadReplies(unchecked: ReadonlySet<string>, decidableIds: readonly string[]): Set<string> {
  const next = new Set(unchecked);
  if (!decidableIds.length) return next;
  const allSelected = decidableIds.every((id) => !next.has(id));
  for (const id of decidableIds) {
    if (allSelected) next.add(id);
    else next.delete(id);
  }
  return next;
}
