// Issues: open issues ranked by priority (category base priority + AI score),
// with category filtering, one-click verification & reply drafting, and bulk actions.

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api, type IssueCategory, type IssueRow, type IssueVerdict, type Me } from "../api";
import { AgentPicker, useAgentChoice } from "../agentPicker";
import { Person } from "../avatar";
import { Empty, ErrorBox, issuePath, Labels, PageHead, Tier, timeOf, useAct, When } from "../components";
import { TIER_ORDER, useRepos } from "../data";
import { useT } from "../i18n";
import { Icon } from "../icons";
import { ACTIVE, currentBatch, useRepoWork } from "../jobs";
import { BulkBar, DataTable, ListToolbar, useList, type Column } from "../list";
import { openJob } from "../openJob";
import { RepoTabs, useRepoScope } from "../repoScope";
import { Skeleton, Tabs, useTab, useToast } from "../ui";

export const CATEGORY_LABELS: Record<IssueCategory, string> = {
  bug: "Bug",
  performance: "Performance",
  tracking: "Task tracker",
  feature: "Feature request",
  docs: "Docs",
  question: "Question",
  chore: "Chore",
};

export const CATEGORY_ORDER: IssueCategory[] = ["bug", "performance", "tracking", "feature", "docs", "question", "chore"];

export const CATEGORY_TONE: Record<IssueCategory, string> = {
  bug: "status-bad",
  performance: "status-warn",
  tracking: "status-info",
  feature: "status-info",
  docs: "",
  question: "",
  chore: "",
};

export const VERDICT_LABELS: Record<IssueVerdict, string> = {
  confirmed: "Confirmed",
  reasonable: "Reasonable",
  already_fixed: "Already fixed",
  already_supported: "Already supported",
  not_reproduced: "Not reproduced",
  needs_info: "Needs info",
  invalid: "Invalid",
  not_planned: "Not planned",
  answered: "Answered",
};

export const VERDICT_TONE: Record<IssueVerdict, string> = {
  confirmed: "status-bad",
  reasonable: "status-ok",
  already_fixed: "status-ok",
  already_supported: "status-info",
  not_reproduced: "status-warn",
  needs_info: "status-warn",
  invalid: "",
  not_planned: "",
  answered: "status-ok",
};

export function CategoryPill({ category, base }: { category: IssueCategory; base?: number }) {
  const t = useT();
  return (
    <span
      className={`pill ${CATEGORY_TONE[category] ?? ""}`}
      title={base != null ? `${t("Base priority")}: ${base}` : undefined}
    >
      {t(CATEGORY_LABELS[category] ?? category)}
    </span>
  );
}

export function VerdictPill({ verdict, confidence }: { verdict: IssueVerdict; confidence?: string }) {
  const t = useT();
  return (
    <span
      className={`pill ${VERDICT_TONE[verdict] ?? ""}`}
      title={confidence ? `${t("Confidence")}: ${t(confidence)}` : undefined}
    >
      {t(VERDICT_LABELS[verdict] ?? verdict)}
    </span>
  );
}

function issueRank(row: IssueRow): number {
  const idx = TIER_ORDER.indexOf(row.tier);
  const tierWeight = (idx === -1 ? -1 : TIER_ORDER.length - idx) * 1000;
  return tierWeight + row.total;
}

function issueKey(row: IssueRow): string {
  return `${row.repo}#${row.number}`;
}

