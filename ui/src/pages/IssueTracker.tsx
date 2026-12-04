// Interactive management workspace for multi-task tracking / contribution-assignment
// issues: Pending Comment Inbox, Task Board with cross-repo PR reconciliation & drift
// sync, Contributor workload view, and batched diff-previewed issue.edit proposals.

import { useEffect, useMemo, useState } from "react";
import {
  api,
  type AnalyzedComment,
  type BodyUpdatePreview,
  type CommentIntent,
  type LinkedPr,
  type TaskStatus,
  type TaskUpdateOp,
  type TrackingBoard,
  type TrackingTask,
} from "../api";
import { Person } from "../avatar";
import { Diff, Empty, ErrorBox, Section, useAct, When } from "../components";
import { useT } from "../i18n";
import { Icon } from "../icons";
import { Markdown } from "../markdown";
import { openJob } from "../openJob";
import { Tabs, useToast } from "../ui";

const STATUS_META: Record<TaskStatus, { label: string; tone: string }> = {
  done: { label: "Done", tone: "status-ok" },
  pr_merged: { label: "PR merged", tone: "status-ok" },
  pr_open: { label: "PR open", tone: "status-info" },
  in_progress: { label: "In progress", tone: "status-warn" },
  stale: { label: "Stale", tone: "status-bad" },
  open: { label: "Unclaimed", tone: "" },
};

const INTENT_META: Record<CommentIntent, { label: string; tone: string }> = {
  claim: { label: "Claim", tone: "status-info" },
  proposal: { label: "New proposal", tone: "status-warn" },
  pr_update: { label: "PR update", tone: "status-ok" },
  question: { label: "Question", tone: "status-warn" },
  progress: { label: "Progress", tone: "" },
};

function shortPrRef(pr: LinkedPr, issueRepo: string): string {
  return pr.repo.toLowerCase() === issueRepo.toLowerCase() ? `#${pr.number}` : `${pr.repo}#${pr.number}`;
}

function commentPreview(body: string): string {
  const lines = body
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith(">"));
  const joined = (lines.length ? lines : [body.trim()]).join(" ").replace(/\s+/g, " ").trim();
  return joined.length > 120 ? `${joined.slice(0, 120)}…` : joined;
}

function PrChip({ pr, issueRepo }: { pr: LinkedPr; issueRepo: string }) {
  const t = useT();
  const state = pr.state.toUpperCase();
  const tone =
    state === "MERGED" ? "status-ok" : state === "OPEN" ? (pr.is_draft ? "" : "status-info") : "status-bad";
  const stateLabel = state === "MERGED" ? t("Merged") : state === "CLOSED" ? t("Closed") : pr.is_draft ? t("Draft") : t("Open");
  const ref = shortPrRef(pr, issueRepo);
  return (
    <a
      href={pr.url || `https://github.com/${pr.repo}/pull/${pr.number}`}
      target="_blank"
      rel="noreferrer"
      className={`pill ${tone}`}
      style={{ textDecoration: "none", display: "inline-flex", gap: 4, alignItems: "center" }}
      title={pr.title ? `${ref}: ${pr.title}` : ref}
    >
      <Icon name="pr" size={11} />
      <span>{ref}</span>
      <span style={{ opacity: 0.78 }}>· {stateLabel}</span>
    </a>
  );
}

