// A proposal as the maintainer decides it: exactly what will happen, shown the way it
// will look (a review as GitHub renders it, its comments under the lines they are
// about, a script to run, a diff to push), editable before approval. One main button
// says what approving does. Used by the inbox, the home feed, the agent panel, and the
// job view.

import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { unwatchAction, watchAction } from "./events";
import { api, type AgentJob, type PostLanguageChoice, type ProposalWithAction } from "./api";
import { AgentPicker, useAgentChoice } from "./agentPicker";
import { Diff, ErrorBox, FinalText, issuePath, prPath, RejectButton, Status, useAct, When } from "./components";
import { useMe } from "./data";
import { CommentOnDiff, parseDiff, usePrDiff } from "./diffview";
import { useT } from "./i18n";
import { fixableFindings } from "./prActions";
import { Icon } from "./icons";
import { Markdown } from "./markdown";
import { openJob } from "./openJob";
import {
  isDecidableThreadReply,
  selectedThreadReplyIds,
  threadReplyContext,
  toggleAllThreadReplies,
  toggleThreadReplySelected,
} from "./proposalThread";
import { MenuItem, Popover, useToast } from "./ui";
import {
  detectTextLanguage,
  LANGUAGE_CODE_LABEL,
  LANGUAGE_NAME,
  TranslationBar,
  TranslationPlaceholder,
  useAutoTranslateAction,
} from "./translate";
import { ConnectGitHub } from "./connectGitHub";

export const PROPOSAL_KEYS = [["proposals"], ["service"], ["pr"], ["prs"], ["issue"], ["issues"], ["repos"], ["audit"], ["work"], ["job"]];

/** Kinds a maintainer may approve as themselves, with their own GitHub account. */
const AS_ME = new Set(["review.post", "thread.reply", "pr.fix", "issue.comment", "issue.label", "issue.edit"]);

/** Kinds whose prose can be displayed in the user's language and posted in an independent language. */
const TRANSLATABLE_BODY = new Set([
  "review.post",
  "review.update",
  "thread.reply",
  "comment.upsert",
  "pr.nudge",
  "pr.convert_to_draft",
  "pr.close",
  "issue.comment",
]);

/** Kinds whose ``body`` is Markdown posted on GitHub. */
const POSTED_BODY = new Set([
  "review.post",
  "review.update",
  "thread.reply",
  "comment.upsert",
  "pr.nudge",
  "pr.convert_to_draft",
  "pr.close",
  "issue.comment",
  "issue.edit",
  "pr.merge",
  "pr.fix",
  "pr.edit",
  "code.update",
]);

export interface InlineComment {
  path: string;
  line: number;
  start_line?: number | null;
  side?: string;
  body: string;
}

/** How a notice names an action: what it does, and on which PR. */
export function actionTitle(kind: string, number: number | null | undefined, t: (s: string) => string): string {
  return `${t(KIND_LABELS[kind] ?? kind)}${number ? ` · #${number}` : ""}`;
}

const KIND_LABELS: Record<string, string> = {
  "label.apply": "Apply labels",
  "label.ci_gate": "Apply the CI gate label",
  "review.post": "Post a review",
  "review.update": "Update a review",
  "thread.reply": "Reply in a thread",
  "comment.upsert": "Post a comment",
  "ci.rerun_failed": "Rerun failed CI",
  "pr.request_reviewers": "Request reviewers",
  "pr.update_branch": "Update the branch",
  "pr.approve": "Approve the PR",
  "ci.approve_run": "Approve and run CI",
  "pr.merge": "Merge",
  "pr.nudge": "Nudge the author",
  "pr.fix": "Open a fix PR",
  "pr.convert_to_draft": "Convert to draft",
  "pr.close": "Close the PR",
  "pr.edit": "Edit the PR",
  "issue.label": "Label an issue",
  "issue.comment": "Comment on an issue",
  "issue.edit": "Edit the issue",
  "lab.run": "Run a lab test",
  "lab.reproduce": "Reproduce on a test machine",
  "lab.review": "Test during reviews on a test machine",
  "memory.commit": "Commit to memory",
  "memory.change": "Change memory",
  "code.pr": "Open a service PR",
  "code.update": "Update a service PR",
  "code.merge": "Merge a service PR",
  "service.deploy": "Deploy the service",
  notify: "Send a notification",
};

export function kindLabel(kind: string): string {
  return KIND_LABELS[kind] ?? kind;
}

function str(v: unknown): string {
  return typeof v === "string" ? v : "";
}

interface DraftFinding {
  id: string;
  severity: string;
  title: string;
  path?: string | null;
  line?: number | null;
}

function draftFindings(result: unknown): DraftFinding[] {
  if (!result || typeof result !== "object") return [];
  const r = result as { findings?: unknown; new_findings?: unknown };
  const raw = Array.isArray(r.findings)
    ? r.findings
    : Array.isArray(r.new_findings)
      ? r.new_findings
      : [];
  const out: DraftFinding[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const f = item as Record<string, unknown>;
    const id = str(f.id).trim();
    if (!id) continue;
    out.push({
      id,
      severity: str(f.severity) || "minor",
      title: str(f.title) || id,
      path: typeof f.path === "string" ? f.path : null,
      line: typeof f.line === "number" ? f.line : null,
    });
  }
  return out;
}