export default function IssuesPage({ me }: { me: Me }) {
  const t = useT();
  const navigate = useNavigate();
  const toast = useToast();
  const repos = useRepos();
  const names = (repos.data ? repos.data.map((r) => r.repo) : (me.repos ?? [])).slice().sort((a, b) => a.localeCompare(b));
  const [scope, setScope] = useRepoScope(names);
  const [agent, setAgent] = useAgentChoice("issue_diagnose");
  const [confirmAll, setConfirmAll] = useState(false);

  const issues = useQuery({
    queryKey: ["issues", scope],
    queryFn: () => api.get<IssueRow[]>(scope ? `/api/issues?repo=${encodeURIComponent(scope)}` : "/api/issues"),
  });

  const rows = issues.data ?? [];
  const views = [
    { id: "all", label: t("All open"), count: rows.length },
    { id: "bug", label: t("Bugs"), count: rows.filter((r) => r.category === "bug").length },
    { id: "tracking", label: t("Task trackers"), count: rows.filter((r) => r.category === "tracking" || !!r.tracking).length },
    { id: "feature", label: t("Features"), count: rows.filter((r) => r.category === "feature").length },
    { id: "perf", label: t("Performance"), count: rows.filter((r) => r.category === "performance").length },
    { id: "support", label: t("Questions & Docs"), count: rows.filter((r) => r.category === "question" || r.category === "docs").length },
    { id: "unverified", label: t("Not verified"), count: rows.filter((r) => !r.diagnosis).length },
    { id: "verified", label: t("Verified"), count: rows.filter((r) => !!r.diagnosis).length },
    { id: "drafts", label: t("Has reply draft"), count: rows.filter((r) => r.pending_drafts > 0).length },
  ];
  const [view, setView] = useTab(views);

  const source =
    view === "bug"
      ? rows.filter((r) => r.category === "bug")
      : view === "tracking"
        ? rows.filter((r) => r.category === "tracking" || !!r.tracking)
        : view === "feature"
          ? rows.filter((r) => r.category === "feature")
          : view === "perf"
            ? rows.filter((r) => r.category === "performance")
            : view === "support"
              ? rows.filter((r) => r.category === "question" || r.category === "docs")
              : view === "unverified"
                ? rows.filter((r) => !r.diagnosis)
                : view === "verified"
                  ? rows.filter((r) => !!r.diagnosis)
                  : view === "drafts"
                    ? rows.filter((r) => r.pending_drafts > 0)
                    : rows;

  const list = useList<IssueRow>({
    rows: source,
    key: issueKey,
    search: (r) =>
      `${r.title} ${r.repo}#${r.number} #${r.number} ${r.author} ${r.labels.join(" ")} ${r.category} ${r.summary} ${r.diagnosis?.summary ?? ""}`,
    facets: [
      { id: "tier", label: t("Priority"), values: (r) => r.tier },
      { id: "category", label: t("Issue type"), values: (r) => t(CATEGORY_LABELS[r.category] ?? r.category) },
      {
        id: "verdict",
        label: t("Verification"),
        values: (r) => (r.diagnosis ? t(VERDICT_LABELS[r.diagnosis.verdict] ?? r.diagnosis.verdict) : t("Not verified")),
      },
      { id: "scored_by", label: t("Scored by"), values: (r) => (r.evaluated_by === "agent" ? t("Agent") : t("Base heuristic")) },
      { id: "label", label: t("Label"), values: (r) => r.labels },
      { id: "author", label: t("Author"), values: (r) => r.author },
    ],
    sorts: [
      { id: "priority", label: t("Priority"), value: (r) => issueRank(r), descFirst: true },
      { id: "base", label: t("Base priority"), value: (r) => r.base_category, descFirst: true },
      { id: "updated", label: t("Last updated"), value: (r) => timeOf(r.updated_at || r.created_at), descFirst: true },
      { id: "opened", label: t("Opened"), value: (r) => timeOf(r.created_at), descFirst: true },
      { id: "comments", label: t("Comments"), value: (r) => r.comments_count, descFirst: true },
      { id: "number", label: t("Number"), value: (r) => r.number, descFirst: true },
      { id: "title", label: t("Title"), value: (r) => r.title.toLowerCase() },
    ],
    defaultSort: "-priority",
    groups: [
      { id: "tier", label: t("Priority"), value: (r) => r.tier, order: [...TIER_ORDER] },
      {
        id: "category",
        label: t("Issue type"),
        value: (r) => t(CATEGORY_LABELS[r.category] ?? r.category),
        order: CATEGORY_ORDER.map((c) => t(CATEGORY_LABELS[c])),
      },
      {
        id: "verdict",
        label: t("Verification"),
        value: (r) => (r.diagnosis ? t(VERDICT_LABELS[r.diagnosis.verdict] ?? r.diagnosis.verdict) : t("Not verified")),
      },
      { id: "author", label: t("Author"), value: (r) => r.author },
    ],
    pageSize: 50,
  });

  const sync = useAct(
    () => api.post<{ total: number }>(scope ? `/api/issues/sync?repo=${encodeURIComponent(scope)}` : "/api/issues/sync", {}),
    [["issues"], ["issue"]],
  );

  const evaluateBatch = useAct(
    (payload: { repo: string; numbers?: number[] }) =>
      api.post<{ repo: string; number: number; run: string; event: string }[]>("/api/issues/evaluate", {
        ...payload,
        agent: agent || null,
      }),
    [["issues"], ["work"]],
  );

  const diagnoseOne = useAct(
    (row: IssueRow) =>
      api.post<{ run: string; event: string }>(`/api/issues/${row.repo}/${row.number}/diagnose`, {
        agent: agent || null,
      }),
    [["issues"], ["issue"], ["work"]],
  );

  const diagnoseBulk = useAct(
    async (selected: IssueRow[]) => {
      const out = [];
      for (const r of selected) {
        out.push(await api.post<{ run: string; event: string }>(`/api/issues/${r.repo}/${r.number}/diagnose`, { agent: agent || null }));
      }
      return out;
    },
    [["issues"], ["issue"], ["work"]],
  );

  const startVerify = (row: IssueRow) => {
    diagnoseOne.mutate(row, {
      onSuccess: (res) => {
        toast({
          title: res.run === "joined" ? t("Verification already running") : t("Issue verification started"),
          body: `${row.repo}#${row.number} — ${t("Inspecting the codebase and drafting an editable reply.")}`,
          icon: "issue",
          action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
        });
      },
    });
  };

  const evalWork = useRepoWork(scope, "issue_evaluate");
  const evalBatch = currentBatch(evalWork.data ?? []);
  const evalActive = evalBatch.filter((j) => ACTIVE.has(j.status)).length;

  const columns: Column<IssueRow>[] = [
    {
      id: "tier",
      header: t("Priority"),
      sort: "priority",
      width: 78,
      cell: (r) => (
        <span className="stack" style={{ gap: 2, alignItems: "flex-start" }}>
          <Tier tier={r.tier} />
          <span
            className="small muted num"
            title={
              r.evaluated_by === "agent"
                ? `${t("AI score")}: ${r.total.toFixed(1)} (${t("Base priority")} ${r.base_category})`
                : `${t("Base heuristic")}: ${r.total.toFixed(1)}`
            }
          >
            {r.total.toFixed(1)}
            {r.evaluated_by === "heuristic" ? " ·" : ""}
          </span>
        </span>
      ),
    },
    {
      id: "category",
      header: t("Issue type"),
      sort: "base",
      width: 118,
      cell: (r) => <CategoryPill category={r.category} base={r.base_category} />,
    },
    {
      id: "title",
      primary: true,
      header: t("Issue"),
      sort: "title",
      cell: (r) => (
        <div className="title-cell">
          <span className="title-line">
            <Link to={issuePath(r.repo, r.number)} style={{ color: "var(--text)", fontWeight: 550 }}>
              {r.title}
            </Link>
            {r.labels.length > 0 && <Labels labels={r.labels} max={3} />}
          </span>
          <div className="small muted">
            #{r.number} · <Person login={r.author} />
            {r.comments_count > 0 ? ` · ${r.comments_count} ${t("comments")}` : ""}
            {!scope ? ` · ${r.repo}` : ""}
          </div>
          {r.tracking && r.tracking.total > 0 ? (
            <div className="row small muted" style={{ gap: 8, marginTop: 4, alignItems: "center", flexWrap: "wrap" }}>
              <span
                style={{
                  display: "inline-flex",
                  width: 84,
                  height: 6,
                  borderRadius: 99,
                  background: "var(--surface-2)",
                  overflow: "hidden",
                  border: "1px solid var(--border)",
                }}
              >
                <span
                  style={{
                    width: `${Math.round(((r.tracking.done + r.tracking.pr_merged) / r.tracking.total) * 100)}%`,
                    background: "var(--ok)",
                  }}
                />
                <span
                  style={{
                    width: `${Math.round(((r.tracking.pr_open + r.tracking.in_progress) / r.tracking.total) * 100)}%`,
                    background: "var(--accent)",
                  }}
                />
              </span>
              <span className="num">
                {r.tracking.done}/{r.tracking.total} {t("done")}
              </span>
              {r.tracking.pr_open + r.tracking.in_progress > 0 && (
                <span>
                  · {r.tracking.pr_open + r.tracking.in_progress} {t("in progress")}
                </span>
              )}
              {r.tracking.merged_to_close_count > 0 && (
                <span className="pill status-ok">
                  {r.tracking.merged_to_close_count} {t("PR merged")}
                </span>
              )}
            </div>
          ) : (
            (r.diagnosis?.summary || r.summary) && (
              <div className="small muted truncate hide-narrow" style={{ maxWidth: 560 }} title={r.diagnosis?.summary || r.summary}>
                {r.diagnosis?.summary || r.summary}
              </div>
            )
          )}
        </div>
      ),
    },
    {
      id: "verification",
      header: t("Verification"),
      width: 150,
      cell: (r) => (
        <div className="stack" style={{ gap: 4, alignItems: "flex-start" }}>
          {r.active_job ? (
            <button
              type="button"
              className="pill status-info"
              style={{ border: 0, cursor: "pointer" }}
              onClick={(e) => {
                e.stopPropagation();
                openJob(r.active_job!.event);
              }}
            >
              <span className="pulse" />
              {r.active_job.playbook === "issue_diagnose" ? t("Verifying…") : t("Scoring…")}
            </button>
          ) : r.diagnosis ? (
            <VerdictPill verdict={r.diagnosis.verdict} confidence={r.diagnosis.confidence} />
          ) : r.tracking ? (
            <div className="stack" style={{ gap: 3, alignItems: "flex-start" }}>
              {r.tracking.pending_comments > 0 && (
                <span className="pill status-warn">
                  {r.tracking.pending_comments} {t("pending replies")}
                </span>
              )}
              {r.tracking.drift_count > 0 && (
                <span className="pill status-info">
                  {r.tracking.drift_count} {t("body sync")}
                </span>
              )}
              {r.tracking.stale_count > 0 && (
                <span className="pill status-bad">
                  {r.tracking.stale_count} {t("stale")}
                </span>
              )}
              {r.tracking.pending_comments === 0 && r.tracking.drift_count === 0 && r.tracking.stale_count === 0 && (
                <span className="pill status-ok">{t("Up to date")}</span>
              )}
            </div>
          ) : (
            <span className="small muted">{t("Not verified")}</span>
          )}
          {r.pending_drafts > 0 && (
            <span className="pill status-warn">{t("Reply draft ready")}</span>
          )}
        </div>
      ),
    },
    {
      id: "updated",
      header: t("Activity"),
      sort: "updated",
      className: "small hide-narrow",
      cell: (r) => (
        <span className="stack" style={{ gap: 2, whiteSpace: "nowrap" }}>
          <span>
            {t("updated")} <When at={r.updated_at || r.created_at} />
          </span>
          <span className="muted">
            {t("opened")} <When at={r.created_at} />
          </span>
        </span>
      ),
    },
    {
      id: "actions",
      header: "",
      width: 140,
      className: "hide-phone",
      cell: (r) => (
        <div className="row" style={{ gap: 4, justifyContent: "flex-end" }} onClick={(e) => e.stopPropagation()}>
          <button
            className="sm"
            disabled={diagnoseOne.isPending}
            title={t("Verify against the codebase and draft an editable reply")}
            onClick={() => startVerify(r)}
          >
            <Icon name="sparkles" size={13} />
            {t("Verify")}
          </button>
          <button
            className="ghost sm"
            disabled={evaluateBatch.isPending}
            title={t("Evaluate priority with an agent")}
            onClick={() =>
              evaluateBatch.mutate(
                { repo: r.repo, numbers: [r.number] },
                {
                  onSuccess: (res) =>
                    toast({
                      title: t("Issue priority evaluation started"),
                      body: `${r.repo}#${r.number}`,
                      icon: "sort",
                      action: res[0]?.event ? { label: t("Watch"), onClick: () => openJob(res[0].event) } : undefined,
                    }),
                },
              )
            }
          >
            <Icon name="sort" size={13} />
          </button>
        </div>
      ),
    },
  ];

  const mutationError = sync.error || evaluateBatch.error || diagnoseOne.error || diagnoseBulk.error;

  return (
    <div className="stack" style={{ gap: 14 }}>
      <PageHead
        title={t("Issues")}
        sub={t("Classify, rank by priority, verify against the codebase, and draft editable replies.")}
        actions={
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <AgentPicker task="issue_diagnose" value={agent} onChange={setAgent} compact />
            <button
              className="sm"
              disabled={sync.isPending}
              onClick={() =>
                sync.mutate(undefined, {
                  onSuccess: (res) => toast({ title: t("Issues synced"), body: `${res.total} ${t("open issues")}`, icon: "refresh" }),
                })
              }
            >
              <Icon name="refresh" size={14} />
              {sync.isPending ? t("Syncing…") : t("Sync issues")}
            </button>
            {scope &&
              (confirmAll ? (
                <span className="row" style={{ gap: 6 }}>
                  <button
                    className="primary sm"
                    disabled={evaluateBatch.isPending}
                    onClick={() => {
                      setConfirmAll(false);
                      evaluateBatch.mutate(
                        { repo: scope },
                        {
                          onSuccess: (res) =>
                            toast({
                              title: t("Issue priority evaluation started"),
                              body: `${res.length} ${t("issues queued")}`,
                              icon: "sort",
                            }),
                        },
                      );
                    }}
                  >
                    {t("Confirm evaluate all")} ({rows.length})
                  </button>
                  <button className="ghost sm" onClick={() => setConfirmAll(false)}>
                    {t("Cancel")}
                  </button>
                </span>
              ) : (
                <button
                  className="sm"
                  disabled={evaluateBatch.isPending || rows.length === 0}
                  onClick={() => setConfirmAll(true)}
                >
                  <Icon name="sort" size={14} />
                  {t("Evaluate all priority")}
                </button>
              ))}
          </div>
        }
      />

      {names.length > 1 && <RepoTabs names={names} scope={scope} onPick={setScope} />}

      {evalBatch.length > 0 && (
        <div className="card" style={{ padding: "10px 14px" }}>
          <div className="row" style={{ gap: 10 }}>
            <Icon name="sort" size={15} />
            <strong>{evalActive > 0 ? t("Evaluating issue priority") : t("Issue priority evaluation finished")}</strong>
            <span className="small muted">
              {evalBatch.filter((j) => j.status === "done").length} / {evalBatch.length} {t("scored")}
            </span>
          </div>
        </div>
      )}

      {mutationError && <ErrorBox error={mutationError} />}
      {issues.error && <ErrorBox error={issues.error} />}

      <Tabs tabs={views} active={view} onChange={setView} />

      <ListToolbar list={list} placeholder={t("Search issues by title, #number, author, label, or summary")} />

      <BulkBar count={list.selected.length} onClear={list.clearSelection}>
        <button
          className="primary sm"
          disabled={diagnoseBulk.isPending}
          onClick={() =>
            diagnoseBulk.mutate(list.selected, {
              onSuccess: (res) => {
                list.clearSelection();
                toast({
                  title: t("Issue verification started"),
                  body: `${res.length} ${t("issues queued")}`,
                  icon: "issue",
                });
              },
            })
          }
        >
          <Icon name="sparkles" size={14} />
          {t("Verify & draft replies")}
        </button>
        <button
          className="sm"
          disabled={evaluateBatch.isPending}
          onClick={() => {
            const byRepo = new Map<string, number[]>();
            for (const item of list.selected) {
              const arr = byRepo.get(item.repo) ?? [];
              arr.push(item.number);
              byRepo.set(item.repo, arr);
            }
            for (const [r, nums] of byRepo) {
              evaluateBatch.mutate({ repo: r, numbers: nums });
            }
            list.clearSelection();
            toast({ title: t("Issue priority evaluation started"), icon: "sort" });
          }}
        >
          <Icon name="sort" size={14} />
          {t("Evaluate priority")}
        </button>
      </BulkBar>

      {issues.isLoading ? (
        <div className="card">
          <Skeleton rows={8} />
        </div>
      ) : (
        <DataTable
          list={list}
          columns={columns}
          selectable={() => true}
          onOpen={(r) => navigate(issuePath(r.repo, r.number))}
          empty={
            <Empty icon="issue">
              {t("No open issues match this filter.")} {t("Try syncing issues from the forge or clearing the filters.")}
            </Empty>
          }
        />
      )}
    </div>
  );
}