export function IssueTracker({
  board,
  issueBody,
  issueComments,
  base,
  agent,
  keys,
  triaging = false,
}: {
  board: TrackingBoard;
  issueBody: string;
  issueComments: { id: number; author: string; body: string; created_at: string | null }[];
  base: string;
  agent: string;
  keys: string[][];
  triaging?: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const s = board.summary;

  const [tab, setTab] = useState<"inbox" | "board" | "contributors" | "raw">(
    s.pending_comments > 0 || (s.low_priority_comments ?? 0) > 0 ? "inbox" : "board",
  );
  const [showAllComments, setShowAllComments] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set());
  const [lowSectionOpen, setLowSectionOpen] = useState(true);
  const [expandedLowIds, setExpandedLowIds] = useState<Set<number>>(() => new Set());

  // Task board filters
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [tagFilter, setTagFilter] = useState<string>("");
  const [sectionFilter, setSectionFilter] = useState<string>("");
  const [contributorFilter, setContributorFilter] = useState<string>("");
  const [search, setSearch] = useState("");

  // Inline editors & add-task drawer
  const [editingTaskId, setEditingTaskId] = useState<string | null>(null);
  const [addingTask, setAddingTask] = useState(false);
  const [addPrefill, setAddPrefill] = useState<{
    title?: string;
    assignee?: string;
    prs?: string[];
    section?: string;
  } | null>(null);

  // Staged body operations queue
  const [queue, setQueue] = useState<TaskUpdateOp[]>([]);
  const [showPreview, setShowPreview] = useState(false);
  const [preview, setPreview] = useState<BodyUpdatePreview | null>(null);
  const [previewErr, setPreviewErr] = useState<unknown>(null);
  const [pairedReply, setPairedReply] = useState("");
  const [showPairedReply, setShowPairedReply] = useState(false);

  // Comment-level AI reply instruction box
  const [replyInstrFor, setReplyInstrFor] = useState<number | null>(null);
  const [replyInstr, setReplyInstr] = useState("");

  // Mutations
  const draftCommentReply = useAct(
    (payload: { commentId: number; taskId?: string; instructions?: string }) =>
      api.post<{ run: string; event: string }>(`${base}/comments/${payload.commentId}/draft-reply`, {
        agent: agent || null,
        task_id: payload.taskId || null,
        instructions: payload.instructions || "",
      }),
    keys,
  );

  const nudgeDraft = useAct(
    (payload: {
      kind: "congrats" | "stale" | "welcome";
      task_title: string;
      assignee: string;
      prs?: string[];
      days_inactive?: number | null;
      scope?: string;
    }) => api.post<{ proposal_id: string | null }>(`${base}/tasks/nudge-draft`, payload),
    keys,
  );

  const applyQueue = useAct(
    (payload: { operations: TaskUpdateOp[]; reply_body?: string }) =>
      api.post<{ edit_proposal_id: string | null; reply_proposal_id: string | null }>(`${base}/tasks/apply`, {
        operations: payload.operations.map(({ _label: _, ...op }) => op),
        reply_body: payload.reply_body ?? "",
      }),
    keys,
  );

  const resolveComments = useAct(
    (payload: { comment_ids: number[]; resolved: boolean }) =>
      api.post<{ comment_ids: number[]; count: number; resolved: boolean }>(`${base}/comments/resolve`, payload),
    keys,
  );

  const triageComments = useAct(
    (payload: { force?: boolean }) =>
      api.post<{ run: string; event: string }>(`${base}/comments/triage`, {
        agent: agent || null,
        force: payload.force ?? false,
      }),
    keys,
  );

  // Refresh diff preview whenever queue changes while preview panel is open
  useEffect(() => {
    if (!showPreview || queue.length === 0) {
      setPreview(null);
      setPreviewErr(null);
      return;
    }
    let cancelled = false;
    api
      .post<BodyUpdatePreview>(`${base}/tasks/preview`, {
        operations: queue.map(({ _label: _, ...op }) => op),
      })
      .then((res) => {
        if (!cancelled) {
          setPreview(res);
          setPreviewErr(null);
        }
      })
      .catch((err) => {
        if (!cancelled) setPreviewErr(err);
      });
    return () => {
      cancelled = true;
    };
  }, [base, queue, showPreview]);

  const stageOp = (op: TaskUpdateOp) => {
    setQueue((prev) => {
      // Deduplicate in-place edits targeting the same line_index
      if (op.op !== "add_task" && op.line_index != null) {
        const filtered = prev.filter((x) => x.op === "add_task" || x.line_index !== op.line_index);
        return [...filtered, op];
      }
      return [...prev, op];
    });
  };

  const stageDriftForTask = (task: TrackingTask) => {
    if (!task.drift) return;
    const d = task.drift;
    stageOp({
      op: "set_status",
      line_index: task.line_index,
      checked: d.done,
      assignee: d.assignee,
      prs: d.prs,
      scope: d.scope,
      done: d.done,
      _label: `${task.title}: ${d.summary}`,
    });
  };

  const stageAllDrift = () => {
    const drifted = board.tasks.filter((task) => task.drift != null);
    for (const task of drifted) stageDriftForTask(task);
    if (drifted.length > 0) {
      setShowPreview(true);
      toast({
        title: t("Body sync updates staged"),
        body: `${drifted.length} ${t("task updates queued for diff preview")}`,
        icon: "check",
      });
    }
  };

  const stagedLines = useMemo(
    () => new Set(queue.filter((op) => op.op !== "add_task" && op.line_index != null).map((op) => op.line_index!)),
    [queue],
  );

  const allTags = useMemo(() => {
    const set = new Set<string>();
    for (const task of board.tasks) for (const tag of task.tags) set.add(tag);
    return [...set];
  }, [board.tasks]);

  const filteredTasks = useMemo(() => {
    const q = search.trim().toLowerCase();
    return board.tasks.filter((task) => {
      if (statusFilter === "drift" && !task.drift) return false;
      if (statusFilter !== "all" && statusFilter !== "drift" && task.status !== statusFilter) return false;
      if (tagFilter && !task.tags.includes(tagFilter)) return false;
      if (sectionFilter && task.section !== sectionFilter) return false;
      if (
        contributorFilter &&
        !task.assignees.some((a) => a.toLowerCase() === contributorFilter.toLowerCase())
      ) {
        return false;
      }
      if (q) {
        const hay = [
          task.title,
          task.description,
          task.section,
          task.subsection,
          task.tags.join(" "),
          task.assignees.join(" "),
          task.linked_prs.map((p) => `${p.repo}#${p.number} ${p.title}`).join(" "),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [board.tasks, statusFilter, tagFilter, sectionFilter, contributorFilter, search]);

  // Group filtered tasks by section -> subsection
  const groupedTasks = useMemo(() => {
    const groups: { section: string; subsection: string; items: TrackingTask[] }[] = [];
    for (const task of filteredTasks) {
      const last = groups[groups.length - 1];
      if (last && last.section === task.section && last.subsection === task.subsection) {
        last.items.push(task);
      } else {
        groups.push({ section: task.section, subsection: task.subsection, items: [task] });
      }
    }
    return groups;
  }, [filteredTasks]);

  const taskById = useMemo(() => new Map(board.tasks.map((task) => [task.id, task])), [board.tasks]);

  const unhandledComments = useMemo(
    () => board.comments.filter((c) => !c.is_maintainer && !c.handled && !c.resolved).reverse(),
    [board.comments],
  );
  const needsReplyComments = useMemo(
    () => unhandledComments.filter((c) => c.triage_needs_reply !== false),
    [unhandledComments],
  );
  const lowPriorityComments = useMemo(
    () => unhandledComments.filter((c) => c.triage_needs_reply === false),
    [unhandledComments],
  );
  const allComments = useMemo(() => [...board.comments].reverse(), [board.comments]);
  const untriagedCount = useMemo(
    () => unhandledComments.filter((c) => c.triage_needs_reply == null).length,
    [unhandledComments],
  );

  // Drop selected IDs that are no longer unhandled/unresolved after a refresh or mutation
  useEffect(() => {
    const valid = new Set(unhandledComments.map((c) => c.id));
    setSelectedIds((prev) => {
      if (prev.size === 0) return prev;
      let changed = false;
      const next = new Set<number>();
      for (const id of prev) {
        if (valid.has(id)) next.add(id);
        else changed = true;
      }
      return changed ? next : prev;
    });
  }, [unhandledComments]);

  const selectableIds = useMemo(() => {
    if (showAllComments) return unhandledComments.map((c) => c.id);
    return [
      ...needsReplyComments.map((c) => c.id),
      ...(lowSectionOpen ? lowPriorityComments.map((c) => c.id) : []),
    ];
  }, [showAllComments, unhandledComments, needsReplyComments, lowSectionOpen, lowPriorityComments]);

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleResolve = (ids: number[], bodyNote?: string) => {
    if (ids.length === 0) return;
    resolveComments.mutate(
      { comment_ids: ids, resolved: true },
      {
        onSuccess: () => {
          setSelectedIds((prev) => {
            if (prev.size === 0) return prev;
            const next = new Set(prev);
            for (const id of ids) next.delete(id);
            return next;
          });
          toast({
            title: ids.length === 1 ? t("Comment resolved") : `${ids.length} ${t("comments resolved")}`,
            body: bodyNote || t("Hidden from pending comments without posting to GitHub."),
            icon: "check",
            action: {
              label: t("Undo"),
              onClick: () => resolveComments.mutate({ comment_ids: ids, resolved: false }),
            },
          });
        },
      },
    );
  };

  const handleReopen = (id: number) => {
    resolveComments.mutate(
      { comment_ids: [id], resolved: false },
      {
        onSuccess: () => toast({ title: t("Comment reopened"), icon: "refresh" }),
      },
    );
  };

  const makeCardProps = (c: AnalyzedComment) => ({
    c,
    issueRepo: board.repo,
    taskById,
    stagedLines,
    selected: selectedIds.has(c.id),
    onToggleSelect: () => toggleSelect(c.id),
    onResolve: () => handleResolve([c.id], `@${c.author}`),
    onReopen: () => handleReopen(c.id),
    instrOpen: replyInstrFor === c.id,
    instrValue: replyInstr,
    onToggleInstr: () => {
      setReplyInstrFor((cur) => (cur === c.id ? null : c.id));
      setReplyInstr("");
    },
    onInstrChange: setReplyInstr,
    busy: draftCommentReply.isPending || nudgeDraft.isPending || resolveComments.isPending,
    onAiReply: (instructions: string) => {
      draftCommentReply.mutate(
        { commentId: c.id, taskId: c.matched_task_ids[0], instructions },
        {
          onSuccess: (res) => {
            setReplyInstrFor(null);
            setReplyInstr("");
            toast({
              title: t("Codebase-aware reply started"),
              body: `@${c.author} — ${t("Inspecting the repository to draft a tailored reply.")}`,
              icon: "sparkles",
              action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
            });
          },
        },
      );
    },
    onStageFromComment: () => {
      if (c.matched_task_ids.length > 0) {
        let count = 0;
        for (const tid of c.matched_task_ids) {
          const task = taskById.get(tid);
          if (!task) continue;
          if (task.drift) {
            stageDriftForTask(task);
            count++;
          } else {
            const prs = c.mentioned_prs.map((p) => shortPrRef(p, board.repo));
            stageOp({
              op: "set_status",
              line_index: task.line_index,
              checked: false,
              assignee: c.author,
              prs,
              scope: c.suggested_scope,
              done: false,
              _label: `${task.title}: @${c.author}${prs.length ? ` (${prs.join(", ")})` : ""}`,
            });
            count++;
          }
        }
        if (count > 0) {
          setShowPreview(true);
          toast({ title: t("Staged body update from comment"), icon: "check" });
        }
      } else {
        setAddPrefill({
          title: c.proposed_title || "",
          assignee: c.author,
          prs: c.mentioned_prs.map((p) => shortPrRef(p, board.repo)),
          section: board.sections[0]?.section || "",
        });
        setAddingTask(true);
        setTab("board");
      }
    },
    onQuickWelcome: () => {
      const firstTask = c.matched_task_ids.length ? taskById.get(c.matched_task_ids[0]) : undefined;
      nudgeDraft.mutate(
        {
          kind: "welcome",
          task_title: firstTask?.title || c.proposed_title || "this task",
          assignee: c.author,
          prs: c.mentioned_prs.map((p) => shortPrRef(p, board.repo)),
          scope: c.suggested_scope,
        },
        {
          onSuccess: () => toast({ title: t("Welcome reply draft created"), icon: "check" }),
        },
      );
    },
  });

  const jumpToStatus = (st: string) => {
    setStatusFilter(st);
    setTab("board");
  };

  const donePct = s.total > 0 ? Math.round((s.done / s.total) * 100) : 0;
  const activePct = s.total > 0 ? Math.round(((s.pr_merged + s.pr_open + s.in_progress) / s.total) * 100) : 0;

  const trackerTabs = [
    { id: "inbox" as const, label: t("Pending comments"), count: s.pending_comments },
    { id: "board" as const, label: t("Task board"), count: s.total },
    { id: "contributors" as const, label: t("Contributors"), count: board.contributors.length },
    { id: "raw" as const, label: t("Original Markdown") },
  ];

  const mutationError =
    draftCommentReply.error ||
    nudgeDraft.error ||
    applyQueue.error ||
    resolveComments.error ||
    triageComments.error ||
    previewErr;

  return (
    <div className="stack" style={{ gap: 14 }}>
      {/* KPI Overview + One-click Sync Strip */}
      <div className="card stack" style={{ gap: 10, padding: "12px 14px" }}>
        <div className="row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
          <div className="row" style={{ gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <strong>{t("Task tracker progress")}</strong>
            <span className="small muted num">
              {s.done} / {s.total} {t("done")} ({donePct}%)
            </span>
          </div>
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            {s.drift_count > 0 && (
              <button className="primary sm" onClick={stageAllDrift}>
                <Icon name="refresh" size={13} />
                {t("Queue all body syncs")} ({s.drift_count})
              </button>
            )}
            <button
              className="sm"
              onClick={() => {
                setAddPrefill(null);
                setAddingTask((v) => !v);
                setTab("board");
              }}
            >
              <Icon name="plus" size={13} />
              {t("Add task")}
            </button>
          </div>
        </div>

        {/* Progress Bar */}
        <div
          style={{
            display: "flex",
            height: 8,
            borderRadius: 99,
            background: "var(--surface-2)",
            overflow: "hidden",
            border: "1px solid var(--border)",
          }}
        >
          <div style={{ width: `${donePct}%`, background: "var(--ok)" }} title={`${t("Done")}: ${s.done}`} />
          <div style={{ width: `${activePct}%`, background: "var(--accent)" }} title={`${t("Active")}: ${s.pr_merged + s.pr_open + s.in_progress}`} />
        </div>

        {/* Clickable KPI chips */}
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <button type="button" className="pill status-ok" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("done")}>
            {t("Done")}: {s.done}
          </button>
          {s.pr_merged > 0 && (
            <button type="button" className="pill status-ok" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("pr_merged")}>
              🎉 {t("PR merged (check off)")}: {s.pr_merged}
            </button>
          )}
          <button type="button" className="pill status-info" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("pr_open")}>
            {t("PR open")}: {s.pr_open}
          </button>
          <button type="button" className="pill status-warn" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("in_progress")}>
            {t("In progress")}: {s.in_progress}
          </button>
          <button type="button" className="pill" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("open")}>
            {t("Unclaimed")}: {s.open}
          </button>
          {s.drift_count > 0 && (
            <button type="button" className="pill status-info" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("drift")}>
              {t("Body out of sync")}: {s.drift_count}
            </button>
          )}
          {s.stale_count > 0 && (
            <button type="button" className="pill status-bad" style={{ border: 0, cursor: "pointer" }} onClick={() => jumpToStatus("stale")}>
              {t("Stale claims")}: {s.stale_count}
            </button>
          )}
          {s.pending_comments > 0 && (
            <button type="button" className="pill status-warn" style={{ border: 0, cursor: "pointer" }} onClick={() => setTab("inbox")}>
              {t("Pending comments")}: {s.pending_comments}
            </button>
          )}
        </div>
      </div>

      {!!mutationError && <ErrorBox error={mutationError} />}

      {/* Staged Pending Body Changes Tray */}
      {queue.length > 0 && (
        <div
          className="card stack"
          style={{
            gap: 10,
            padding: "12px 14px",
            borderColor: "var(--accent)",
            background: "var(--surface-2)",
          }}
        >
          <div className="row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            <div className="row" style={{ gap: 8, alignItems: "center" }}>
              <strong>
                {t("Staged issue body updates")} ({queue.length})
              </strong>
              <span className="small muted">{t("Batched into one editable update, posted as you.")}</span>
            </div>
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              <button className="sm" onClick={() => setShowPreview((v) => !v)}>
                <Icon name="eye" size={13} />
                {showPreview ? t("Hide diff") : t("Preview diff")}
              </button>
              <button className="ghost sm" onClick={() => setShowPairedReply((v) => !v)}>
                <Icon name="message" size={13} />
                {showPairedReply ? t("Hide paired reply") : t("Also draft reply")}
              </button>
              <button
                className="primary sm"
                disabled={applyQueue.isPending}
                onClick={() =>
                  applyQueue.mutate(
                    { operations: queue, reply_body: showPairedReply ? pairedReply : "" },
                    {
                      onSuccess: () => {
                        setQueue([]);
                        setPreview(null);
                        setShowPreview(false);
                        setPairedReply("");
                        setShowPairedReply(false);
                        toast({
                          title: t("Issue edit proposal created"),
                          body: t("Review the diff above and approve it as yourself to update the issue."),
                          icon: "check",
                        });
                      },
                    },
                  )
                }
              >
                <Icon name="check" size={13} />
                {applyQueue.isPending ? t("Creating…") : t("Create issue edit proposal")}
              </button>
              <button className="ghost sm" onClick={() => setQueue([])}>
                {t("Clear")}
              </button>
            </div>
          </div>

          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            {queue.map((op, i) => (
              <span key={i} className="pill status-info" style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
                <span>{op._label || (op.op === "add_task" ? `+ ${op.title}` : op.op === "release" ? `Release L${op.line_index}` : `Update L${op.line_index}`)}</span>
                <button
                  type="button"
                  style={{ border: 0, background: "transparent", cursor: "pointer", padding: 0, color: "inherit", lineHeight: 1 }}
                  aria-label={t("Remove")}
                  onClick={() => setQueue((prev) => prev.filter((_, idx) => idx !== i))}
                >
                  ×
                </button>
              </span>
            ))}
          </div>

          {showPairedReply && (
            <div className="stack" style={{ gap: 4 }}>
              <label className="small muted">{t("Optional paired comment reply (submitted alongside the body edit)")}</label>
              <textarea
                rows={3}
                value={pairedReply}
                onChange={(e) => setPairedReply(e.target.value)}
                placeholder={t("e.g., Welcome @contributor! I've updated the tracker with your claim and PR.")}
              />
            </div>
          )}

          {showPreview && preview && (
            <div className="stack" style={{ gap: 4 }}>
              <span className="small muted">
                {t("Exact Markdown diff")} ({preview.changed_lines} {t("changed lines")}):
              </span>
              {preview.diff ? <Diff text={preview.diff} /> : <span className="small muted">{t("No diff against current body.")}</span>}
            </div>
          )}
        </div>
      )}

      <Tabs tabs={trackerTabs} active={tab} onChange={(id) => setTab(id as typeof tab)} />

      {/* TAB 1: PENDING COMMENT INBOX */}
      {tab === "inbox" && (
        <Section
          title={showAllComments ? `${t("All comments")} (${board.comments.length})` : `${t("Pending comments")} (${s.pending_comments})`}
          aside={
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              <button
                className="sm"
                disabled={unhandledComments.length === 0 || triageComments.isPending}
                title={
                  untriagedCount > 0
                    ? t("Classify unhandled comments with the quick model")
                    : t("Re-run quick-model triage on all pending comments")
                }
                onClick={() =>
                  triageComments.mutate(
                    { force: untriagedCount === 0 },
                    {
                      onSuccess: (res) =>
                        toast({
                          title: res.run === "joined" ? t("AI triage already running") : t("AI triage started"),
                          body: t("Classifying pending comments using the quick model."),
                          icon: "sparkles",
                          action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
                        }),
                    },
                  )
                }
              >
                {triaging || triageComments.isPending ? (
                  <>
                    <span className="pulse" />
                    {t("Triaging…")}
                  </>
                ) : (
                  <>
                    <Icon name="sparkles" size={13} />
                    {t("AI triage")}
                  </>
                )}
              </button>
              <button className="ghost sm" onClick={() => setShowAllComments((v) => !v)}>
                {showAllComments ? t("Show pending only") : `${t("Show all comments")} (${board.comments.length})`}
              </button>
            </div>
          }
        >
          {/* Multi-select toolbar */}
          {selectableIds.length > 0 && (
            <div
              className="row"
              style={{
                justifyContent: "space-between",
                gap: 8,
                flexWrap: "wrap",
                alignItems: "center",
                padding: "6px 10px",
                marginBottom: 10,
                borderRadius: 8,
                background: selectedIds.size > 0 ? "var(--surface-2)" : undefined,
                border: `1px solid ${selectedIds.size > 0 ? "var(--accent)" : "var(--border)"}`,
              }}
            >
              <div className="row small" style={{ gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="ghost sm"
                  onClick={() => {
                    const allSelected = selectableIds.every((id) => selectedIds.has(id));
                    if (allSelected) {
                      setSelectedIds(new Set());
                    } else {
                      setSelectedIds(new Set(selectableIds));
                    }
                  }}
                >
                  {selectableIds.every((id) => selectedIds.has(id)) ? t("Deselect all") : t("Select all")}
                </button>
                {selectedIds.size > 0 && (
                  <span className="muted num">
                    {selectedIds.size} {t("selected")}
                  </span>
                )}
              </div>
              {selectedIds.size > 0 && (
                <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="primary sm"
                    disabled={resolveComments.isPending}
                    onClick={() => handleResolve([...selectedIds])}
                  >
                    <Icon name="check" size={13} />
                    {t("Resolve selected")} ({selectedIds.size})
                  </button>
                  <button
                    type="button"
                    className="ghost sm"
                    onClick={() => setSelectedIds(new Set())}
                  >
                    {t("Clear selection")}
                  </button>
                </div>
              )}
            </div>
          )}

          {showAllComments ? (
            allComments.length === 0 ? (
              <Empty icon="check">{t("No comments yet.")}</Empty>
            ) : (
              <div className="stack" style={{ gap: 12 }}>
                {allComments.map((c) => (
                  <InboxCommentCard key={c.id} {...makeCardProps(c)} />
                ))}
              </div>
            )
          ) : unhandledComments.length === 0 ? (
            <Empty icon="check">
              {t("All contributor comments have been replied to.")}
            </Empty>
          ) : (
            <div className="stack" style={{ gap: 14 }}>
              {/* Expanded Needs reply section */}
              <div className="stack" style={{ gap: 10 }}>
                <div className="row" style={{ justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                  <strong className="small">
                    {t("Needs reply")} ({needsReplyComments.length})
                  </strong>
                </div>
                {needsReplyComments.length === 0 ? (
                  <div className="small muted" style={{ padding: "8px 10px", borderRadius: 8, border: "1px dashed var(--border)" }}>
                    {t("No comments currently need a reply.")}
                  </div>
                ) : (
                  <div className="stack" style={{ gap: 12 }}>
                    {needsReplyComments.map((c) => (
                      <InboxCommentCard key={c.id} {...makeCardProps(c)} />
                    ))}
                  </div>
                )}
              </div>

              {/* Compact / collapsible Likely no reply needed section */}
              {lowPriorityComments.length > 0 && (
                <div
                  className="stack"
                  style={{
                    gap: 8,
                    padding: "10px 12px",
                    borderRadius: 8,
                    border: "1px solid var(--border)",
                    background: "var(--surface-2)",
                  }}
                >
                  <div className="row" style={{ justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="ghost sm"
                      style={{ padding: "2px 4px", fontWeight: 600 }}
                      onClick={() => setLowSectionOpen((v) => !v)}
                    >
                      <Icon name={lowSectionOpen ? "chevronDown" : "chevronRight"} size={13} />
                      <span>
                        {t("Likely no reply needed")} ({lowPriorityComments.length})
                      </span>
                    </button>
                    <button
                      type="button"
                      className="sm"
                      disabled={resolveComments.isPending}
                      onClick={() =>
                        handleResolve(
                          lowPriorityComments.map((c) => c.id),
                          t("Resolved all low-priority comments without posting to GitHub."),
                        )
                      }
                    >
                      <Icon name="check" size={13} />
                      {t("Resolve all")} ({lowPriorityComments.length})
                    </button>
                  </div>

                  {lowSectionOpen && (
                    <div className="stack" style={{ gap: 6 }}>
                      {lowPriorityComments.map((c) =>
                        expandedLowIds.has(c.id) ? (
                          <div key={c.id} style={{ background: "var(--surface)", borderRadius: 8 }}>
                            <InboxCommentCard
                              {...makeCardProps(c)}
                              defaultExpanded
                              onCollapseOverride={() =>
                                setExpandedLowIds((prev) => {
                                  const next = new Set(prev);
                                  next.delete(c.id);
                                  return next;
                                })
                              }
                            />
                          </div>
                        ) : (
                          <div
                            key={c.id}
                            className="row small"
                            style={{
                              justifyContent: "space-between",
                              alignItems: "center",
                              gap: 8,
                              padding: "6px 8px",
                              borderRadius: 6,
                              background: "var(--surface)",
                              border: "1px solid var(--border)",
                              flexWrap: "wrap",
                            }}
                          >
                            <div className="row" style={{ gap: 8, alignItems: "center", flex: "1 1 280px", minWidth: 0 }}>
                              <input
                                type="checkbox"
                                checked={selectedIds.has(c.id)}
                                onChange={() => toggleSelect(c.id)}
                                aria-label={`${t("Select comment by")} @${c.author}`}
                              />
                              <Person login={c.author} />
                              <span
                                className="muted"
                                style={{
                                  overflow: "hidden",
                                  textOverflow: "ellipsis",
                                  whiteSpace: "nowrap",
                                  flex: "1 1 160px",
                                  minWidth: 0,
                                }}
                                title={c.body}
                              >
                                {commentPreview(c.body)}
                              </span>
                              {c.triage_reason && (
                                <span className="pill" style={{ opacity: 0.85, flexShrink: 0 }}>
                                  {c.triage_reason}
                                </span>
                              )}
                            </div>
                            <div className="row" style={{ gap: 4, flexShrink: 0 }}>
                              <button
                                type="button"
                                className="ghost sm"
                                onClick={() =>
                                  setExpandedLowIds((prev) => {
                                    const next = new Set(prev);
                                    next.add(c.id);
                                    return next;
                                  })
                                }
                              >
                                {t("Expand")}
                              </button>
                              <button
                                type="button"
                                className="sm"
                                disabled={resolveComments.isPending}
                                onClick={() => handleResolve([c.id], `@${c.author}`)}
                              >
                                <Icon name="check" size={12} />
                                {t("Resolve")}
                              </button>
                            </div>
                          </div>
                        ),
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </Section>
      )}

      {/* TAB 2: TASK BOARD */}
      {tab === "board" && (
        <div className="stack" style={{ gap: 12 }}>
          {addingTask && (
            <AddTaskForm
              sections={board.sections}
              prefill={addPrefill}
              onAdd={(op) => {
                stageOp(op);
                setAddingTask(false);
                setAddPrefill(null);
                setShowPreview(true);
                toast({ title: t("New task staged for issue body"), icon: "check" });
              }}
              onCancel={() => {
                setAddingTask(false);
                setAddPrefill(null);
              }}
            />
          )}

          {/* Filter Toolbar */}
          <div className="card stack" style={{ gap: 8, padding: "10px 12px" }}>
            <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
              {[
                { id: "all", label: `${t("All")} (${s.total})` },
                ...(s.drift_count > 0 ? [{ id: "drift", label: `${t("Needs sync")} (${s.drift_count})` }] : []),
                ...(s.pr_merged > 0 ? [{ id: "pr_merged", label: `${t("PR merged")} (${s.pr_merged})` }] : []),
                { id: "pr_open", label: `${t("PR open")} (${s.pr_open})` },
                { id: "in_progress", label: `${t("In progress")} (${s.in_progress})` },
                ...(s.stale > 0 ? [{ id: "stale", label: `${t("Stale")} (${s.stale})` }] : []),
                { id: "open", label: `${t("Unclaimed")} (${s.open})` },
                { id: "done", label: `${t("Done")} (${s.done})` },
              ].map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  className={statusFilter === opt.id ? "primary sm" : "ghost sm"}
                  onClick={() => setStatusFilter(opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t("Filter tasks by name, tag, contributor, or PR…")}
                style={{ flex: "1 1 220px", minWidth: 0 }}
              />
              {allTags.length > 0 && (
                <select value={tagFilter} onChange={(e) => setTagFilter(e.target.value)}>
                  <option value="">{t("All tags")}</option>
                  {allTags.map((tag) => (
                    <option key={tag} value={tag}>
                      [{tag}]
                    </option>
                  ))}
                </select>
              )}
              {board.sections.length > 1 && (
                <select value={sectionFilter} onChange={(e) => setSectionFilter(e.target.value)}>
                  <option value="">{t("All sections")}</option>
                  {board.sections.map((sec) => (
                    <option key={sec.section} value={sec.section}>
                      {sec.section}
                    </option>
                  ))}
                </select>
              )}
              {contributorFilter && (
                <span className="pill status-info" style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
                  <span>@{contributorFilter}</span>
                  <button
                    type="button"
                    style={{ border: 0, background: "transparent", cursor: "pointer", padding: 0, color: "inherit" }}
                    onClick={() => setContributorFilter("")}
                  >
                    ×
                  </button>
                </span>
              )}
            </div>
          </div>

          {groupedTasks.length === 0 ? (
            <Empty icon="issue">{t("No tasks match this filter.")}</Empty>
          ) : (
            groupedTasks.map((g, gi) => (
              <Section
                key={`${g.section}:${g.subsection}:${gi}`}
                title={g.subsection ? `${g.section} · ${g.subsection}` : g.section || t("Tasks")}
                aside={<span className="small muted">{g.items.length}</span>}
              >
                <div className="stack" style={{ gap: 8 }}>
                  {g.items.map((task) => {
                    const isStaged = stagedLines.has(task.line_index);
                    const isEditing = editingTaskId === task.id;
                    const meta = STATUS_META[task.status];
                    return (
                      <div
                        key={task.id}
                        className="stack"
                        style={{
                          gap: 6,
                          padding: "8px 10px",
                          borderRadius: 8,
                          border: `1px solid ${task.drift ? "var(--accent)" : "var(--border)"}`,
                          background: isStaged ? "var(--surface-2)" : undefined,
                        }}
                      >
                        <div className="row" style={{ justifyContent: "space-between", gap: 8, alignItems: "flex-start", flexWrap: "wrap" }}>
                          <div className="stack" style={{ gap: 3, flex: "1 1 320px", minWidth: 0 }}>
                            <div className="row" style={{ gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                              <span style={{ color: task.checked ? "var(--ok)" : "var(--muted)", fontWeight: 700 }}>
                                {task.checked ? "☑" : "☐"}
                              </span>
                              {task.tags.map((tag) => (
                                <span key={tag} className="pill" style={{ fontSize: 11 }}>
                                  {tag}
                                </span>
                              ))}
                              <strong style={{ textDecoration: task.checked ? "line-through" : undefined, opacity: task.checked ? 0.78 : 1 }}>
                                {task.title}
                              </strong>
                              <span className={`pill ${meta.tone}`}>
                                {t(meta.label)}
                                {task.status === "stale" && task.days_inactive != null ? ` · ${task.days_inactive}d` : ""}
                              </span>
                              {isStaged && <span className="pill status-info">✓ {t("Staged")}</span>}
                            </div>
                            {task.description && (
                              <div className="small muted" style={{ lineHeight: 1.4 }}>
                                <Markdown text={task.description} />
                              </div>
                            )}
                            <div className="row small" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                              {task.assignees.map((login) => (
                                <span key={login} className="row" style={{ gap: 4, alignItems: "center" }}>
                                  <Person login={login} />
                                </span>
                              ))}
                              {[...task.body_claims, ...task.inferred_claims]
                                .filter((cl) => cl.scope)
                                .slice(0, 2)
                                .map((cl, idx) => (
                                  <span key={idx} className="pill" style={{ fontSize: 11 }}>
                                    {cl.scope}
                                  </span>
                                ))}
                              {task.linked_prs.map((pr) => (
                                <PrChip key={`${pr.repo}#${pr.number}`} pr={pr} issueRepo={board.repo} />
                              ))}
                              {task.last_activity_at && (
                                <span className="muted">
                                  {t("last activity")} <When at={task.last_activity_at} />
                                </span>
                              )}
                            </div>
                          </div>

                          <div className="row" style={{ gap: 4, flexWrap: "wrap" }}>
                            {task.drift && (
                              <button
                                className="primary sm"
                                title={task.drift.summary}
                                onClick={() => stageDriftForTask(task)}
                              >
                                <Icon name="refresh" size={12} />
                                {isStaged ? t("Queued") : t("Sync to body")}
                              </button>
                            )}
                            {task.status === "pr_merged" && task.assignees[0] && (
                              <button
                                className="sm"
                                disabled={nudgeDraft.isPending}
                                onClick={() => {
                                  if (task.drift) stageDriftForTask(task);
                                  nudgeDraft.mutate(
                                    {
                                      kind: "congrats",
                                      task_title: task.title,
                                      assignee: task.assignees[0],
                                      prs: task.linked_prs.map((p) => shortPrRef(p, board.repo)),
                                    },
                                    {
                                      onSuccess: () => toast({ title: t("Congrats reply draft created"), icon: "check" }),
                                    },
                                  );
                                }}
                              >
                                🎉 {t("Done + congrats")}
                              </button>
                            )}
                            {task.status === "stale" && task.assignees[0] && (
                              <button
                                className="sm"
                                disabled={nudgeDraft.isPending}
                                onClick={() =>
                                  nudgeDraft.mutate(
                                    {
                                      kind: "stale",
                                      task_title: task.title,
                                      assignee: task.assignees[0],
                                      days_inactive: task.days_inactive,
                                    },
                                    {
                                      onSuccess: () => toast({ title: t("Check-in reply draft created"), icon: "check" }),
                                    },
                                  )
                                }
                              >
                                {t("Draft check-in")}
                              </button>
                            )}
                            <button
                              className="ghost sm"
                              onClick={() => setEditingTaskId(isEditing ? null : task.id)}
                            >
                              <Icon name="pencil" size={12} />
                              {isEditing ? t("Close") : t("Edit")}
                            </button>
                          </div>
                        </div>

                        {task.drift && (
                          <div className="small" style={{ color: "var(--accent)" }}>
                            ↳ {t("Body out of sync")}: {task.drift.summary}
                          </div>
                        )}

                        {isEditing && (
                          <TaskInlineEditor
                            task={task}
                            issueRepo={board.repo}
                            onStage={(op) => {
                              stageOp(op);
                              setEditingTaskId(null);
                              toast({ title: t("Task edit staged"), icon: "check" });
                            }}
                            onCancel={() => setEditingTaskId(null)}
                          />
                        )}
                      </div>
                    );
                  })}
                </div>
              </Section>
            ))
          )}
        </div>
      )}

      {/* TAB 3: CONTRIBUTORS WORKLOAD VIEW */}
      {tab === "contributors" && (
        <Section title={`${t("Contributors")} (${board.contributors.length})`}>
          {board.contributors.length === 0 ? (
            <Empty icon="list">{t("No tasks have been claimed yet.")}</Empty>
          ) : (
            <div className="stack" style={{ gap: 10 }}>
              {board.contributors.map((co) => (
                <div
                  key={co.login}
                  className="stack"
                  style={{ gap: 6, padding: "10px 12px", borderRadius: 8, border: "1px solid var(--border)" }}
                >
                  <div className="row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
                    <div className="row" style={{ gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                      <Person login={co.login} />
                      <span className="pill">{co.total} {t("tasks")}</span>
                      {co.done > 0 && <span className="pill status-ok">{co.done} {t("done")}</span>}
                      {co.pr_merged > 0 && <span className="pill status-ok">{co.pr_merged} {t("PR merged")}</span>}
                      {co.pr_open > 0 && <span className="pill status-info">{co.pr_open} {t("PR open")}</span>}
                      {co.in_progress > 0 && <span className="pill status-warn">{co.in_progress} {t("in progress")}</span>}
                      {co.stale > 0 && <span className="pill status-bad">{co.stale} {t("stale")}</span>}
                    </div>
                    <button
                      className="ghost sm"
                      onClick={() => {
                        setContributorFilter(co.login);
                        setStatusFilter("all");
                        setTab("board");
                      }}
                    >
                      {t("View tasks")} →
                    </button>
                  </div>
                  <div className="small muted">{co.task_titles.join(" · ")}</div>
                  {co.prs.length > 0 && (
                    <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                      {co.prs.map((pr) => (
                        <PrChip key={`${pr.repo}#${pr.number}`} pr={pr} issueRepo={board.repo} />
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </Section>
      )}

      {/* TAB 4: ORIGINAL MARKDOWN & ALL COMMENTS */}
      {tab === "raw" && (
        <div className="stack" style={{ gap: 14 }}>
          <Section title={t("Description")}>
            {issueBody ? <Markdown text={issueBody} /> : <span className="small muted">{t("No description provided.")}</span>}
          </Section>
          <Section title={`${t("Comments")} (${issueComments.length})`}>
            {issueComments.length === 0 ? (
              <span className="small muted">{t("No comments yet.")}</span>
            ) : (
              <div className="stack" style={{ gap: 12 }}>
                {issueComments.map((c) => (
                  <div key={c.id} className="stack" style={{ gap: 6, paddingBottom: 12, borderBottom: "1px solid var(--border)" }}>
                    <div className="row small muted" style={{ gap: 8 }}>
                      <Person login={c.author} />
                      <span>
                        <When at={c.created_at} />
                      </span>
                    </div>
                    <Markdown text={c.body} />
                  </div>
                ))}
              </div>
            )}
          </Section>
        </div>
      )}
    </div>
  );
}

function InboxCommentCard({
  c,
  issueRepo,
  taskById,
  stagedLines,
  selected,
  onToggleSelect,
  onResolve,
  onReopen,
  instrOpen,
  instrValue,
  onToggleInstr,
  onInstrChange,
  busy,
  onAiReply,
  onStageFromComment,
  onQuickWelcome,
  defaultExpanded,
  onCollapseOverride,
}: {
  c: AnalyzedComment;
  issueRepo: string;
  taskById: Map<string, TrackingTask>;
  stagedLines: Set<number>;
  selected: boolean;
  onToggleSelect: () => void;
  onResolve: () => void;
  onReopen: () => void;
  instrOpen: boolean;
  instrValue: string;
  onToggleInstr: () => void;
  onInstrChange: (v: string) => void;
  busy: boolean;
  onAiReply: (instructions: string) => void;
  onStageFromComment: () => void;
  onQuickWelcome: () => void;
  defaultExpanded?: boolean;
  onCollapseOverride?: () => void;
}) {
  const t = useT();
  const isPending = !c.is_maintainer && !c.handled && !c.resolved;
  const [expanded, setExpanded] = useState(defaultExpanded ?? isPending);
  const allMatchedStaged =
    c.matched_task_ids.length > 0 &&
    c.matched_task_ids.every((tid) => {
      const task = taskById.get(tid);
      return task ? stagedLines.has(task.line_index) : false;
    });

  return (
    <div
      className="stack"
      style={{
        gap: 8,
        padding: "10px 12px",
        borderRadius: 8,
        border: `1px solid ${
          selected
            ? "var(--accent)"
            : isPending && c.triage_needs_reply !== false
              ? "var(--warn)"
              : "var(--border)"
        }`,
      }}
    >
      <div className="row" style={{ justifyContent: "space-between", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        <div className="row small" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          {isPending && (
            <input
              type="checkbox"
              checked={selected}
              onChange={onToggleSelect}
              aria-label={`${t("Select comment by")} @${c.author}`}
            />
          )}
          <Person login={c.author} />
          <span className="muted">
            <When at={c.created_at} />
          </span>
          {c.is_maintainer ? (
            <span className="pill">{t("Maintainer")}</span>
          ) : c.handled ? (
            <span className="pill status-ok">
              {t("Replied")}
              {c.handled_by ? ` · @${c.handled_by}` : ""}
            </span>
          ) : c.resolved ? (
            <span className="pill" style={{ opacity: 0.78 }}>
              {t("Resolved")}
              {c.resolved_by ? ` · @${c.resolved_by}` : ""}
            </span>
          ) : c.triage_needs_reply === false ? (
            <span className="pill" style={{ opacity: 0.85 }}>
              {t("Likely no reply needed")}
            </span>
          ) : (
            <span className="pill status-warn">{t("Needs reply")}</span>
          )}
          {c.triage_reason && !c.is_maintainer && !c.handled && (
            <span className="pill" style={{ opacity: 0.82 }} title={t("AI triage reason")}>
              {c.triage_reason}
            </span>
          )}
          {c.intents.map((intent) => (
            <span key={intent} className={`pill ${INTENT_META[intent].tone}`}>
              {t(INTENT_META[intent].label)}
            </span>
          ))}
        </div>
        <div className="row" style={{ gap: 4 }}>
          {isPending && (
            <button
              type="button"
              className="sm"
              disabled={busy}
              title={t("Mark resolved without posting a GitHub comment")}
              onClick={onResolve}
            >
              <Icon name="check" size={12} />
              {t("Resolve")}
            </button>
          )}
          {!c.is_maintainer && !c.handled && c.resolved && (
            <button
              type="button"
              className="sm"
              disabled={busy}
              onClick={onReopen}
            >
              <Icon name="refresh" size={12} />
              {t("Reopen")}
            </button>
          )}
          <button
            type="button"
            className="ghost sm"
            onClick={() => (onCollapseOverride ? onCollapseOverride() : setExpanded((v) => !v))}
          >
            {expanded ? t("Collapse") : t("Expand")}
          </button>
        </div>
      </div>

      {/* Matched tasks, conflicts, and mentioned PRs */}
      {(c.matched_task_titles.length > 0 || c.conflicts.length > 0 || c.mentioned_prs.length > 0 || c.proposed_title) && (
        <div className="row small" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          {c.matched_task_titles.map((title) => (
            <span key={title} className="pill">
              {title}
            </span>
          ))}
          {c.proposed_title && (
            <span className="pill status-info">
              + {t("Proposed")}: {c.proposed_title}
            </span>
          )}
          {c.suggested_scope && <span className="pill">{t("Scope")}: {c.suggested_scope}</span>}
          {c.conflicts.map((cf) => (
            <span key={cf.task_id} className="pill status-bad">
              ⚠ {t("Already claimed by")} {cf.claimed_by.map((u) => `@${u}`).join(", ")}
            </span>
          ))}
          {c.mentioned_prs.map((pr) => (
            <PrChip key={`${pr.repo}#${pr.number}`} pr={pr} issueRepo={issueRepo} />
          ))}
        </div>
      )}

      {expanded && (
        <div style={{ paddingTop: 4 }}>
          <Markdown text={c.body} />
        </div>
      )}

      {!c.is_maintainer && (
        <div className="row" style={{ gap: 6, flexWrap: "wrap", paddingTop: 4, borderTop: "1px solid var(--border)" }}>
          <button className="primary sm" disabled={busy} onClick={() => onAiReply("")}>
            <Icon name="sparkles" size={13} />
            {t("AI draft reply (codebase)")}
          </button>
          <button className="ghost sm" title={t("Add extra reply instructions")} onClick={onToggleInstr}>
            <Icon name="pencil" size={12} />
          </button>
          <button className="sm" onClick={onStageFromComment}>
            <Icon name="plus" size={12} />
            {c.matched_task_ids.length > 0
              ? allMatchedStaged
                ? t("Body update queued")
                : t("Queue body update")
              : t("Add as new task")}
          </button>
          <button className="ghost sm" disabled={busy} onClick={onQuickWelcome}>
            {t("Quick welcome draft")}
          </button>
        </div>
      )}

      {instrOpen && (
        <div className="stack" style={{ gap: 6, paddingTop: 4 }}>
          <textarea
            rows={2}
            value={instrValue}
            onChange={(e) => onInstrChange(e.target.value)}
            placeholder={t("Optional instructions for the agent (e.g., ask them to target the companion repo or point to a specific hook).")}
          />
          <div className="row" style={{ gap: 6 }}>
            <button className="primary sm" disabled={busy} onClick={() => onAiReply(instrValue.trim())}>
              <Icon name="sparkles" size={13} />
              {t("Draft reply with instructions")}
            </button>
            <button className="ghost sm" onClick={onToggleInstr}>
              {t("Cancel")}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function TaskInlineEditor({
  task,
  issueRepo,
  onStage,
  onCancel,
}: {
  task: TrackingTask;
  issueRepo: string;
  onStage: (op: TaskUpdateOp) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const existingPrs = task.linked_prs.map((p) => shortPrRef(p, issueRepo));
  const firstClaim = task.body_claims[0] ?? task.inferred_claims[0];
  const [assignee, setAssignee] = useState(task.assignees[0] ?? "");
  const [scope, setScope] = useState(firstClaim?.scope ?? "");
  const [prsText, setPrsText] = useState(existingPrs.join(", "));
  const [done, setDone] = useState(task.checked || task.status === "pr_merged");
  const [appendClaim, setAppendClaim] = useState(false);

  return (
    <div className="stack" style={{ gap: 8, paddingTop: 8, borderTop: "1px solid var(--border)" }}>
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <label className="small" style={{ flex: "1 1 150px" }}>
          {t("Assignee (@login)")}
          <input value={assignee} onChange={(e) => setAssignee(e.target.value)} placeholder="username" style={{ width: "100%", marginTop: 2 }} />
        </label>
        <label className="small" style={{ flex: "1 1 150px" }}>
          {t("Sub-item scope (optional)")}
          <input value={scope} onChange={(e) => setScope(e.target.value)} placeholder={t("e.g. Go2 EDU")} style={{ width: "100%", marginTop: 2 }} />
        </label>
        <label className="small" style={{ flex: "1 1 200px" }}>
          {t("PR references (comma-separated)")}
          <input value={prsText} onChange={(e) => setPrsText(e.target.value)} placeholder="owner/repo#10, #1947" style={{ width: "100%", marginTop: 2 }} />
        </label>
      </div>
      <div className="row small" style={{ gap: 14, flexWrap: "wrap", alignItems: "center" }}>
        <label className="row" style={{ gap: 6, alignItems: "center" }}>
          <input type="checkbox" checked={done} onChange={(e) => setDone(e.target.checked)} />
          {t("Mark as done [x]")}
        </label>
        {task.body_claims.length > 0 && (
          <label className="row" style={{ gap: 6, alignItems: "center" }}>
            <input type="checkbox" checked={appendClaim} onChange={(e) => setAppendClaim(e.target.checked)} />
            {t("Keep existing claim badge (append)")}
          </label>
        )}
      </div>
      <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
        <button
          className="primary sm"
          onClick={() => {
            const prs = prsText
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean);
            const cleanAssignee = assignee.replace(/^@/, "").trim();
            onStage({
              op: "set_status",
              line_index: task.line_index,
              checked: done,
              assignee: cleanAssignee,
              prs,
              scope: scope.trim(),
              done,
              append_claim: appendClaim,
              _label: `${task.title}: ${done ? "done" : "in progress"}${cleanAssignee ? ` (@${cleanAssignee})` : ""}`,
            });
          }}
        >
          {t("Stage update")}
        </button>
        {(task.assignees.length > 0 || task.status_badge || task.checked) && (
          <button
            className="sm"
            onClick={() =>
              onStage({
                op: "release",
                line_index: task.line_index,
                _label: `${t("Release")}: ${task.title}`,
              })
            }
          >
            {t("Release claim")}
          </button>
        )}
        <button className="ghost sm" onClick={onCancel}>
          {t("Cancel")}
        </button>
      </div>
    </div>
  );
}

function AddTaskForm({
  sections,
  prefill,
  onAdd,
  onCancel,
}: {
  sections: { section: string; subsections: string[] }[];
  prefill: { title?: string; assignee?: string; prs?: string[]; section?: string } | null;
  onAdd: (op: TaskUpdateOp) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const [section, setSection] = useState(prefill?.section || sections[0]?.section || "");
  const activeSec = sections.find((s) => s.section === section);
  const [subsection, setSubsection] = useState(activeSec?.subsections[0] || "");
  const [title, setTitle] = useState(prefill?.title || "");
  const [description, setDescription] = useState("");
  const [tagsText, setTagsText] = useState("Medium");
  const [assignee, setAssignee] = useState(prefill?.assignee || "");
  const [prsText, setPrsText] = useState((prefill?.prs || []).join(", "));

  useEffect(() => {
    const found = sections.find((s) => s.section === section);
    if (found && !found.subsections.includes(subsection)) {
      setSubsection(found.subsections[0] || "");
    }
  }, [section, sections, subsection]);

  return (
    <div className="card stack" style={{ gap: 8, padding: "12px 14px" }}>
      <strong>{t("Add new task to tracker")}</strong>
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        {sections.length > 0 && (
          <label className="small" style={{ flex: "1 1 180px" }}>
            {t("Section")}
            <select value={section} onChange={(e) => setSection(e.target.value)} style={{ width: "100%", marginTop: 2 }}>
              {sections.map((s) => (
                <option key={s.section} value={s.section}>
                  {s.section}
                </option>
              ))}
            </select>
          </label>
        )}
        {activeSec && activeSec.subsections.length > 0 && (
          <label className="small" style={{ flex: "1 1 180px" }}>
            {t("Subsection")}
            <select value={subsection} onChange={(e) => setSubsection(e.target.value)} style={{ width: "100%", marginTop: 2 }}>
              {activeSec.subsections.map((sub) => (
                <option key={sub} value={sub}>
                  {sub}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="small" style={{ flex: "1 1 140px" }}>
          {t("Tags (comma-separated)")}
          <input value={tagsText} onChange={(e) => setTagsText(e.target.value)} placeholder="Easy, Hardware" style={{ width: "100%", marginTop: 2 }} />
        </label>
      </div>
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <label className="small" style={{ flex: "1 1 200px" }}>
          {t("Task title")}
          <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder={t("e.g. RLOO (REINFORCE Leave-One-Out)")} style={{ width: "100%", marginTop: 2 }} />
        </label>
        <label className="small" style={{ flex: "1 1 140px" }}>
          {t("Assignee (optional)")}
          <input value={assignee} onChange={(e) => setAssignee(e.target.value)} placeholder="username" style={{ width: "100%", marginTop: 2 }} />
        </label>
        <label className="small" style={{ flex: "1 1 160px" }}>
          {t("PR refs (optional)")}
          <input value={prsText} onChange={(e) => setPrsText(e.target.value)} placeholder="owner/repo#7" style={{ width: "100%", marginTop: 2 }} />
        </label>
      </div>
      <label className="small">
        {t("Description (optional, supports Markdown links)")}
        <input value={description} onChange={(e) => setDescription(e.target.value)} placeholder={t("Short summary + upstream repo/paper link")} style={{ width: "100%", marginTop: 2 }} />
      </label>
      <div className="row" style={{ gap: 6 }}>
        <button
          className="primary sm"
          disabled={!title.trim()}
          onClick={() => {
            const tags = tagsText
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean);
            const prs = prsText
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean);
            onAdd({
              op: "add_task",
              section,
              subsection,
              title: title.trim(),
              description: description.trim(),
              tags,
              assignee: assignee.replace(/^@/, "").trim(),
              prs,
              _label: `+ ${title.trim()}`,
            });
          }}
        >
          {t("Stage new task")}
        </button>
        <button className="ghost sm" onClick={onCancel}>
          {t("Cancel")}
        </button>
      </div>
    </div>
  );
}