function FindingSelector({
  findings,
  busy,
  onApply,
  onPendingChange,
}: {
  findings: DraftFinding[];
  busy: boolean;
  onApply: (keepIds: string[]) => void;
  onPendingChange?: (pending: boolean) => void;
}) {
  const t = useT();
  const idsKey = findings.map((f) => f.id).join(",");
  const [kept, setKept] = useState<string[]>(() => findings.map((f) => f.id));
  useEffect(() => {
    setKept(findings.map((f) => f.id));
  }, [idsKey]);
  const keptSet = useMemo(() => new Set(kept), [kept]);
  const blockingIds = useMemo(
    () => findings.filter((f) => f.severity === "critical" || f.severity === "major").map((f) => f.id),
    [findings],
  );
  const changed = kept.length !== findings.length;
  useEffect(() => {
    onPendingChange?.(changed);
    return () => onPendingChange?.(false);
  }, [changed, onPendingChange]);
  const hasAdvisory = blockingIds.length < findings.length;

  const toggle = (id: string) => {
    setKept((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  return (
    <div
      className="stack"
      style={{
        gap: 6,
        padding: "8px 10px",
        border: "1px solid var(--line)",
        borderRadius: 8,
        background: "var(--surface-2, var(--bg-soft, transparent))",
      }}
    >
      <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        <span className="small muted" style={{ fontWeight: 600 }}>
          {t("Select findings to publish")} ({kept.length}/{findings.length})
        </span>
        {hasAdvisory && (
          <button
            type="button"
            className="ghost sm"
            disabled={busy}
            onClick={() => setKept(blockingIds)}
          >
            {t("Blocking only (Critical / Major)")}
          </button>
        )}
        {changed && (
          <button
            type="button"
            className="ghost sm"
            disabled={busy}
            onClick={() => setKept(findings.map((f) => f.id))}
          >
            {t("Select all")}
          </button>
        )}
        {changed && (
          <button
            type="button"
            className="primary sm right"
            disabled={busy}
            onClick={() => onApply(kept)}
          >
            <Icon name="check" size={12} />
            {busy ? t("Applying…") : t("Apply selection")}
          </button>
        )}
      </div>
      {changed && (
        <span className="small" style={{ color: "var(--warn)" }}>
          {t("Click Apply selection to update the table, body, and inline comments below.")}
        </span>
      )}
      <div className="stack" style={{ gap: 4 }}>
        {findings.map((f) => {
          const isBlocking = f.severity === "critical" || f.severity === "major";
          const checked = keptSet.has(f.id);
          return (
            <label
              key={f.id}
              className="row small"
              style={{
                gap: 6,
                alignItems: "center",
                cursor: "pointer",
                opacity: checked ? 1 : 0.55,
              }}
            >
              <input
                type="checkbox"
                checked={checked}
                disabled={busy}
                onChange={() => toggle(f.id)}
              />
              <span className="mono">{f.id}</span>
              <span className={`pill ${isBlocking ? "status-warn" : ""}`} style={{ fontSize: "0.72rem", padding: "1px 6px" }}>
                {f.severity}
              </span>
              <span style={{ textDecoration: checked ? "none" : "line-through" }}>{f.title}</span>
              {f.path && (
                <span className="mono muted" style={{ fontSize: "0.75rem" }}>
                  {f.path}
                  {f.line != null ? `:${f.line}` : ""}
                </span>
              )}
            </label>
          );
        })}
      </div>
    </div>
  );
}

function list(v: unknown): string[] {
  return Array.isArray(v) ? v.map(String) : [];
}

/** Compact line-based diff for issue.edit previews (shows only changed lines + 1 context line). */
function simpleLineDiff(before: string, after: string): string {
  const a = before.split(/\r?\n/);
  const b = after.split(/\r?\n/);
  const out: string[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      i++;
      j++;
      continue;
    }
    // Look ahead for the next matching line (insertion / deletion / replacement)
    let matched = false;
    for (let look = 1; look <= 4 && !matched; look++) {
      if (j + look < b.length && i < a.length && a[i] === b[j + look]) {
        if (i > 0) out.push(` ${a[i - 1]}`);
        for (let k = 0; k < look; k++) out.push(`+${b[j + k]}`);
        if (i < a.length) out.push(` ${a[i]}`);
        out.push("---");
        j += look;
        matched = true;
      } else if (i + look < a.length && j < b.length && a[i + look] === b[j]) {
        if (i > 0) out.push(` ${a[i - 1]}`);
        for (let k = 0; k < look; k++) out.push(`-${a[i + k]}`);
        if (j < b.length) out.push(` ${b[j]}`);
        out.push("---");
        i += look;
        matched = true;
      }
    }
    if (!matched) {
      if (i > 0 && (out.length === 0 || out[out.length - 1] === "---")) out.push(` ${a[i - 1]}`);
      if (i < a.length) {
        out.push(`-${a[i]}`);
        i++;
      }
      if (j < b.length) {
        out.push(`+${b[j]}`);
        j++;
      }
      if (i < a.length && j < b.length && a[i] === b[j]) {
        out.push(` ${a[i]}`);
        out.push("---");
      }
    }
  }
  if (out[out.length - 1] === "---") out.pop();
  return out.length ? `@@ issue body diff @@\n${out.join("\n")}` : "";
}

function readAsMe(): boolean {
  try {
    return localStorage.getItem("am.post-as-me") !== "0";
  } catch {
    return true;
  }
}

function saveAsMe(v: boolean) {
  try {
    localStorage.setItem("am.post-as-me", v ? "1" : "0");
  } catch {
    // the choice then lasts for this page only
  }
}

export function ProposalCard({
  proposal,
  compact = false,
  selected,
  onSelect,
  collapsed = false,
  onToggleCollapse,
}: {
  proposal: ProposalWithAction;
  compact?: boolean;
  selected?: boolean;
  onSelect?: () => void;
  collapsed?: boolean;
  onToggleCollapse?: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const me = useMe().data;
  const record = proposal.action;
  const action = record?.action;
  const payload = (action?.payload ?? {}) as Record<string, unknown>;
  const kind = action?.kind ?? "";
  const [editing, setEditing] = useState(false);
  // One-line actions (labels, reviewers, reruns) show in full even in compact lists.
  const short = !POSTED_BODY.has(kind) && kind !== "lab.reproduce" && !Array.isArray(payload.comments);
  const [expanded, setExpanded] = useState(!compact || short);
  const [raw, setRaw] = useState(false);
  const [body, setBody] = useState(str(payload.body));
  const [title, setTitle] = useState(str(payload.title));
  const [script, setScript] = useState(str(payload.script));
  const [setup, setSetup] = useState(str(payload.setup));
  const [brief, setBrief] = useState(str(payload.brief));
  const [steps, setSteps] = useState(list(payload.steps).join("\n"));
  const [comments, setComments] = useState<InlineComment[]>(Array.isArray(payload.comments) ? (payload.comments as InlineComment[]) : []);
  const [unappliedFindings, setUnappliedFindings] = useState(false);
  const [asMe, setAsMe] = useState(readAsMe);
  // Labels the reviewer leaves out of a label proposal before approving the rest.
  const [dropped, setDropped] = useState<string[]>([]);
  // The review's live view, where its conversation is, when it is the one open.
  const openedJob = useSearchParams()[0].get("job");
  // A revision from the conversation about the review replaces the draft; show it.
  useEffect(() => {
    if (editing) return;
    setBody(str(payload.body));
    setComments(Array.isArray(payload.comments) ? (payload.comments as InlineComment[]) : []);
  }, [payload.body, payload.comments, editing]);
  const isFix = kind === "pr.fix";
  const isNewPr = isFix && action?.number == null;
  const isDraftPr = isFix && payload.draft === true;
  // A PR's or issue's new title and description are set only by a person, as themselves.
  const isEdit = kind === "pr.edit" || kind === "issue.edit";
  const threadCtx = threadReplyContext(proposal);
  const hasThreadDetails = !!threadCtx && Boolean(threadCtx.location || threadCtx.author || threadCtx.commentId != null || threadCtx.url || threadCtx.excerpt);
  // A fork's held workflows are approved only by a person too, as themselves.
  const onlyAsMe = isEdit || kind === "ci.approve_run";
  // A fix, or a merge of the base branch, goes onto the PR's branch or as a PR into
  // it; one who cannot push to the branch (a fork that does not let them) opens a PR.
  const isMerge = isFix && !!str(payload.merge_ref);
  const cannotPush = proposal.can_push === false;
  const drafted = str(payload.target) || "pr";
  const [target, setTarget] = useState(cannotPush || isNewPr ? "pr" : drafted);
  const changedTarget = isFix && target !== drafted;
  const canAsMe = !!me?.can_post_as_me && AS_ME.has(kind);
  // An edit of a posted review is done by whoever posted it: GitHub lets only the author edit it.
  const reviewAuthor = kind === "review.update" ? str(payload.author) : "";
  const notTheAuthor = !!reviewAuthor && me?.login !== reviewAuthor;
  // A fix is pushed only by a person; the service's own account never pushes to a repository.
  const postAsMe = isFix || onlyAsMe || !!reviewAuthor || (canAsMe && asMe);
  const hasComments = Array.isArray(payload.comments) && (payload.comments as unknown[]).length > 0;
  const isTranslatable = TRANSLATABLE_BODY.has(kind) && typeof payload.body === "string" && str(payload.body).trim().length > 0;
  const repoPubLang: "en" | "zh" = (proposal.public_language ?? "en").toLowerCase().startsWith("zh") ? "zh" : "en";
  const [postLangOverride, setPostLangOverride] = useState<PostLanguageChoice | null>(null);
  const postLang: PostLanguageChoice = postLangOverride ?? me?.language_prefs?.post_language ?? "repo";
  const effectivePostLang: "en" | "zh" = postLang === "repo" ? repoPubLang : postLang;
  const payloadComments = useMemo(
    () => (Array.isArray(payload.comments) ? (payload.comments as InlineComment[]) : []),
    [payload.comments],
  );
  const tr = useAutoTranslateAction({
    actionId: action?.id ?? "",
    body: str(payload.body),
    comments: payloadComments.map((c) => c.body),
    enabled: isTranslatable && !collapsed && (!compact || expanded) && !editing && !raw,
  });
  const displayBody = tr.showingTranslation && tr.translatedBody !== null ? tr.translatedBody : str(payload.body);
  const displayComments = useMemo(
    () =>
      tr.showingTranslation && tr.translatedComments
        ? payloadComments.map((c, i) => ({ ...c, body: tr.translatedComments?.[i] ?? c.body }))
        : payloadComments,
    [payloadComments, tr.showingTranslation, tr.translatedComments],
  );
  const currentTextLang = useMemo(() => {
    if (!isTranslatable) return effectivePostLang;
    const textBody = editing ? body : str(payload.body);
    const textComments = editing ? comments.map((c) => c.body) : (Array.isArray(payload.comments) ? (payload.comments as InlineComment[]).map((c) => c.body) : []);
    return detectTextLanguage(textComments.length ? `${textBody}\n\x1e\n${textComments.join("\n\x1e\n")}` : textBody);
  }, [isTranslatable, effectivePostLang, editing, body, payload.body, comments, payload.comments]);
  const willTranslateOnPost = isTranslatable && currentTextLang !== effectivePostLang;
  const diff = usePrDiff(action?.repo ?? "", action?.number, expanded && !collapsed && hasComments);
  const files = useMemo(() => (diff.data ? parseDiff(diff.data.diff) : null), [diff.data]);

  const editedPayload = (): Record<string, unknown> => ({
    ...payload,
    ...(typeof payload.body === "string" ? { body } : {}),
    ...(Array.isArray(payload.comments) ? { comments } : {}),
    ...(isFix ? { title, target } : kind === "code.update" || isEdit ? { title } : {}),
    ...(dropped.length ? { labels: list(payload.labels).filter((l) => !dropped.includes(l)) } : {}),
    ...(kind === "lab.reproduce"
      ? str(payload.script)
        ? { script, setup }
        : str(payload.brief) || brief.trim()
          ? { brief }
          : {
              steps: steps
                .split("\n")
                .map((x) => x.trim())
                .filter(Boolean),
            }
      : {}),
  });
  const warningKey = proposal.warnings.join("\n");
  const recordStamp = `${record?.updated_at ?? ""}\n${record?.error ?? ""}\n${warningKey}`;
  const approvedStamp = useRef<string | null>(null);
  const approve = useAct(async (as?: boolean) => {
    const edited = editing || changedTarget || dropped.length ? editedPayload() : undefined;
    const mine = as ?? postAsMe;
    approvedStamp.current = recordStamp;
    // The approval returns before the action runs; the page says how it went.
    watchAction(proposal.action_id, actionTitle(kind, action?.number, t));
    try {
      return await api.post(`/api/proposals/${proposal.id}/approve`, {
        ...(edited ? { payload: edited } : {}),
        ...(mine ? { as_me: true } : {}),
        ...(isTranslatable ? { post_language: postLang } : {}),
      });
    } catch (e) {
      approvedStamp.current = null;
      unwatchAction(proposal.action_id);
      throw e;
    }
  }, PROPOSAL_KEYS);
  // When an approved proposal fails before writing (e.g. leak guard or refused push)
  // and returns to pending without unmounting this card, re-enable its controls.
  useEffect(() => {
    if (approve.isSuccess && proposal.state === "pending" && approvedStamp.current !== null && recordStamp !== approvedStamp.current) {
      approvedStamp.current = null;
      approve.reset();
    }
  }, [approve, proposal.state, recordStamp]);
  // Keeps the edits on the draft without posting it; posting later sends what was saved.
  const save = useAct(() => api.post(`/api/proposals/${proposal.id}/edit`, { payload: editedPayload() }), PROPOSAL_KEYS);
  const filterFindings = useAct(
    (keepIds: string[]) => api.post(`/api/proposals/${proposal.id}/findings`, { keep_ids: keepIds }),
    PROPOSAL_KEYS,
  );
  const reject = useAct((reason: string) => api.post(`/api/proposals/${proposal.id}/reject`, { reason }), PROPOSAL_KEYS);
  const reopen = useAct(() => api.post(`/api/proposals/${proposal.id}/reopen`, {}), PROPOSAL_KEYS);

  if (!action) return <div className="proposal muted">Action {proposal.action_id} is missing.</div>;
  const done = proposal.state !== "pending" || approve.isSuccess || reject.isSuccess;
  const canRecover = proposal.state === "failed" && isFix && !reopen.isSuccess;
  // The repository's maintainers decide every proposal; a reviewer, the ones they asked for.
  const decides = proposal.can_decide !== false;
  const requester = proposal.requester ?? proposal.requested_by;
  const editable = typeof payload.body === "string" || kind === "lab.reproduce" || (Array.isArray(payload.comments) && comments.length > 0);
  // The PR's owners change others' drafts on it, though only whoever decides posts.
  const edits = proposal.can_edit ?? decides;
  const editControls = editable && (
    <>
      {editing && (
        <button disabled={save.isPending} onClick={() => save.mutate(undefined, { onSuccess: () => setEditing(false) })}>
          <Icon name="check" size={14} />
          {save.isPending ? t("Saving…") : t("Save")}
        </button>
      )}
      {editing && isTranslatable && tr.translatedBody !== null && (
        <button
          type="button"
          className="ghost"
          title={t("Load the translated text into the editor; it will be translated into the chosen posting language when posted.")}
          onClick={() => {
            if (tr.translatedBody !== null) setBody(tr.translatedBody);
            if (tr.translatedComments) {
              setComments(comments.map((c, i) => ({ ...c, body: tr.translatedComments?.[i] ?? c.body })));
            }
          }}
        >
          <Icon name="globe" size={14} />
          {t("Edit from translation")}
        </button>
      )}
      <button
        className={editing ? "ghost" : ""}
        onClick={() => {
          if (editing) {
            // Discarding returns to what the draft holds now (saved edits included).
            setBody(str(payload.body));
            setTitle(str(payload.title));
            setScript(str(payload.script));
            setSetup(str(payload.setup));
            setBrief(str(payload.brief));
            setComments(Array.isArray(payload.comments) ? (payload.comments as InlineComment[]) : []);
          } else if (collapsed) {
            onToggleCollapse?.();
          }
          setExpanded(true);
          setRaw(false);
          setEditing(!editing);
        }}
      >
        {editing ? t("Discard edits") : t("Edit")}
      </button>
    </>
  );
  const talkJob = (kind === "review.post" || kind === "pr.fix" || kind === "pr.edit") && action.provenance?.job_id ? action.provenance.job_id : null;
  const discuss = talkJob && openedJob !== talkJob && (
    <button
      className="ghost"
      data-tour="draft-discuss"
      title={
        kind === "pr.fix" || kind === "pr.edit"
          ? t("Talk with the agent about this change: ask why, or have it change the diff")
          : t("Talk with the agent about this review: ask why, push back, or have it change the draft")
      }
      onClick={() => openJob(talkJob)}
    >
      <Icon name="message" size={14} />
      {t("Discuss")}
    </button>
  );
  const findings = fixableFindings(payload.result);
  const selectableFindings = useMemo(
    () => (kind === "review.post" ? draftFindings(payload.result) : []),
    [kind, payload.result],
  );
  const approveLabel = isEdit
    ? t("Set on the PR as me")
    : isFix
    ? target === "branch"
      ? isMerge
        ? t("Push the merge as me")
        : t("Push to the PR as me")
      : isDraftPr
        ? t("Open the draft PR as me")
        : t("Open the PR as me")
    : kind === "code.update"
      ? str(payload.merge_sha) || !str(payload.patch)
        ? t("Push the merge")
        : t("Push the fix")
      : kind === "lab.reproduce"
        ? `${t("Run on")} ${str(payload.lab)}`
        : kind === "review.post" || kind === "issue.comment" || kind === "thread.reply"
          ? postAsMe
            ? t("Post as me")
            : t("Post")
          : kind === "issue.edit"
            ? t("Update issue as me")
            : kind === "review.update" && payload.revises
            ? reviewAuthor
              ? t("Update the review as me")
              : t("Update the posted review")
            : POSTED_BODY.has(kind)
              ? t("Post")
              : t("Approve");

  const toggleDrop =
    kind === "label.apply" && !done && decides
      ? (l: string) => setDropped((d) => (d.includes(l) ? d.filter((x) => x !== l) : [...d, l]))
      : undefined;
  const details = (
    <KindBody
      kind={kind}
      payload={payload}
      dropped={dropped}
      toggleDrop={toggleDrop}
      editing={editing}
      raw={raw}
      body={body}
      setBody={setBody}
      displayBody={displayBody}
      title={title}
      setTitle={setTitle}
      script={script}
      setScript={setScript}
      setup={setup}
      setSetup={setSetup}
      brief={brief}
      setBrief={setBrief}
      steps={steps}
      setSteps={setSteps}
      comments={comments}
      displayComments={displayComments}
      setComments={setComments}
      files={files}
      diffLoading={diff.isLoading}
    />
  );

  return (
    <div className="proposal" data-tour={kind === "review.post" ? "draft" : undefined}>
      <div className="row">
        {onToggleCollapse && (
          <button
            type="button"
            className="ghost icon sm"
            aria-expanded={!collapsed}
            aria-label={collapsed ? t("Expand") : t("Collapse")}
            title={collapsed ? t("Expand") : t("Collapse")}
            onClick={onToggleCollapse}
          >
            <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={14} />
          </button>
        )}
        {onSelect && !done && decides && <input type="checkbox" aria-label={`Select ${kindLabel(kind)}`} checked={!!selected} onChange={onSelect} />}
        <strong>{isNewPr ? (isDraftPr ? t("Open a draft PR") : t("Open a PR")) : t(kindLabel(kind))}</strong>
        {threadCtx?.finding && <span className="pill status-info">{threadCtx.finding}</span>}
        {collapsed && threadCtx && (threadCtx.location || threadCtx.commentId != null) && (
          <code className="small muted">{threadCtx.location || `#${threadCtx.commentId}`}</code>
        )}
        {action.number != null && (
          <Link
            to={
              kind === "code.update"
                ? "/service"
                : kind.startsWith("issue.")
                  ? issuePath(action.repo, action.number)
                  : prPath(action.repo, action.number)
            }
            className="small"
          >
            {action.repo}#{action.number}
          </Link>
        )}
        {action.number == null && <span className="small muted">{action.repo}</span>}
        {action.head_sha && <span className="mono muted">{action.head_sha.slice(0, 7)}</span>}
        <Status value={approve.isSuccess ? "approved" : reject.isSuccess ? "rejected" : reopen.isSuccess ? "pending" : proposal.state} />
        <span className="muted small right">
          {requester ? `${t("requested by")} ${requester === me?.login ? t("you") : requester} · ` : ""}
          <When at={proposal.created_at} />
        </span>
      </div>
      {!collapsed && (
        <>
          {action.rationale && <div className="small muted">{action.rationale}</div>}
          {hasThreadDetails && threadCtx && (
            <div className="thread-reply-context">
              <div className="row small muted" style={{ gap: 6 }}>
                <span>{t("Replying to")}</span>
                {threadCtx.location && <code>{threadCtx.location}</code>}
                {threadCtx.author && <span>@{threadCtx.author}</span>}
                {threadCtx.url ? (
                  <a href={threadCtx.url} target="_blank" rel="noreferrer" className="row" style={{ gap: 3 }}>
                    {threadCtx.commentId != null ? `${t("Comment")} #${threadCtx.commentId}` : t("Original comment")}
                    <Icon name="external" size={12} />
                  </a>
                ) : (
                  threadCtx.commentId != null && <span className="mono">#{threadCtx.commentId}</span>
                )}
              </div>
              {threadCtx.excerpt && <Markdown text={threadCtx.excerpt} className="thread-reply-excerpt" />}
            </div>
          )}
          {proposal.state === "failed" && record?.error && (
            <div className="small" style={{ color: "var(--bad)" }}>
              {record.error}
            </div>
          )}
          {proposal.warnings.length > 0 && (
            <ul className="small" style={{ margin: 0, paddingLeft: 18, color: "var(--warn)" }}>
              {proposal.warnings.map((w) => (
                <li key={w}>{w}</li>
              ))}
            </ul>
          )}
          {compact && !expanded ? (
            <button className="ghost sm" style={{ alignSelf: "flex-start" }} onClick={() => setExpanded(true)}>
              <Icon name="chevronRight" size={14} />
              {t("Show what will happen")}
            </button>
          ) : (
            <>
              {kind === "review.post" && !done && edits && !editing && selectableFindings.length > 0 && (
                <FindingSelector
                  findings={selectableFindings}
                  busy={filterFindings.isPending}
                  onPendingChange={setUnappliedFindings}
                  onApply={(keepIds) =>
                    filterFindings.mutate(keepIds, {
                      onSuccess: () => {
                        setUnappliedFindings(false);
                        toast({
                          title: t("Draft findings updated"),
                          body: `${keepIds.length}/${selectableFindings.length}`,
                          icon: "check",
                        });
                      },
                    })
                  }
                />
              )}
              {isTranslatable && !editing && !raw && (
                <TranslationBar
                  tr={tr}
                  postLangNote={
                    !done
                      ? `${t("Posts in")}: ${
                          postLang === "repo"
                            ? `${t("Repo public")} (${LANGUAGE_CODE_LABEL[repoPubLang]})`
                            : LANGUAGE_NAME[effectivePostLang]
                        }`
                      : undefined
                  }
                />
              )}
              {isTranslatable && !editing && !raw && tr.awaitingTranslation ? (
                <TranslationPlaceholder tr={tr} />
              ) : (
                details
              )}
              {POSTED_BODY.has(kind) && typeof payload.body === "string" && !editing && (
                <button className="ghost sm" style={{ alignSelf: "flex-start" }} onClick={() => setRaw(!raw)}>
                  {raw ? t("Show as it will look") : t("Show the Markdown")}
                </button>
              )}
              {(kind === "review.post" || kind === "review.update") && typeof payload.body === "string" && !editing && (
                <FinalOutput jobId={action.provenance?.job_id} />
              )}
            </>
          )}
        </>
      )}
      {!done && !decides && (
        <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <span className="small muted" style={{ flex: "1 1 12rem" }}>
            {kind === "code.update"
              ? t("Only the owner of this service decides this.")
              : requester
                ? `${t("A maintainer of the repository, or the person who asked for it, decides this:")} @${requester}.`
                : t("A maintainer of the repository decides this.")}
          </span>
          {/* The PR's owners change others' drafts on it; its reviewers talk with the
              agent on a copy of their own. */}
          {edits && editControls}
          {discuss}
        </div>
      )}
      {!done && decides && (
        <div className="row">
          <div className="split-button" data-tour="draft-post">
            <button
              className="primary"
              disabled={
                approve.isPending ||
                filterFindings.isPending ||
                unappliedFindings ||
                ((isFix || onlyAsMe || !!reviewAuthor) && !me?.can_post_as_me) ||
                notTheAuthor
              }
              title={
                unappliedFindings
                  ? t("Apply finding selection before posting")
                  : notTheAuthor
                  ? `${t("Only the reviewer who posted it can change it:")} @${reviewAuthor}`
                  : isFix && !me?.can_post_as_me
                    ? t("Sign in with GitHub to open it as yourself.")
                    : onlyAsMe && !me?.can_post_as_me
                      ? t("Sign in with GitHub to do it as yourself.")
                    : reviewAuthor && !me?.can_post_as_me
                      ? t("Sign in with GitHub to do it as yourself.")
                      : undefined
              }
              onClick={() => approve.mutate(undefined)}
            >
              <Icon name={isFix ? "pr" : kind === "lab.reproduce" ? "server" : "check"} size={14} />
              {approve.isPending && willTranslateOnPost
                ? t("Translating & posting…")
                : editing
                  ? `${approveLabel} (${t("edited")})`
                  : approveLabel}
            </button>
            {canAsMe && (kind === "review.post" || kind === "thread.reply") && (
              <Popover
                align="left"
                label={t("Post as")}
                trigger={(open, toggle) => (
                  <button className="primary caret" aria-label={t("Post as")} aria-expanded={open} onClick={toggle}>
                    <Icon name="chevronDown" size={14} />
                  </button>
                )}
              >
                {(close) => (
                  <>
                    <MenuItem
                      checked={asMe}
                      onClick={() => {
                        setAsMe(true);
                        saveAsMe(true);
                        close();
                      }}
                    >
                      {t("Post as me")} (@{me?.login})
                    </MenuItem>
                    <MenuItem
                      checked={!asMe}
                      onClick={() => {
                        setAsMe(false);
                        saveAsMe(false);
                        close();
                      }}
                    >
                      {t("Post as the service account")}
                    </MenuItem>
                  </>
                )}
              </Popover>
            )}
          </div>
          {isTranslatable && (
            <select
              value={postLang}
              onChange={(e) => setPostLangOverride(e.target.value as PostLanguageChoice)}
              aria-label={t("Posting language")}
              title={t("Language used when posting to GitHub (independent of display language)")}
              disabled={approve.isPending}
            >
              <option value="repo">{`${t("Post in")}: ${t("Repo public")} (${LANGUAGE_CODE_LABEL[repoPubLang]})`}</option>
              <option value="en">{`${t("Post in")}: English`}</option>
              <option value="zh">{`${t("Post in")}: 中文`}</option>
            </select>
          )}
          {isFix && !isNewPr && (
            <select value={target} onChange={(e) => setTarget(e.target.value)} aria-label={t("Where the fix goes")}>
              <option value="pr">{t("As a PR into this PR")}</option>
              <option value="branch" disabled={cannotPush} title={cannotPush ? t("You cannot push to this PR's branch: its fork does not let maintainers, or you cannot write to the repository") : undefined}>
                {isMerge ? t("As a merge commit on the PR's branch") : t("As a commit on the PR's branch")}
                {cannotPush ? ` (${t("you cannot push there")})` : ""}
              </option>
            </select>
          )}
          {editControls}
          {discuss}
          <RejectButton quiet busy={reject.isPending} onReject={(reason) => reject.mutate(reason)} />
          {kind === "review.post" && action.number != null && findings > 0 && (
            <span className="right">
              <FixButton repo={action.repo} number={action.number} review={action.id} align="right" quiet />
            </span>
          )}
        </div>
      )}
      {!collapsed && isFix && !done && decides && me && !me.can_post_as_me && <span className="small muted">{t("Sign in with GitHub to open it as yourself.")}</span>}
      {!collapsed && kind === "review.update" && !!payload.revises && !done && (
        <span className="small muted">
          {reviewAuthor
            ? notTheAuthor
              ? `${t("Only the reviewer who posted it can change it:")} @${reviewAuthor}.`
              : t("This edits the review you posted, as you.")
            : t("This edits the review the service posted.")}{" "}
          {t("Comments already posted on lines of the diff stay as they are.")}
        </span>
      )}
      {!collapsed && proposal.edited && !editing && !done && <span className="small muted">{t("Edited; posting sends the saved version.")}</span>}
      {canRecover && !decides && (
        <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <span className="small muted" style={{ flex: "1 1 12rem" }}>
            {requester
              ? `${t("A maintainer of the repository, or the person who asked for it, decides this:")} @${requester}.`
              : t("A maintainer of the repository decides this.")}
          </span>
          {discuss}
        </div>
      )}
      {canRecover && decides && (
        <div className="row">
          <button
            className="primary"
            disabled={reopen.isPending}
            onClick={() =>
              reopen.mutate(undefined, {
                onSuccess: () =>
                  toast({
                    title: t("Draft recovered"),
                    body: t("Returned to pending proposals to change how it is delivered, edit, or push again."),
                    icon: "check",
                  }),
              })
            }
          >
            <Icon name="refresh" size={14} />
            {reopen.isPending ? t("Recovering…") : t("Recover draft")}
          </button>
          {discuss}
        </div>
      )}
      <ErrorBox error={approve.error || reject.error || save.error || filterFindings.error || reopen.error} />
    </div>
  );
}

function KindBody({
  kind,
  payload,
  dropped = [],
  toggleDrop,
  editing,
  raw,
  body,
  setBody,
  displayBody,
  title,
  setTitle,
  script,
  setScript,
  setup,
  setSetup,
  brief,
  setBrief,
  steps,
  setSteps,
  comments,
  displayComments,
  setComments,
  files,
  diffLoading,
}: {
  kind: string;
  payload: Record<string, unknown>;
  /** Labels left out of a label proposal; ``toggleDrop`` leaves one out or keeps it. */
  dropped?: string[];
  toggleDrop?: (label: string) => void;
  editing: boolean;
  raw: boolean;
  body: string;
  setBody: (v: string) => void;
  displayBody: string;
  title: string;
  setTitle: (v: string) => void;
  script: string;
  setScript: (v: string) => void;
  setup: string;
  setSetup: (v: string) => void;
  brief: string;
  setBrief: (v: string) => void;
  steps: string;
  setSteps: (v: string) => void;
  comments: InlineComment[];
  displayComments: InlineComment[];
  setComments: (v: InlineComment[]) => void;
  files: ReturnType<typeof parseDiff> | null;
  diffLoading: boolean;
}) {
  const t = useT();
  const parts: ReactNode[] = [];
  const posted = (text: string) =>
    raw ? (
      <pre key="raw" className="pre">
        {text}
      </pre>
    ) : (
      <Markdown key="md" text={text} className="posted" />
    );

  if (kind === "pr.edit" || kind === "issue.edit") {
    const isIssueEdit = kind === "issue.edit";
    const baseBody = isIssueEdit ? str(payload.base_body) : "";
    const diffText =
      isIssueEdit && baseBody && !editing && !raw
        ? simpleLineDiff(baseBody, str(payload.body))
        : "";
    parts.push(
      <div key="pr-edit" className="stack" style={{ gap: 6 }}>
        <span className="small muted">
          {isIssueEdit
            ? t("Updates the issue's title and description, as you:")
            : t("Sets the PR's title and description, as you:")}
        </span>
        {editing ? (
          <input key="title" value={title} onChange={(e) => setTitle(e.target.value)} aria-label={isIssueEdit ? t("Issue title") : t("PR title")} />
        ) : (
          <strong>{str(payload.title)}</strong>
        )}
        {diffText && <Diff text={diffText} />}
      </div>,
    );
  }
  if (kind === "pr.fix") {
    const changed = list(payload.files);
    const merge = str(payload.merge_ref);
    const baseRef = str(payload.base_ref);
    parts.push(
      <div key="fix" className="small muted">
        {merge
          ? `${t("Merges")} ${merge} (${str(payload.merge_sha).slice(0, 7)}) ${t("into the PR's branch")} · ${changed.length} ${t("conflicted files resolved")}`
          : `${changed.length} ${t("files changed")}`}
        {baseRef ? ` · ${payload.draft === true ? t("draft PR into") : t("into")} ${baseRef}` : ""}
        {str(payload.runtime) ? ` · ${str(payload.runtime)}` : ""}
      </div>,
      editing ? <input key="title" value={title} onChange={(e) => setTitle(e.target.value)} aria-label={t("PR title")} /> : <strong key="title">{str(payload.title)}</strong>,
    );
    if (str(payload.pr_title) || str(payload.pr_body)) {
      parts.push(
        <div key="pr-edit" className="stack" style={{ gap: 6 }}>
          <span className="small muted">{t("Also sets this on the PR itself, as you:")}</span>
          {str(payload.pr_title) && (
            <div>
              <span className="small muted">{t("PR title")}: </span>
              <strong>{str(payload.pr_title)}</strong>
            </div>
          )}
          {str(payload.pr_body) && (
            <>
              <span className="small muted">{t("Description")}</span>
              {posted(str(payload.pr_body))}
            </>
          )}
        </div>,
      );
    }
  }
  if (kind === "code.update") {
    const changed = list(payload.files);
    const merge = str(payload.merge_ref || payload.base_ref);
    const isPatch = !str(payload.merge_sha) && !!str(payload.patch);
    parts.push(
      <div key="code-update" className="small muted">
        {isPatch
          ? `${t("Pushes a fix onto the PR's branch")} · ${changed.length} ${t("files changed")}`
          : merge && str(payload.merge_sha)
            ? `${t("Merges")} ${merge} (${str(payload.merge_sha).slice(0, 7)}) ${t("into the PR's branch")} · ${changed.length} ${t("conflicted files resolved")}`
            : `${t("Merges")} ${merge} ${t("into the PR's branch")}`}
        {str(payload.runtime) ? ` · ${str(payload.runtime)}` : ""}
      </div>,
      str(payload.title) ? (
        editing ? (
          <input key="title" value={title} onChange={(e) => setTitle(e.target.value)} aria-label={t("Commit title")} />
        ) : (
          <strong key="title">{str(payload.title)}</strong>
        )
      ) : null,
    );
  }
  if (kind === "pr.merge") {
    parts.push(
      <div key="merge" className="small">
        {t("Merge method")}: <code>{str(payload.method) || "merge"}</code>
        {str(payload.subject) ? (
          <>
            {" "}
            · <strong>{str(payload.subject)}</strong>
          </>
        ) : null}
      </div>,
    );
  }
  if (typeof payload.body === "string") {
    const showDiffInstead = kind === "issue.edit" && !!str(payload.base_body) && !editing && !raw;
    if (!showDiffInstead) {
      parts.push(
        editing ? (
          <textarea key="body" className="prose editor" value={body} onChange={(e) => setBody(e.target.value)} rows={Math.max(16, Math.min(60, body.split("\n").length + 4))} />
        ) : (
          posted(raw ? str(payload.body) : displayBody)
        ),
      );
    }
  }
  const visibleComments = editing || raw ? comments : displayComments;
  if (visibleComments.length > 0) {
    parts.push(
      <div key="comments" className="stack" style={{ gap: 10 }}>
        <span className="small muted">
          {visibleComments.length} {t("inline comments")}
        </span>
        {visibleComments.map((c, i) => (
          <CommentOnDiff
            key={`${c.path}:${c.line}:${i}`}
            files={files}
            loading={diffLoading}
            path={c.path}
            line={c.line}
            start={c.start_line}
            side={c.side}
            outdated={t("This line is not in the PR's current diff; GitHub may refuse the comment.")}
          >
            {editing ? (
              <div className="stack" style={{ gap: 6 }}>
                <textarea
                  className="prose editor"
                  rows={Math.max(5, Math.min(24, c.body.split("\n").length + 2))}
                  value={c.body}
                  onChange={(e) => setComments(comments.map((x, j) => (j === i ? { ...x, body: e.target.value } : x)))}
                />
                <button className="ghost sm danger-text" style={{ alignSelf: "flex-start" }} onClick={() => setComments(comments.filter((_, j) => j !== i))}>
                  <Icon name="x" size={13} />
                  {t("Remove this comment")}
                </button>
              </div>
            ) : raw ? (
              <pre className="pre">{c.body}</pre>
            ) : (
              <Markdown text={c.body} className="posted" />
            )}
          </CommentOnDiff>
        ))}
      </div>,
    );
  }
  if ((kind === "pr.fix" || kind === "code.update") && typeof payload.patch === "string" && payload.patch) {
    parts.push(<Diff key="patch" text={payload.patch} />);
  }
  if (kind === "lab.reproduce") {
    const planned = list(payload.steps);
    const oneScript = !!str(payload.script);
    parts.push(
      <div key="repro" className="stack" style={{ gap: 8 }}>
        <div>{str(payload.summary)}</div>
        <div className="small muted">
          {oneScript
            ? t("Runs on")
            : t("An agent works on")}{" "}
          <strong>{str(payload.lab)}</strong>,{" "}
          {list(payload.sides).length === 1 ? t("at the PR's head") : t("before this PR and at its head")}, {t("in a fresh folder that is removed afterwards.")}
          {!oneScript && ` ${t("Each command it runs is checked against the machine's rules, and you can watch it work.")}`}
          {payload.needs_gpu ? ` ${t("Needs one idle GPU.")}` : ""} {t("At most")} {Math.round(Number(payload.timeout_seconds ?? 1800) / 60)} {t("minutes")}.
        </div>
        {oneScript ? (
          <>
            {(editing || str(payload.setup)) && (
              <>
                <span className="small muted">{t("Setup")}</span>
                {editing ? <textarea className="mono-input" rows={3} value={setup} onChange={(e) => setSetup(e.target.value)} /> : <pre className="md-code">{str(payload.setup)}</pre>}
              </>
            )}
            <span className="small muted">{t("Script")}</span>
            {editing ? (
              <textarea className="mono-input" rows={Math.min(24, script.split("\n").length + 2)} value={script} onChange={(e) => setScript(e.target.value)} />
            ) : (
              <pre className="md-code">{str(payload.script)}</pre>
            )}
          </>
        ) : str(payload.brief) || brief.trim() ? (
          <>
            <span className="small muted">{t("Reproduction brief")}</span>
            {editing ? (
              <textarea
                className="prose editor"
                rows={Math.min(20, Math.max(5, brief.split("\n").length + 2))}
                value={brief}
                onChange={(e) => setBrief(e.target.value)}
                aria-label={t("Reproduction brief")}
              />
            ) : (
              <Markdown text={str(payload.brief)} className="posted" />
            )}
          </>
        ) : (
          <>
            <span className="small muted">{t("The plan")}</span>
            {editing ? (
              <textarea rows={Math.min(16, steps.split("\n").length + 2)} value={steps} onChange={(e) => setSteps(e.target.value)} aria-label={t("One step per line")} />
            ) : (
              <ol className="plan-steps">
                {planned.map((x) => (
                  <li key={x}>{x}</li>
                ))}
              </ol>
            )}
          </>
        )}
        {str(payload.expect) && (
          <div className="small">
            <span className="muted">{t("What would confirm it")}:</span> {str(payload.expect)}
          </div>
        )}
      </div>,
    );
  }
  if (kind === "pr.request_reviewers") {
    const logins = list(payload.logins ?? payload.reviewers);
    parts.push(
      <div key="rr">
        {t("Ask for a review from")} {logins.map((l) => `@${l}`).join(", ") || "—"}
      </div>,
    );
  }
  if (kind === "label.apply" || kind === "issue.label") {
    const labels = [...list(payload.labels), ...list(payload.roles)];
    const removed = list(payload.remove_roles);
    parts.push(
      <div key="labels" className="labels">
        {labels.map((l) =>
          toggleDrop && list(payload.labels).includes(l) ? (
            <button
              key={l}
              type="button"
              className={`label${dropped.includes(l) ? " muted" : ""}`}
              style={{ cursor: "pointer", textDecoration: dropped.includes(l) ? "line-through" : undefined }}
              aria-pressed={!dropped.includes(l)}
              title={dropped.includes(l) ? t("Keep this label") : t("Leave this label out")}
              onClick={() => toggleDrop(l)}
            >
              {dropped.includes(l) ? "−" : "+"} {l}
            </button>
          ) : (
            <span key={l} className="label">
              + {l}
            </span>
          ),
        )}
        {removed.map((l) => (
          <span key={l} className="label muted">
            − {l}
          </span>
        ))}
      </div>,
    );
  }
  if (kind === "label.ci_gate") parts.push(<div key="gate">{t("Adds the label that lets the full CI run on this PR.")}</div>);
  if (kind === "pr.update_branch") parts.push(<div key="ub">{t("Merges the base branch into the PR's branch.")}</div>);
  if (kind === "ci.rerun_failed")
    parts.push(
      <div key="rerun">
        {t("Reruns the failed jobs of run")} #{String(payload.run_id ?? "")}
        {str(payload.workflow) ? ` (${str(payload.workflow)})` : ""}
      </div>,
    );
  if (!parts.length)
    parts.push(
      <details key="json">
        <summary className="small muted">{t("Details")}</summary>
        <pre className="pre">{JSON.stringify(payload, null, 2)}</pre>
      </details>,
    );
  return <>{parts}</>;
}

/** Bring the PR's base branch into it, as the person who presses: GitHub updates the
 *  branch at once when they merge cleanly; otherwise an agent resolves the conflicts
 *  and the merge comes back as a draft to read and push. */
export function MergeBaseForm({
  repo,
  number,
  base,
  conflicting,
  canPush,
  onClose,
}: {
  repo: string;
  number: number;
  base: string;
  conflicting: boolean;
  canPush: boolean;
  onClose: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const [agent, setAgent] = useAgentChoice("fix");
  const merge = useAct(
    () =>
      api.post<{ run: "update" | "resolve"; status?: string; error?: string | null; event?: string; action?: string }>(`/api/prs/${repo}/${number}/merge-base`, {
        agent: agent || null,
      }),
    [["pr"], ["prs"], ["proposals"], ["work"]],
  );
  return (
    <div className="stack" style={{ gap: 10, padding: 6, width: "min(340px, calc(100vw - 24px))", maxWidth: "100%" }}>
      <span className="small muted">
        {conflicting
          ? t("An agent merges the base branch into the PR and resolves the conflicts. You read the resolution, then push the merge onto the PR's branch as yourself, or open it as a PR into this PR when you cannot push there.")
          : t("GitHub merges the base branch into the PR's branch now, as you.")}
      </span>
      <div className="row">
        {conflicting && <AgentPicker value={agent} onChange={setAgent} task="fix" />}
        <button
          className="primary right"
          disabled={merge.isPending || !canPush}
          title={canPush ? undefined : t("Sign in with GitHub, so the merge is pushed as you.")}
          onClick={() =>
            merge.mutate(undefined, {
              onSuccess: (out) => {
                onClose();
                if (out.run === "resolve") {
                  toast({
                    title: t("Resolving the conflicts"),
                    body: t("The merge comes back to you as a draft; you push it as yourself."),
                    icon: "sparkles",
                    action: out.event ? { label: t("Watch"), onClick: () => openJob(out.event as string) } : undefined,
                  });
                } else if (out.status === "executed") {
                  toast({ title: `${t("Merged")} ${base}`, body: t("GitHub updated the PR's branch as you."), icon: "check" });
                } else if (out.status === "queued" || out.status === "intent") {
                  // Still running after the server's wait: say how it ends once it does.
                  if (out.action) watchAction(out.action, actionTitle("pr.update_branch", number, t));
                  toast({ title: `${t("Merge")} ${base}`, body: t("Updating the PR's branch on the forge."), icon: "clock" });
                } else {
                  toast({ title: t("The branch was not updated"), body: out.error ?? out.status, icon: "x" });
                }
              },
            })
          }
        >
          {merge.isPending ? t("Starting…") : conflicting ? t("Start resolving") : t("Merge it as me")}
        </button>
      </div>
      {!canPush && <span className="small muted">{t("Sign in with GitHub, so the merge is pushed as you.")}</span>}
      <ErrorBox error={merge.error} />
    </div>
  );
}

/** For a PR that conflicts with its base, where the schedule did not resolve it (the
 *  Merge page's failure lane): the PR page's Resolve conflicts, in place. An agent
 *  merges the base in; the person who asked reads the merge and pushes it, and the
 *  new commit brings the PR back into the schedule. */
export function ResolveConflictsButton({ repo, number, base, canPush, size }: { repo: string; number: number; base: string; canPush: boolean; size?: "sm" }) {
  const t = useT();
  return (
    <Popover
      align="right"
      label={`${t("Resolve conflicts with")} ${base}`}
      trigger={(isOpen, toggle) => (
        <button className={[size, isOpen ? "on" : ""].filter(Boolean).join(" ")} aria-expanded={isOpen} title={`${t("Have an agent merge")} ${base} ${t("into it and resolve the conflicts, for you to push")}`} onClick={toggle}>
          <Icon name="merge" size={14} />
          {t("Resolve conflicts")}
        </button>
      )}
    >
      {(close) => <MergeBaseForm repo={repo} number={number} base={base} conflicting canPush={canPush} onClose={close} />}
    </Popover>
  );
}

export function MergeBaseButton({
  repo,
  number,
  base,
  conflicting,
  canPush,
  size,
  quiet,
}: {
  repo: string;
  number: number;
  base: string;
  conflicting: boolean;
  canPush: boolean;
  size?: "sm";
  quiet?: boolean;
}) {
  const t = useT();
  const label = conflicting ? `${t("Resolve conflicts with")} ${base}` : `${t("Merge")} ${base}`;
  const tone = conflicting ? "primary" : quiet ? "ghost" : "";
  return (
    <Popover
      align="right"
      label={label}
      trigger={(open, toggle) => (
        <button className={[tone, size, open ? "on" : ""].filter(Boolean).join(" ")} onClick={toggle} aria-expanded={open}>
          <Icon name="merge" size={14} />
          {label}
        </button>
      )}
    >
      {(close) => <MergeBaseForm repo={repo} number={number} base={base} conflicting={conflicting} canPush={canPush} onClose={close} />}
    </Popover>
  );
}

/** Bring the base branch into a self-improvement PR on ``code_repo``: clean merges
 *  update the branch on the forge at once; conflicting ones start the conflict-resolving
 *  agent and draft a ``code.update`` proposal for the owner to approve. */
export function ServiceMergeBaseButton({
  number,
  base,
  conflicting,
  size,
}: {
  number: number;
  base: string;
  conflicting: boolean;
  size?: "sm";
}) {
  const t = useT();
  const toast = useToast();
  const [agent, setAgent] = useAgentChoice("fix");
  const label = conflicting ? `${t("Resolve conflicts with")} ${base}` : `${t("Merge")} ${base}`;
  const tone = conflicting ? "primary" : "";
  const merge = useAct(
    () =>
      api.post<{ run: "update" | "resolve"; status?: string; error?: string | null; event?: string; action?: string }>(
        `/api/service/prs/${number}/merge-base`,
        { agent: agent || null },
      ),
    [["service"], ["proposals"], ["work"], ["audit"]],
  );
  return (
    <Popover
      align="right"
      label={label}
      trigger={(open, toggle) => (
        <button className={[tone, size, open ? "on" : ""].filter(Boolean).join(" ")} onClick={toggle} aria-expanded={open}>
          <Icon name="merge" size={14} />
          {label}
        </button>
      )}
    >
      {(close) => (
        <div className="stack" style={{ gap: 10, padding: 6, width: "min(340px, calc(100vw - 24px))" }}>
          <span className="small muted">
            {conflicting
              ? t("An agent merges the base branch into this self-improvement PR and resolves the conflicts; you read the resolution diff and approve pushing it.")
              : t("Updates the PR's branch with the base branch on the forge now.")}
          </span>
          <div className="row">
            {conflicting && <AgentPicker value={agent} onChange={setAgent} task="fix" />}
            <button
              className="primary right"
              disabled={merge.isPending}
              onClick={() =>
                merge.mutate(undefined, {
                  onSuccess: (out) => {
                    close();
                    if (out.run === "resolve") {
                      toast({
                        title: t("Resolving the conflicts"),
                        body: t("The merge comes back as a draft for you to approve and push."),
                        icon: "sparkles",
                        action: out.event ? { label: t("Watch"), onClick: () => openJob(out.event as string) } : undefined,
                      });
                    } else if (out.status === "executed") {
                      toast({ title: `${t("Merged")} ${base}`, body: t("Updating the PR's branch on the forge."), icon: "check" });
                    } else if (out.status === "queued" || out.status === "intent") {
                      if (out.action) watchAction(out.action, actionTitle("code.update", number, t));
                      toast({ title: `${t("Merge")} ${base}`, body: t("Updating the PR's branch on the forge."), icon: "clock" });
                    } else {
                      toast({ title: t("The branch was not updated"), body: out.error ?? out.status, icon: "x" });
                    }
                  },
                })
              }
            >
              {merge.isPending ? t("Starting…") : conflicting ? t("Start resolving") : `${t("Merge")} ${base}`}
            </button>
          </div>
          <ErrorBox error={merge.error} />
        </div>
      )}
    </Popover>
  );
}

/** Diagnose and fix failing CI checks on a self-improvement PR on ``code_repo``:
 *  the agent fixes the failing checks, the playbook verifies with tests and Ruff,
 *  and drafts a ``code.update`` proposal for the owner to review and push. */
export function ServiceFixCiButton({
  number,
  failed,
  size,
  prominent = true,
}: {
  number: number;
  failed: string[];
  size?: "sm";
  prominent?: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const [agent, setAgent] = useAgentChoice("self_improve");
  const [note, setNote] = useState("");
  const fix = useAct(
    () =>
      api.post<{ repo: string; number: number; event: string; failed: string[] }>(
        `/api/service/prs/${number}/fix-ci`,
        { jobs: failed, agent: agent || null, note },
      ),
    [["service"], ["proposals"], ["work"], ["audit"]],
  );
  if (!failed.length) return null;
  const tone = prominent ? "primary" : "";
  return (
    <Popover
      align="right"
      label={t("Fix CI")}
      trigger={(open, toggle) => (
        <button
          className={[tone, size, open ? "on" : ""].filter(Boolean).join(" ")}
          onClick={toggle}
          aria-expanded={open}
          title={`${t("Have an agent fix the failing CI jobs:")} ${failed.join(", ")}`}
        >
          <Icon name="activity" size={14} />
          {t("Fix CI")}
        </button>
      )}
    >
      {(close) => (
        <div className="stack" style={{ gap: 10, padding: 6, width: "min(340px, calc(100vw - 24px))" }}>
          <span className="small muted">
            {t("An agent diagnoses why these checks fail, fixes the code, runs the tests and Ruff, and drafts a diff for you to approve and push:")}{" "}
            <strong>{failed.join(", ")}</strong>.
          </span>
          <textarea
            className="prose"
            rows={2}
            style={{ minHeight: 0, padding: "6px 10px" }}
            placeholder={t("Anything the agent should know? (optional)")}
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          <div className="row">
            <AgentPicker value={agent} onChange={setAgent} task="self_improve" />
            <button
              className="primary right"
              disabled={fix.isPending}
              onClick={() =>
                fix.mutate(undefined, {
                  onSuccess: (out) => {
                    close();
                    setNote("");
                    toast({
                      title: t("Fixing the CI"),
                      body: t("The fix comes back as a draft for you to approve and push."),
                      icon: "activity",
                      action: out.event ? { label: t("Watch"), onClick: () => openJob(out.event) } : undefined,
                    });
                  },
                })
              }
            >
              {fix.isPending ? t("Starting…") : t("Start fixing")}
            </button>
          </div>
          <ErrorBox error={fix.error} />
        </div>
      )}
    </Popover>
  );
}

/** Approve the PR on GitHub as yourself, at the head you are looking at. The service's
 *  own account never approves; whether the approval counts is GitHub's rule for you. */
export function ApproveButton({
  repo,
  number,
  head,
  approved,
  own,
  canPost,
}: {
  repo: string;
  number: number;
  head: string;
  /** Your newest review on GitHub approves this head. */
  approved: boolean;
  /** You opened the PR, which GitHub does not let you approve. */
  own: boolean;
  canPost: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const [note, setNote] = useState("");
  const approve = useAct(
    () =>
      api.post<{ status: string; error: string | null; reason: string | null; rule: string | null }>(`/api/prs/${repo}/${number}/approve`, {
        body: note,
        head,
      }),
    [["pr"], ["prs"], ["work"]],
  );
  if (approved) {
    return (
      <span className="button on" title={t("Your newest review on GitHub approves this head")}>
        <Icon name="check" size={14} />
        {t("Approved by you")}
      </span>
    );
  }
  if (own) return null;
  return (
    <Popover
      align="right"
      label={t("Approve")}
      trigger={(open, toggle) => (
        <button className={open ? "on" : ""} onClick={toggle} aria-expanded={open}>
          <Icon name="check" size={14} />
          {t("Approve")}
        </button>
      )}
    >
      {(close) => (
        <div className="stack" style={{ gap: 10, padding: 6, width: "min(340px, calc(100vw - 24px))", maxWidth: "100%" }}>
          <span className="small muted">
            {t("Approves the PR on GitHub as you, at")} <code>{head.slice(0, 7)}</code>.
          </span>
          <textarea rows={3} value={note} onChange={(e) => setNote(e.target.value)} placeholder={t("A comment with the approval (optional)")} aria-label={t("A comment with the approval")} />
          <div className="row">
            <button
              className="primary right"
              disabled={approve.isPending || !canPost}
              title={canPost ? undefined : t("Sign in with GitHub, so the approval comes from you.")}
              onClick={() =>
                approve.mutate(undefined, {
                  onSuccess: (out) => {
                    close();
                    if (out.status === "executed") {
                      setNote("");
                      toast({ title: t("Approved"), body: t("GitHub has your approval of this PR."), icon: "check" });
                    } else if (out.status === "queued" || out.status === "intent") {
                      toast({ title: t("Approving…"), body: t("Your approval goes to GitHub in a moment."), icon: "clock" });
                    } else if (out.status === "shadowed") {
                      toast({
                        title: t("Not approved"),
                        body: t("This instance only records what it would do, so GitHub was not asked."),
                        icon: "eye",
                      });
                    } else {
                      toast({ title: t("Not approved"), body: out.error || out.reason || out.status, icon: "x" });
                    }
                  },
                })
              }
            >
              {approve.isPending ? t("Approving…") : t("Approve as me")}
            </button>
          </div>
          {!canPost && <ConnectGitHub why={t("Sign in with GitHub, so the approval comes from you.")} />}
          <ErrorBox error={approve.error} />
        </div>
      )}
    </Popover>
  );
}

/** Have an agent change the PR's code for a review's findings; the diff comes back as
 *  a ``pr.fix`` draft for the person who asked. */
export function FixForm({
  repo,
  number,
  review,
  onClose,
}: {
  repo: string;
  number: number;
  review?: string;
  onClose: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const [agent, setAgent] = useAgentChoice("fix");
  const [note, setNote] = useState("");
  // Without a review, the note is the change itself, in the person's words.
  const fix = useAct(
    () =>
      api.post<{ event: string }>(
        `/api/prs/${repo}/${number}/fix`,
        review ? { review, agent: agent || null, note } : { review: null, agent: agent || null, request: note },
      ),
    [["pr"], ["prs"], ["proposals"], ["work"]],
  );
  return (
    <div className="stack" style={{ gap: 10, padding: 6, width: "min(340px, calc(100vw - 24px))", maxWidth: "100%" }}>
      <span className="small muted">
        {review
          ? t("An agent changes the code for the review's findings; you see the diff before a PR is opened.")
          : t("An agent changes the PR's code as you describe; you read the diff and push it as yourself.")}
      </span>
      <textarea
        className="prose"
        rows={review ? 3 : 5}
        placeholder={review ? t("Anything the agent should know (optional)") : t("What should change? For example: rename the config key, and update its docs")}
        value={note}
        onChange={(e) => setNote(e.target.value)}
      />
      <div className="row">
        <AgentPicker value={agent} onChange={setAgent} task="fix" />
        <button
          className="primary right"
          disabled={fix.isPending || (!review && !note.trim())}
          onClick={() =>
            fix.mutate(undefined, {
              onSuccess: (out) => {
                onClose();
                setNote("");
                toast({
                  title: t("Fix started"),
                  body: t("The diff comes back to you as a proposal; you open the PR as yourself."),
                  icon: "sparkles",
                  action: { label: t("Watch"), onClick: () => openJob(out.event) },
                });
              },
            })
          }
        >
          {fix.isPending ? t("Starting…") : t("Start the fix")}
        </button>
      </div>
      <ErrorBox error={fix.error} />
    </div>
  );
}

export function FixButton({
  repo,
  number,
  review,
  align = "left",
  quiet,
}: {
  repo: string;
  number: number;
  review?: string;
  align?: "left" | "right";
  quiet?: boolean;
}) {
  const t = useT();
  return (
    <Popover
      align={align}
      label={t("Fix with agent")}
      trigger={(open, toggle) => (
        <button
          className={`${quiet ? "ghost" : ""} ${open ? "on" : ""}`}
          onClick={toggle}
          aria-expanded={open}
          title={t("An agent changes the code for the review's findings; you see the diff before a PR is opened.")}
        >
          <Icon name="sparkles" size={14} />
          {t("Fix with agent")}
        </button>
      )}
    >
      {(close) => <FixForm repo={repo} number={number} review={review} onClose={close} />}
    </Popover>
  );
}

/** What merging a PR from its page offers (``GET /api/prs/.../merge-now``). */
export interface MergeOptions {
  /** The methods the repository allows; ``null`` when the forge does not say. */
  methods: MergeMethod[] | null;
  method: MergeMethod | null;
  subject: string;
  body: string;
  /** Commits of the base branch the PR's branch lacks; ``null`` when unknown. */
  behind: number | null;
}

type MergeMethod = "squash" | "merge" | "rebase";

const MERGE_METHOD_LABELS: Record<MergeMethod, string> = {
  squash: "Squash and merge",
  merge: "Create a merge commit",
  rebase: "Rebase and merge",
};

/** Merge the PR into its base now, as the person who presses it: the press is the
 *  approval, past the repository's ``pr.merge`` level unless it is off, and without
 *  the service's merge gate; GitHub decides whether it merges. */
export function MergeNowButton({
  repo,
  number,
  head,
  base,
  conflicting,
  options,
  canPush,
}: {
  repo: string;
  number: number;
  head: string;
  base: string;
  conflicting: boolean;
  options: MergeOptions | undefined;
  canPush: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const allowed = options?.methods ?? (["squash", "merge", "rebase"] as MergeMethod[]);
  const [method, setMethod] = useState<MergeMethod | null>(null);
  const [subject, setSubject] = useState<string | null>(null);
  const [body, setBody] = useState<string | null>(null);
  const chosen = method ?? options?.method ?? allowed[0] ?? null;
  const merge = useAct(
    () =>
      api.post<{ status: string; error: string | null; reason: string | null }>(`/api/prs/${repo}/${number}/merge-now`, {
        method: chosen,
        subject: subject ?? options?.subject ?? "",
        body: body ?? options?.body ?? "",
        head,
      }),
    [["pr"], ["prs"], ["work"]],
  );
  return (
    <Popover
      align="right"
      label={t("Merge now")}
      trigger={(open, toggle) => (
        <button className={["sm", open ? "on" : ""].filter(Boolean).join(" ")} onClick={toggle} aria-expanded={open}>
          <Icon name="merge" size={14} />
          {t("Merge now")}
        </button>
      )}
    >
      {(close) => (
        <div className="stack" style={{ gap: 10, padding: 6, width: "min(420px, calc(100vw - 24px))", maxWidth: "100%" }}>
          <span className="small muted">
            {t("Merges the PR into")} <code>{base}</code> {t("on GitHub as you, at")} <code>{head.slice(0, 7)}</code>.{" "}
            {t("The service's merge checks do not apply; GitHub's rules do.")}
          </span>
          {conflicting && <span className="small">{t("It conflicts with its base; resolve the conflicts first.")}</span>}
          {allowed.length === 0 ? (
            <span className="small">{t("This repository allows no merge method.")}</span>
          ) : (
            <>
              <select value={chosen ?? ""} onChange={(e) => setMethod(e.target.value as MergeMethod)} aria-label={t("Merge method")}>
                {allowed.map((m) => (
                  <option key={m} value={m}>
                    {t(MERGE_METHOD_LABELS[m])}
                  </option>
                ))}
              </select>
              {chosen !== "rebase" && (
                <>
                  <input value={subject ?? options?.subject ?? ""} onChange={(e) => setSubject(e.target.value)} aria-label={t("Commit title")} placeholder={t("Commit title")} />
                  <textarea rows={6} value={body ?? options?.body ?? ""} onChange={(e) => setBody(e.target.value)} aria-label={t("Commit message")} placeholder={t("Commit message")} />
                </>
              )}
            </>
          )}
          <div className="row">
            <button
              className="primary right"
              disabled={merge.isPending || !canPush || !chosen || !options || (chosen !== "rebase" && !(subject ?? options.subject).trim())}
              title={canPush ? undefined : t("Sign in with GitHub, so the merge comes from you.")}
              onClick={() =>
                merge.mutate(undefined, {
                  onSuccess: (out) => {
                    close();
                    if (out.status === "executed") {
                      toast({ title: t("Merged"), body: `${t("GitHub merged the PR into")} ${base}.`, icon: "check" });
                    } else if (out.status === "queued" || out.status === "intent") {
                      toast({ title: t("Merging…"), body: t("The merge goes to GitHub in a moment."), icon: "clock" });
                    } else {
                      toast({ title: t("Not merged"), body: out.error || out.reason || out.status, icon: "x" });
                    }
                  },
                })
              }
            >
              {merge.isPending ? t("Merging…") : t("Merge as me")}
            </button>
          </div>
          {!canPush && <ConnectGitHub why={t("Sign in with GitHub, so the merge comes from you.")} />}
          <ErrorBox error={merge.error} />
        </div>
      )}
    </Popover>
  );
}

/** What the agent said when it finished the job that drafted this review: its
 * reasoning and the problems it found. Collapsed by default, drawn in a box of its own
 * with a bounded height, so the review above stays the text that gets posted and the
 * card never turns into one long text area (design 5.13). */
export function FinalOutput({ jobId }: { jobId: string | null | undefined }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const job = useQuery({
    queryKey: ["job", jobId],
    queryFn: () => api.get<AgentJob>(`/api/jobs/${jobId}`),
    enabled: !!jobId,
    staleTime: 60_000,
  });
  const text = job.data?.final?.trim();
  if (!text) return null;
  return (
    <div className="stack" style={{ gap: 6 }}>
      <button className="ghost sm" style={{ alignSelf: "flex-start" }} aria-expanded={open} onClick={() => setOpen(!open)}>
        <Icon name={open ? "chevronDown" : "chevronRight"} size={14} />
        {t("The agent's final output")}
      </button>
      {open && <FinalText text={text} />}
    </div>
  );
}

/** One pending ``thread.reply`` item inside ``ThreadReplyBatchCard``: checkbox, target
 *  thread context (finding, file/line, author, link, excerpt), reply preview or inline
 *  editor, and per-item save/discard controls. */
function ThreadReplyBatchItem({
  proposal,
  checked,
  decidable,
  busy,
  editing,
  draftBody,
  postLang,
  repoPubLang,
  itemError,
  onToggle,
  onStartEdit,
  onChangeDraft,
  onDiscardEdit,
  onSaved,
}: {
  proposal: ProposalWithAction;
  checked: boolean;
  decidable: boolean;
  busy: boolean;
  editing: boolean;
  draftBody: string;
  postLang: PostLanguageChoice;
  repoPubLang: "en" | "zh";
  itemError?: unknown;
  onToggle: () => void;
  onStartEdit: (initialBody: string) => void;
  onChangeDraft: (body: string) => void;
  onDiscardEdit: () => void;
  onSaved: () => void;
}) {
  const t = useT();
  const me = useMe().data;
  const action = proposal.action?.action;
  const payload = (action?.payload ?? {}) as Record<string, unknown>;
  const savedBody = str(payload.body);
  const [raw, setRaw] = useState(false);
  const ctx = threadReplyContext(proposal);
  const edits = proposal.can_edit ?? decidable;
  const requester = proposal.requester ?? proposal.requested_by;
  const effectivePostLang: "en" | "zh" = postLang === "repo" ? repoPubLang : postLang;
  const isTranslatable = typeof payload.body === "string" && savedBody.trim().length > 0;
  const tr = useAutoTranslateAction({
    actionId: action?.id ?? "",
    body: savedBody,
    enabled: isTranslatable && !editing && !raw,
  });
  const displayBody = tr.showingTranslation && tr.translatedBody !== null ? tr.translatedBody : savedBody;
  const save = useAct(
    () =>
      api.post(`/api/proposals/${proposal.id}/edit`, {
        payload: { ...payload, body: draftBody },
      }),
    PROPOSAL_KEYS,
  );
  const labelTarget = ctx?.finding || ctx?.location || (ctx?.commentId != null ? `#${ctx.commentId}` : proposal.id);

  return (
    <div className={`thread-reply-batch-item${decidable && !checked ? " unselected" : ""}`}>
      <div className="row" style={{ gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        {decidable && (
          <input
            type="checkbox"
            aria-label={`${t("Select thread reply")} ${labelTarget}`}
            checked={checked}
            disabled={busy}
            onChange={onToggle}
          />
        )}
        {ctx?.finding && <span className="pill status-info">{ctx.finding}</span>}
        {ctx?.location && <code className="small">{ctx.location}</code>}
        {ctx?.author && <span className="small muted">@{ctx.author}</span>}
        {ctx?.url ? (
          <a href={ctx.url} target="_blank" rel="noreferrer" className="row small muted" style={{ gap: 3 }}>
            {ctx.commentId != null ? `${t("Comment")} #${ctx.commentId}` : t("Original comment")}
            <Icon name="external" size={12} />
          </a>
        ) : (
          ctx?.commentId != null && <span className="mono small muted">#{ctx.commentId}</span>
        )}
        {proposal.edited && !editing && <span className="small muted">({t("edited")})</span>}
        <span className="row right" style={{ gap: 6 }}>
          {!editing && typeof payload.body === "string" && (
            <button type="button" className="ghost sm" onClick={() => setRaw(!raw)}>
              {raw ? t("Show as it will look") : t("Show the Markdown")}
            </button>
          )}
          {edits && editing && (
            <button
              type="button"
              className="sm"
              disabled={save.isPending || busy}
              onClick={() => save.mutate(undefined, { onSuccess: onSaved })}
            >
              <Icon name="check" size={14} />
              {save.isPending ? t("Saving…") : t("Save")}
            </button>
          )}
          {edits && editing && isTranslatable && tr.translatedBody !== null && (
            <button
              type="button"
              className="ghost sm"
              title={t("Load the translated text into the editor; it will be translated into the chosen posting language when posted.")}
              onClick={() => {
                if (tr.translatedBody !== null) onChangeDraft(tr.translatedBody);
              }}
            >
              <Icon name="globe" size={14} />
              {t("Edit from translation")}
            </button>
          )}
          {edits && (
            <button
              type="button"
              className="ghost sm"
              disabled={busy}
              onClick={() => {
                if (editing) {
                  onDiscardEdit();
                } else {
                  setRaw(false);
                  onStartEdit(savedBody);
                }
              }}
            >
              {editing ? t("Discard edits") : t("Edit")}
            </button>
          )}
        </span>
      </div>
      {ctx?.excerpt && (
        <div className="thread-reply-context">
          <Markdown text={ctx.excerpt} className="thread-reply-excerpt" />
        </div>
      )}
      {proposal.warnings.length > 0 && (
        <ul className="small" style={{ margin: 0, paddingLeft: 18, color: "var(--warn)" }}>
          {proposal.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      {editing ? (
        <textarea
          className="prose editor"
          value={draftBody}
          onChange={(e) => onChangeDraft(e.target.value)}
          rows={Math.max(4, Math.min(20, draftBody.split("\n").length + 2))}
        />
      ) : (
        <>
          {isTranslatable && !raw && (
            <TranslationBar
              tr={tr}
              postLangNote={`${t("Posts in")}: ${
                postLang === "repo"
                  ? `${t("Repo public")} (${LANGUAGE_CODE_LABEL[repoPubLang]})`
                  : LANGUAGE_NAME[effectivePostLang]
              }`}
            />
          )}
          {isTranslatable && !raw && tr.awaitingTranslation ? (
            <TranslationPlaceholder tr={tr} />
          ) : raw ? (
            <pre className="pre">{savedBody}</pre>
          ) : (
            <Markdown text={displayBody} className="posted" />
          )}
        </>
      )}
      {!decidable && (
        <span className="small muted">
          {requester
            ? `${t("A maintainer of the repository, or the person who asked for it, decides this:")} @${requester === me?.login ? t("you") : requester}.`
            : t("A maintainer of the repository decides this.")}
        </span>
      )}
      <ErrorBox error={save.error || itemError} />
    </div>
  );
}

/** Combined card for 2+ pending ``thread.reply`` proposals on the same PR: lists every
 *  reply with its target thread context, default-checked selection, per-item editing,
 *  and one-click batch Post (as me or as service) and Reject for selected items. */
export function ThreadReplyBatchCard({
  proposals,
  repo,
  number,
  collapsed = false,
  onToggleCollapse,
}: {
  proposals: ProposalWithAction[];
  repo: string;
  number: number;
  collapsed?: boolean;
  onToggleCollapse?: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const me = useMe().data;
  const [unchecked, setUnchecked] = useState<Set<string>>(() => new Set());
  const [asMe, setAsMe] = useState(readAsMe);
  const [postLangOverride, setPostLangOverride] = useState<PostLanguageChoice | null>(null);
  const [editingIds, setEditingIds] = useState<Set<string>>(() => new Set());
  const [draftBodies, setDraftBodies] = useState<Record<string, string>>({});
  const [itemErrors, setItemErrors] = useState<Record<string, unknown>>({});
  const [batchError, setBatchError] = useState<unknown>(null);
  const [rejectGen, setRejectGen] = useState(0);
  const masterRef = useRef<HTMLInputElement>(null);

  const decidable = useMemo(() => proposals.filter(isDecidableThreadReply), [proposals]);
  const decidableIds = useMemo(() => decidable.map((p) => p.id), [decidable]);
  const selectedIds = useMemo(() => selectedThreadReplyIds(proposals, unchecked), [proposals, unchecked]);
  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);
  const allSelected = decidableIds.length > 0 && selectedIds.length === decidableIds.length;
  const someSelected = selectedIds.length > 0 && selectedIds.length < decidableIds.length;

  useEffect(() => {
    if (masterRef.current) masterRef.current.indeterminate = someSelected;
  }, [someSelected]);

  const canAsMe = !!me?.can_post_as_me;
  const postAsMe = canAsMe && asMe;
  const repoPubLang: "en" | "zh" = (proposals[0]?.public_language ?? "en").toLowerCase().startsWith("zh") ? "zh" : "en";
  const postLang: PostLanguageChoice = postLangOverride ?? me?.language_prefs?.post_language ?? "repo";
  const effectivePostLang: "en" | "zh" = postLang === "repo" ? repoPubLang : postLang;

  const hasUnsavedEdit = (p: ProposalWithAction): boolean => {
    const orig = str(p.action?.action.payload.body);
    return draftBodies[p.id] !== undefined && (editingIds.has(p.id) || draftBodies[p.id] !== orig);
  };
  const anyEdited = proposals.some((p) => selectedSet.has(p.id) && hasUnsavedEdit(p));
  const willTranslateOnPost = useMemo(
    () =>
      proposals.some((p) => {
        if (!selectedSet.has(p.id)) return false;
        const orig = str(p.action?.action.payload.body);
        const text = draftBodies[p.id] !== undefined && (editingIds.has(p.id) || draftBodies[p.id] !== orig) ? draftBodies[p.id] : orig;
        return text.trim().length > 0 && detectTextLanguage(text) !== effectivePostLang;
      }),
    [proposals, selectedSet, draftBodies, editingIds, effectivePostLang],
  );

  const batchApprove = useAct(async (as?: boolean) => {
    batchReject.reset();
    const mine = as ?? postAsMe;
    const chosen = proposals.filter((p) => selectedSet.has(p.id));
    let succeeded = 0;
    const failed: { id: string; error: unknown }[] = [];
    const nextErrors: Record<string, unknown> = {};
    for (const p of chosen) {
      const payload = (p.action?.action.payload ?? {}) as Record<string, unknown>;
      const edited = hasUnsavedEdit(p) ? { ...payload, body: draftBodies[p.id] } : undefined;
      watchAction(p.action_id, actionTitle("thread.reply", number, t));
      try {
        await api.post(`/api/proposals/${p.id}/approve`, {
          ...(edited ? { payload: edited } : {}),
          ...(mine ? { as_me: true } : {}),
          post_language: postLang,
        });
        succeeded += 1;
        setEditingIds((prev) => {
          if (!prev.has(p.id)) return prev;
          const next = new Set(prev);
          next.delete(p.id);
          return next;
        });
        setDraftBodies((prev) => {
          if (!(p.id in prev)) return prev;
          const next = { ...prev };
          delete next[p.id];
          return next;
        });
      } catch (e) {
        unwatchAction(p.action_id);
        failed.push({ id: p.id, error: e });
        nextErrors[p.id] = e;
      }
    }
    setItemErrors(nextErrors);
    if (succeeded === 0 && failed.length > 0) {
      setBatchError(failed[0].error);
      throw failed[0].error;
    }
    setBatchError(failed.length > 0 ? failed[0].error : null);
    return { succeeded, failed: failed.length };
  }, PROPOSAL_KEYS);

  const batchReject = useAct(async (reason: string) => {
    batchApprove.reset();
    const chosen = proposals.filter((p) => selectedSet.has(p.id));
    let succeeded = 0;
    const failed: { id: string; error: unknown }[] = [];
    const nextErrors: Record<string, unknown> = {};
    for (const p of chosen) {
      try {
        await api.post(`/api/proposals/${p.id}/reject`, { reason });
        succeeded += 1;
      } catch (e) {
        failed.push({ id: p.id, error: e });
        nextErrors[p.id] = e;
      }
    }
    setItemErrors(nextErrors);
    if (succeeded === 0 && failed.length > 0) {
      setBatchError(failed[0].error);
      throw failed[0].error;
    }
    setBatchError(failed.length > 0 ? failed[0].error : null);
    return { succeeded, failed: failed.length };
  }, PROPOSAL_KEYS);

  const busy = batchApprove.isPending || batchReject.isPending;
  const heads = new Set(proposals.map((p) => p.action?.action.head_sha ?? "").filter(Boolean));
  const sharedHead = heads.size === 1 ? [...heads][0] : "";
  const requesters = new Set(proposals.map((p) => p.requester ?? p.requested_by ?? "").filter(Boolean));
  const sharedRequester = requesters.size === 1 ? [...requesters][0] : "";
  const latestCreatedAt = proposals.reduce<string | null>(
    (best, p) => (!best || (Date.parse(p.created_at) || 0) > (Date.parse(best) || 0) ? p.created_at : best),
    null,
  );
  const findingsSummary = proposals
    .map((p) => threadReplyContext(p)?.finding)
    .filter((f): f is string => Boolean(f));
  const approveBaseLabel = postAsMe ? t("Post as me") : t("Post");
  const approveLabel = `${approveBaseLabel} (${selectedIds.length})`;

  return (
    <div className="proposal thread-reply-batch">
      <div className="row">
        {onToggleCollapse && (
          <button
            type="button"
            className="ghost icon sm"
            aria-expanded={!collapsed}
            aria-label={collapsed ? t("Expand") : t("Collapse")}
            title={collapsed ? t("Expand") : t("Collapse")}
            onClick={onToggleCollapse}
          >
            <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={14} />
          </button>
        )}
        {decidableIds.length > 0 && (
          <input
            ref={masterRef}
            type="checkbox"
            aria-label={t("Select all thread replies")}
            checked={allSelected}
            disabled={busy}
            onChange={() => setUnchecked((u) => toggleAllThreadReplies(u, decidableIds))}
          />
        )}
        <strong>{t("Reply in threads")}</strong>
        <span className="pill status-info">{proposals.length}</span>
        {collapsed && findingsSummary.length > 0 && (
          <span className="small muted">{findingsSummary.join(", ")}</span>
        )}
        <Link to={prPath(repo, number)} className="small">
          {repo}#{number}
        </Link>
        {sharedHead && <span className="mono muted">{sharedHead.slice(0, 7)}</span>}
        <Status value="pending" />
        <span className="muted small right">
          {sharedRequester ? `${t("requested by")} ${sharedRequester === me?.login ? t("you") : sharedRequester} · ` : ""}
          {latestCreatedAt && <When at={latestCreatedAt} />}
        </span>
      </div>
      {!collapsed && (
        <div className="thread-reply-batch-items">
          {proposals.map((p) => {
            const decidableItem = isDecidableThreadReply(p);
            const editing = editingIds.has(p.id);
            const savedBody = str(p.action?.action.payload.body);
            return (
              <ThreadReplyBatchItem
                key={p.id}
                proposal={p}
                checked={selectedSet.has(p.id)}
                decidable={decidableItem}
                busy={busy}
                editing={editing}
                draftBody={draftBodies[p.id] ?? savedBody}
                postLang={postLang}
                repoPubLang={repoPubLang}
                itemError={itemErrors[p.id]}
                onToggle={() => setUnchecked((u) => toggleThreadReplySelected(u, p.id))}
                onStartEdit={(initialBody) => {
                  setDraftBodies((prev) => ({ ...prev, [p.id]: prev[p.id] ?? initialBody }));
                  setEditingIds((prev) => new Set(prev).add(p.id));
                }}
                onChangeDraft={(nextBody) => setDraftBodies((prev) => ({ ...prev, [p.id]: nextBody }))}
                onDiscardEdit={() => {
                  setEditingIds((prev) => {
                    const next = new Set(prev);
                    next.delete(p.id);
                    return next;
                  });
                  setDraftBodies((prev) => {
                    const next = { ...prev };
                    delete next[p.id];
                    return next;
                  });
                }}
                onSaved={() => {
                  setEditingIds((prev) => {
                    const next = new Set(prev);
                    next.delete(p.id);
                    return next;
                  });
                  setDraftBodies((prev) => {
                    const next = { ...prev };
                    delete next[p.id];
                    return next;
                  });
                }}
              />
            );
          })}
        </div>
      )}
      {decidableIds.length === 0 ? (
        <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <span className="small muted">
            {sharedRequester
              ? `${t("A maintainer of the repository, or the person who asked for it, decides this:")} @${sharedRequester}.`
              : t("A maintainer of the repository decides this.")}
          </span>
        </div>
      ) : (
        <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <div className="split-button">
            <button
              className="primary"
              disabled={busy || selectedIds.length === 0}
              onClick={() =>
                batchApprove.mutate(undefined, {
                  onSuccess: ({ succeeded, failed }) => {
                    if (failed > 0) {
                      toast({ title: t("Some thread replies failed"), icon: "x" });
                    } else if (succeeded > 0) {
                      toast({
                        title: `${succeeded} ${t(succeeded === 1 ? "thread reply approved" : "thread replies approved")}`,
                        icon: "check",
                      });
                    }
                  },
                })
              }
            >
              <Icon name="check" size={14} />
              {batchApprove.isPending
                ? willTranslateOnPost
                  ? t("Translating & posting…")
                  : t("Posting…")
                : anyEdited
                  ? `${approveLabel} (${t("edited")})`
                  : approveLabel}
            </button>
            {canAsMe && (
              <Popover
                align="left"
                label={t("Post as")}
                trigger={(open, toggle) => (
                  <button
                    className="primary caret"
                    aria-label={t("Post as")}
                    aria-expanded={open}
                    disabled={busy}
                    onClick={toggle}
                  >
                    <Icon name="chevronDown" size={14} />
                  </button>
                )}
              >
                {(close) => (
                  <>
                    <MenuItem
                      checked={asMe}
                      onClick={() => {
                        setAsMe(true);
                        saveAsMe(true);
                        close();
                      }}
                    >
                      {t("Post as me")} (@{me?.login})
                    </MenuItem>
                    <MenuItem
                      checked={!asMe}
                      onClick={() => {
                        setAsMe(false);
                        saveAsMe(false);
                        close();
                      }}
                    >
                      {t("Post as the service account")}
                    </MenuItem>
                  </>
                )}
              </Popover>
            )}
          </div>
          <select
            value={postLang}
            onChange={(e) => setPostLangOverride(e.target.value as PostLanguageChoice)}
            aria-label={t("Posting language")}
            title={t("Language used when posting to GitHub (independent of display language)")}
            disabled={busy}
          >
            <option value="repo">{`${t("Post in")}: ${t("Repo public")} (${LANGUAGE_CODE_LABEL[repoPubLang]})`}</option>
            <option value="en">{`${t("Post in")}: English`}</option>
            <option value="zh">{`${t("Post in")}: 中文`}</option>
          </select>
          <RejectButton
            key={rejectGen}
            quiet
            busy={batchReject.isPending}
            disabled={busy || selectedIds.length === 0}
            suffix={` (${selectedIds.length})`}
            onReject={(reason) =>
              batchReject.mutate(reason, {
                onSuccess: ({ succeeded, failed }) => {
                  setRejectGen((g) => g + 1);
                  if (failed > 0) {
                    toast({ title: t("Some thread replies failed"), icon: "x" });
                  } else if (succeeded > 0) {
                    toast({
                      title: `${succeeded} ${t(succeeded === 1 ? "thread reply rejected" : "thread replies rejected")}`,
                      icon: "check",
                    });
                  }
                },
              })
            }
          />
          {selectedIds.length < decidableIds.length && (
            <span className="small muted right">
              {selectedIds.length}/{decidableIds.length} {t("selected")}
            </span>
          )}
        </div>
      )}
      <ErrorBox error={batchApprove.error || batchReject.error || batchError} />
    </div>
  );
}
