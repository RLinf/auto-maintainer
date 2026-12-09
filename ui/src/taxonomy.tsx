// PR classification & task-topic UI: category pills, Home overview card, Queue category
// strip, PR detail inline editor & related PRs card, Repo Taxonomy Studio, and backlog stats.

import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  api,
  type CategoryColor,
  type CategoryStat,
  type PrCategoryDef,
  type PrClassification,
  type PrRow,
  type PrTopicSummary,
  type RelatedPr,
  type RepoTaxonomyView,
  type TaxonomySuggestion,
} from "./api";
import { useAgent } from "./agent";
import { Person } from "./avatar";
import { Empty, ErrorBox, issuePath, prPath, ReviewState, Section, Tier, useAct } from "./components";
import { priorityRank } from "./data";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { ACTIVE, currentBatch, useRepoWork } from "./jobs";
import { openJob } from "./openJob";
import { MenuItem, Popover, Skeleton, useToast } from "./ui";

export const CATEGORY_COLORS: CategoryColor[] = ["blue", "green", "purple", "amber", "rose", "teal", "indigo", "slate"];

export const COLOR_SWATCH: Record<CategoryColor, string> = {
  blue: "#3b82f6",
  green: "#22c55e",
  purple: "#a855f7",
  amber: "#f59e0b",
  rose: "#f43f5e",
  teal: "#14b8a6",
  indigo: "#6366f1",
  slate: "#64748b",
};

// ---- Data hooks --------------------------------------------------------------------------------

export function useRepoTaxonomy(repo: string) {
  return useQuery({
    queryKey: ["taxonomy", repo],
    queryFn: () => api.get<RepoTaxonomyView>(`/api/repos/${repo}/taxonomy`),
    enabled: !!repo,
    refetchInterval: (q) => (q.state.data?.active_job ? 8_000 : false),
  });
}

export function useTriggerClassify(repo: string) {
  return useAct(
    (payload: { mode: "discover" | "batch" | "all" | "reconcile"; agent?: string | null; classify_after?: boolean }) =>
      api.post<{ run: string; event: string; agent: string | null }>(`/api/repos/${repo}/classify`, payload),
    [["taxonomy", repo], ["prs"], ["work"]],
  );
}

export function useBatchAssign(repo: string) {
  return useAct(
    (payload: { numbers: number[]; logins: string[]; role: "owner" | "reviewer" }) =>
      api.post<{ assigned: number; logins: string[]; role: string }>(`/api/repos/${repo}/classify/assign-reviewers`, payload),
    [["prs"], ["pr"], ["taxonomy", repo]],
  );
}

// ---- Badges & pills ----------------------------------------------------------------------------

export function CategoryPill({
  c,
  onClick,
  compact = false,
}: {
  c: Pick<PrClassification, "category_id" | "category_label" | "category_color"> &
    Partial<Pick<PrClassification, "rationale" | "confidence" | "overridden" | "override_by">>;
  onClick?: () => void;
  compact?: boolean;
}) {
  const t = useT();
  const tipParts = [
    c.rationale || undefined,
    c.overridden ? `${t("Pinned by")} ${c.override_by ?? t("maintainer")}` : c.confidence ? `${t("Confidence")}: ${t(c.confidence)}` : undefined,
  ].filter(Boolean);
  const cls = `cat-pill cat-${c.category_color ?? "slate"}${compact ? " compact" : ""}${onClick ? " clickable" : ""}`;
  const inner = (
    <>
      <span className="cat-dot" aria-hidden="true" />
      <span>{c.category_label}</span>
      {c.overridden && <Icon name="check" size={11} />}
    </>
  );
  if (onClick) {
    return (
      <button
        type="button"
        className={cls}
        title={tipParts.join(" · ") || undefined}
        onClick={(e) => {
          e.stopPropagation();
          e.preventDefault();
          onClick();
        }}
      >
        {inner}
      </button>
    );
  }
  return (
    <span className={cls} title={tipParts.join(" · ") || undefined}>
      {inner}
    </span>
  );
}

export function TopicPill({
  title,
  overlap,
  count,
  onClick,
}: {
  title: string;
  overlap?: string | null;
  count?: number;
  onClick?: () => void;
}) {
  const t = useT();
  const cls = `topic-pill${overlap ? " warn" : ""}${onClick ? " clickable" : ""}`;
  const tip = overlap ? `${t("Possible overlap")}: ${overlap}` : title;
  const content = (
    <>
      <Icon name={overlap ? "alert" : "tag"} size={11} />
      <span>{title}</span>
      {count != null && count > 1 && <span className="n">{count}</span>}
    </>
  );
  if (onClick) {
    return (
      <button
        type="button"
        className={cls}
        title={tip}
        onClick={(e) => {
          e.stopPropagation();
          e.preventDefault();
          onClick();
        }}
      >
        {content}
      </button>
    );
  }
  return (
    <span className={cls} title={tip}>
      {content}
    </span>
  );
}

// ---- Classify live progress banner -------------------------------------------------------------

export function ClassifyProgress({ repo }: { repo: string }) {
  const t = useT();
  const work = useRepoWork(repo, "classify");
  const qc = useQueryClient();
  const batch = currentBatch(work.data ?? []);
  const active = batch.some((j) => ACTIVE.has(j.status));
  useEffect(() => {
    if (!active && batch.length > 0) {
      qc.invalidateQueries({ queryKey: ["taxonomy", repo] });
      qc.invalidateQueries({ queryKey: ["prs"] });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);
  if (!batch.length) return null;
  const latest = batch[0];
  const lastStep = latest.steps?.[latest.steps.length - 1];
  return (
    <section className="card classify-progress" aria-label={t("PR classification")}>
      <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
        <span className={`work-icon ${active ? "live" : ""}`}>
          <Icon name="filter" size={15} />
        </span>
        <strong>{active ? t("Classifying pull requests") : t("PR classification finished")}</strong>
        {lastStep?.text && <span className="small muted">{lastStep.text}</span>}
        <span className="spacer" />
        <button className="ghost sm" onClick={() => openJob(latest.id)}>
          {t("Watch")}
        </button>
      </div>
    </section>
  );
}

// ---- Persistent collapse hook ------------------------------------------------------------------

function readStoredBool(key: string, fallback: boolean): boolean {
  try {
    const raw = localStorage.getItem(key);
    return raw === "1" ? true : raw === "0" ? false : fallback;
  } catch {
    return fallback;
  }
}

export function useRememberedCollapse(
  key: string,
  defaultValue = false,
): [boolean, (next: boolean | ((prev: boolean) => boolean)) => void] {
  const [value, setValue] = useState<boolean>(() => readStoredBool(key, defaultValue));
  useEffect(() => {
    setValue(readStoredBool(key, defaultValue));
  }, [key, defaultValue]);
  const update = (next: boolean | ((prev: boolean) => boolean)) => {
    setValue((prev) => {
      const resolved = typeof next === "function" ? next(prev) : next;
      try {
        localStorage.setItem(key, resolved ? "1" : "0");
      } catch {
        // ignore storage errors
      }
      return resolved;
    });
  };
  return [value, update];
}

// ---- Home page interactive classification overview card ----------------------------------------

export function HomeCategoriesCard({
  repo,
  activeCategory,
  onPickCategory,
}: {
  repo: string;
  activeCategory: string | null;
  onPickCategory: (id: string | null) => void;
}) {
  const t = useT();
  const toast = useToast();
  const tax = useRepoTaxonomy(repo);
  const run = useTriggerClassify(repo);
  const [collapsed, setCollapsed] = useRememberedCollapse("am.collapse.home.categories", false);

  if (!repo) return null;
  const data = tax.data;

  const startClassify = (mode: "discover" | "batch" | "reconcile") => {
    run.mutate(
      { mode, classify_after: true },
      {
        onSuccess: (res) =>
          toast({
            title: mode === "discover" ? t("Discovering PR categories") : t("Classifying pull requests"),
            body: t("Running in the background; the overview updates automatically."),
            icon: "sparkles",
            action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
          }),
      },
    );
  };

  if (tax.isLoading) {
    return (
      <section className="card home-categories">
        <Skeleton rows={2} />
      </section>
    );
  }
  if (!data || data.total_open === 0) return null;

  const nonEmpty = data.stats.filter((s) => s.total > 0);
  const totalClassified = nonEmpty.reduce((acc, s) => acc + s.total, 0);
  const busy = !!data.active_job || run.isPending;

  // Zero-state before taxonomy/classification exists
  if (data.source === "none" || totalClassified === 0) {
    return (
      <section className="card home-categories empty-tax">
        <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
          <span className="work-icon">
            <Icon name="filter" size={16} />
          </span>
          <div className="stack tax-grow" style={{ gap: 2 }}>
            <strong>{t("PR categories & task groups")}</strong>
            <span className="small muted">
              {busy
                ? t("An agent is analyzing open PRs to build categories and group related tasks…")
                : t("Let an agent group open PRs by workstream and concrete task so you can focus reviews faster.")}
            </span>
          </div>
          {busy && data.active_job ? (
            <button className="sm" onClick={() => openJob(data.active_job!.id)}>
              <span className="pulse" /> {t("Watch")}
            </button>
          ) : (
            <button className="primary sm" disabled={busy} onClick={() => startClassify(data.source === "none" ? "discover" : "batch")}>
              <Icon name="sparkles" size={14} />
              {t("Auto-classify PRs")}
            </button>
          )}
        </div>
        <ErrorBox error={run.error} />
      </section>
    );
  }

  const activeStat = activeCategory ? nonEmpty.find((s) => s.id === activeCategory) : null;

  return (
    <section className="card home-categories" aria-label={t("PR categories")}>
      <div className="home-cat-head">
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <button
            type="button"
            className="link-button section-collapse-title"
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((v) => !v)}
          >
            <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={14} />
            <h2 style={{ fontSize: 15, margin: 0 }}>{t("PR workstreams")}</h2>
          </button>
          <span className="small muted">
            {totalClassified} / {data.total_open} {t("classified")}
            {data.unclassified_count > 0 ? ` · ${data.unclassified_count} ${t("new")}` : ""}
          </span>
          {collapsed && activeStat && (
            <CategoryPill
              compact
              c={{ category_id: activeStat.id, category_label: activeStat.label, category_color: activeStat.color }}
              onClick={() => onPickCategory(null)}
            />
          )}
          {data.source === "auto" && (
            <Link to={`/repos/${repo}?tab=categories`} className="pill tag" title={t("Auto-discovered categories — click to customize and save")}>
              {t("Auto-discovered")} · {t("Customize")}
            </Link>
          )}
        </div>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          {busy && data.active_job ? (
            <button className="ghost sm" onClick={() => openJob(data.active_job!.id)}>
              <span className="pulse" /> {t("Classifying…")}
            </button>
          ) : (
            <Popover
              align="right"
              label={t("Organize PRs")}
              trigger={(_, toggle) => (
                <button className="ghost sm" disabled={busy} onClick={toggle}>
                  <Icon name="sparkles" size={13} />
                  {t("Organize")}
                </button>
              )}
            >
              {(close) => (
                <>
                  <MenuItem
                    icon="sparkles"
                    onClick={() => {
                      startClassify("batch");
                      close();
                    }}
                  >
                    {t("Classify unclassified PRs")}
                  </MenuItem>
                  <MenuItem
                    icon="refresh"
                    onClick={() => {
                      startClassify("reconcile");
                      close();
                    }}
                  >
                    {t("Reclassify all & merge tasks")}
                  </MenuItem>
                  <MenuItem
                    icon="settings"
                    onClick={() => {
                      close();
                    }}
                  >
                    <Link to={`/repos/${repo}?tab=categories`} style={{ color: "inherit" }}>
                      {t("Manage categories")}
                    </Link>
                  </MenuItem>
                </>
              )}
            </Popover>
          )}
          <Link to={`/prs?repo=${encodeURIComponent(repo)}&group=category`} className="button ghost sm">
            {t("Grouped queue")} →
          </Link>
          <button
            type="button"
            className="ghost sm"
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((v) => !v)}
          >
            <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={13} />
            {collapsed ? t("Expand") : t("Collapse")}
          </button>
        </div>
      </div>

      {!collapsed && (
        <>
          {/* Proportional color bar */}
          <div className="cat-bar" role="img" aria-label={t("Category distribution")}>
            {nonEmpty.map((s) => (
              <button
                key={s.id}
                type="button"
                className={`cat-bar-seg cat-bg-${s.color}${activeCategory === s.id ? " on" : ""}`}
                style={{ flexGrow: s.total }}
                title={`${s.label}: ${s.total} (${s.needs_review} ${t("needs review")})`}
                onClick={() => onPickCategory(activeCategory === s.id ? null : s.id)}
              />
            ))}
          </div>

          {/* Interactive category tiles */}
          <div className="home-cat-grid">
            {nonEmpty.map((s) => {
              const on = activeCategory === s.id;
              return (
                <div
                  key={s.id}
                  role="button"
                  tabIndex={0}
                  aria-pressed={on}
                  className={`home-cat-tile${on ? " on" : ""}`}
                  onClick={() => onPickCategory(on ? null : s.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      onPickCategory(on ? null : s.id);
                    }
                  }}
                >
                  <div className="row home-cat-tile-top">
                    <span className={`cat-dot cat-dot-${s.color} home-cat-dot`} aria-hidden="true" />
                    <strong className="home-cat-title">{s.label}</strong>
                    <span className="spacer" />
                    <span className="num home-cat-total">{s.total}</span>
                    <Link
                      to={`/prs?repo=${encodeURIComponent(repo)}&f.category=${encodeURIComponent(s.label)}`}
                      className="cat-tile-jump"
                      title={t("Open in Pull requests")}
                      onClick={(e) => e.stopPropagation()}
                    >
                      →
                    </Link>
                  </div>
                  <div className="row small muted" style={{ gap: 6, marginTop: 6 }}>
                    {s.needs_review > 0 ? (
                      <span className="cat-review-count">
                        {s.needs_review} {t("needs review")}
                      </span>
                    ) : (
                      <span>{t("All reviewed")}</span>
                    )}
                    {s.p0_p1 > 0 && <span className="cat-prio-count">P0/P1: {s.p0_p1}</span>}
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}

      <ErrorBox error={run.error} />
    </section>
  );
}

// ---- Prominent Task Topic Queues (Home & PR Queue) ---------------------------------------------

const TOPIC_NEEDS_REVIEW = new Set(["NEW_REVIEW", "FOLLOWUP_REVIEW", "APPROVED_NEW_COMMITS"]);

export function TaskTopicsQueue({
  repo,
  prs,
  storageKey = "am.collapse.topics",
  activeTopicId = null,
  selectedTopicTitles = [],
  onPickTopicId,
  onToggleTopicTitle,
  onStartReview,
  defaultExpandedAll = false,
  forceExpanded = false,
}: {
  repo: string;
  prs: PrRow[];
  storageKey?: string;
  activeTopicId?: string | null;
  selectedTopicTitles?: string[];
  onPickTopicId?: (id: string | null) => void;
  onToggleTopicTitle?: (title: string) => void;
  onStartReview?: (prs: PrRow[]) => void;
  defaultExpandedAll?: boolean;
  forceExpanded?: boolean;
}) {
  const t = useT();
  const agent = useAgent();
  const tax = useRepoTaxonomy(repo);
  const [showAll, setShowAll] = useRememberedCollapse(`${storageKey}.all`, false);
  const [storedCollapsed, setCollapsed] = useRememberedCollapse(storageKey, false);
  const collapsed = forceExpanded ? false : storedCollapsed;
  const [expandedCards, setExpandedCards] = useState<Record<string, boolean>>({});

  if (!repo || !tax.data) return null;
  const topics = tax.data.topics.filter(
    (tp) => tp.pr_count >= 2 || !!tp.overlap_warning || tp.source === "human",
  );
  if (topics.length === 0) return null;

  const overlapCount = topics.filter((tp) => !!tp.overlap_warning).length;
  const visible = defaultExpandedAll || showAll ? topics : topics.slice(0, 6);
  const activeTopicsInHeader = topics.filter(
    (tp) => activeTopicId === tp.id || selectedTopicTitles.includes(tp.title),
  );

  return (
    <section className="card topic-queue-section" aria-label={t("Task topic queues")}>
      <div className="home-cat-head">
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          {forceExpanded ? (
            <span className="row" style={{ gap: 6 }}>
              <Icon name="list" size={16} />
              <h2 className="topic-section-heading">{t("Task topic queues")}</h2>
            </span>
          ) : (
            <button
              type="button"
              className="link-button section-collapse-title"
              aria-expanded={!collapsed}
              onClick={() => setCollapsed((v) => !v)}
            >
              <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={14} />
              <Icon name="list" size={15} />
              <h2 className="topic-section-heading">{t("Task topic queues")}</h2>
            </button>
          )}
          <span className="pill">{topics.length}</span>
          {overlapCount > 0 && (
            <span className="ml-alert-chip warn">
              <Icon name="alert" size={11} /> {overlapCount} {t("overlap alerts")}
            </span>
          )}
          {collapsed && activeTopicsInHeader.length > 0 ? (
            activeTopicsInHeader.map((tp) => (
              <TopicPill
                key={tp.id}
                title={tp.title}
                overlap={tp.overlap_warning}
                count={tp.pr_count}
                onClick={() => {
                  if (onPickTopicId) onPickTopicId(null);
                  else onToggleTopicTitle?.(tp.title);
                }}
              />
            ))
          ) : (
            <span className="small muted">{t("Related PRs grouped by concrete feature or fix track")}</span>
          )}
        </div>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          {!collapsed && !defaultExpandedAll && topics.length > 6 && (
            <button type="button" className="ghost sm" onClick={() => setShowAll((v) => !v)}>
              {showAll ? t("Show top 6") : `${t("Show all topics")} (${topics.length})`}
            </button>
          )}
          {!forceExpanded && (
            <button
              type="button"
              className="ghost sm"
              aria-expanded={!collapsed}
              onClick={() => setCollapsed((v) => !v)}
            >
              <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={13} />
              {collapsed ? t("Expand") : t("Collapse")}
            </button>
          )}
        </div>
      </div>

      {!collapsed && (
        <div className="topic-queue-grid">
          {visible.map((tp) => {
            const isSelected = activeTopicId === tp.id || selectedTopicTitles.includes(tp.title);
            const memberPrs = prs
              .filter((p) => p.classification?.topic_id === tp.id || tp.pr_numbers.includes(p.number))
              .sort((a, b) => priorityRank(b) - priorityRank(a));
            const needsReviewPrs = memberPrs.filter((p) => TOPIC_NEEDS_REVIEW.has(p.review_state));
            const isCardExpanded = !!expandedCards[tp.id];
            const shownPrs = isCardExpanded ? memberPrs : memberPrs.slice(0, 4);

            return (
              <article
                key={tp.id}
                className={`topic-queue-card cat-${tp.category_color ?? "slate"}${isSelected ? " on" : ""}${tp.overlap_warning ? " has-warn" : ""}`}
              >
                <div className="topic-card-meta">
                  {tp.category_label && (
                    <CategoryPill
                      compact
                      c={{
                        category_id: tp.category_id ?? "other",
                        category_label: tp.category_label,
                        category_color: tp.category_color ?? "slate",
                      }}
                    />
                  )}
                  {tp.issue_number != null && (
                    <Link to={issuePath(repo, tp.issue_number)} className="pill">
                      #{tp.issue_number}
                    </Link>
                  )}
                  {tp.overlap_warning && (
                    <span className="ml-alert-chip warn">
                      <Icon name="alert" size={11} /> {t("Possible overlap")}
                    </span>
                  )}
                  <span className="spacer" />
                  <span className="topic-count-badge">{tp.pr_count} PRs</span>
                  {tp.needs_review > 0 && (
                    <span className="ml-alert-chip info">
                      {tp.needs_review} {t("needs review")}
                    </span>
                  )}
                  {tp.p0_p1 > 0 && <span className="cat-prio-count">P0/P1: {tp.p0_p1}</span>}
                </div>

                <h3 className="topic-card-title">{tp.title}</h3>
                {tp.summary && <p className="topic-card-summary">{tp.summary}</p>}
                {tp.overlap_warning && (
                  <div className="topic-overlap-banner">
                    <Icon name="alert" size={13} />
                    <span>{tp.overlap_warning}</span>
                  </div>
                )}

                {memberPrs.length > 0 && (
                  <div className="topic-pr-queue">
                    {shownPrs.map((p) => {
                      const needRev = TOPIC_NEEDS_REVIEW.has(p.review_state);
                      return (
                        <div key={p.number} className="topic-pr-row">
                          <Tier tier={p.tier} />
                          <span className="mono small muted">#{p.number}</span>
                          <Link to={prPath(p.repo, p.number)} className="topic-pr-title">
                            {p.title}
                          </Link>
                          <span className="topic-pr-meta">
                            <Person login={p.author} />
                          </span>
                          {needRev ? (
                            <span className="topic-pr-status need">
                              {p.review_state === "NEW_REVIEW" ? t("Needs review") : t("Follow up")}
                            </span>
                          ) : p.review_state === "UP_TO_DATE" ? (
                            <span className="topic-pr-status ok">{t("Reviewed")}</span>
                          ) : null}
                        </div>
                      );
                    })}
                    {memberPrs.length > 4 && (
                      <button
                        type="button"
                        className="ghost sm topic-more-btn"
                        onClick={() =>
                          setExpandedCards((prev) => ({ ...prev, [tp.id]: !isCardExpanded }))
                        }
                      >
                        {isCardExpanded
                          ? t("Show fewer")
                          : `+${memberPrs.length - 4} ${t("more PRs")}`}
                      </button>
                    )}
                  </div>
                )}

                <div className="topic-card-actions">
                  {(onPickTopicId || onToggleTopicTitle) && (
                    <button
                      type="button"
                      className={isSelected ? "primary sm" : "sm"}
                      aria-pressed={isSelected}
                      onClick={() => {
                        if (onPickTopicId) onPickTopicId(isSelected ? null : tp.id);
                        else onToggleTopicTitle?.(tp.title);
                      }}
                    >
                      <Icon name={isSelected ? "check" : "filter"} size={12} />
                      {isSelected ? t("Focused") : t("Focus queue")}
                    </button>
                  )}
                  {onStartReview && needsReviewPrs.length > 0 && (
                    <button
                      type="button"
                      className="ghost sm"
                      onClick={() => onStartReview(needsReviewPrs)}
                    >
                      <Icon name="pr" size={12} />
                      {t("Review")} ({needsReviewPrs.length})
                    </button>
                  )}
                  {memberPrs.length >= 2 && (
                    <button
                      type="button"
                      className="ghost sm right"
                      onClick={() =>
                        agent.open({
                          prompt: `${t("Compare these PRs, check for duplicate work or shared design, and tell me which to review first")}: ${memberPrs
                            .slice(0, 8)
                            .map((p) => `${p.repo}#${p.number}`)
                            .join(", ")}`,
                          send: true,
                        })
                      }
                    >
                      <Icon name="sparkles" size={12} />
                      {t("Compare")}
                    </button>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}

// ---- Queue page Category & Topic Strip ---------------------------------------------------------

export function CategoryStrip({
  repo,
  selectedCategories,
  onToggleCategory,
}: {
  repo: string;
  selectedCategories: string[];
  onToggleCategory: (label: string) => void;
}) {
  const t = useT();
  const toast = useToast();
  const tax = useRepoTaxonomy(repo);
  const run = useTriggerClassify(repo);
  const [collapsed, setCollapsed] = useRememberedCollapse("am.collapse.prs.categories", false);

  if (!repo) return null;
  const data = tax.data;
  if (!data || data.total_open === 0) return null;

  const nonEmpty = data.stats.filter((s) => s.total > 0);
  const busy = !!data.active_job || run.isPending;

  const start = (mode: "discover" | "batch" | "reconcile") =>
    run.mutate(
      { mode, classify_after: true },
      {
        onSuccess: (res) =>
          toast({
            title: mode === "discover" ? t("Discovering PR categories") : t("Classifying pull requests"),
            body: t("Running in the background; the list updates as it finishes."),
            icon: "sparkles",
            action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
          }),
      },
    );

  if (data.source === "none" && nonEmpty.length === 0) {
    return (
      <div className="strip cat-strip-empty">
        <Icon name="filter" size={14} />
        <span className="small">
          {t("No PR categories configured for")} <strong>{repo}</strong>.
        </span>
        <button className="primary sm right" disabled={busy} onClick={() => start("discover")}>
          <Icon name="sparkles" size={13} />
          {busy ? t("Discovering…") : t("Auto-discover categories")}
        </button>
      </div>
    );
  }

  return (
    <div className="cat-strip card">
      <div className="home-cat-head">
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <button
            type="button"
            className="link-button section-collapse-title"
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((v) => !v)}
          >
            <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={14} />
            <Icon name="filter" size={14} />
            <strong className="topic-section-heading">{t("PR categories")}</strong>
          </button>
          <span className="pill">{nonEmpty.length}</span>
          {collapsed &&
            selectedCategories.map((label) => {
              const stat = nonEmpty.find((s) => s.label === label);
              return (
                <button
                  key={label}
                  type="button"
                  className={`cat-chip cat-${stat?.color ?? "slate"} on`}
                  onClick={() => onToggleCategory(label)}
                >
                  <span className="cat-dot" aria-hidden="true" />
                  <span>{label}</span>
                  <Icon name="x" size={11} />
                </button>
              );
            })}
        </div>
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Link to={`/repos/${repo}?tab=categories`} className="small muted">
            {t("Manage categories")}
          </Link>
          <button
            type="button"
            className="ghost sm"
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((v) => !v)}
          >
            <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={13} />
            {collapsed ? t("Expand") : t("Collapse")}
          </button>
        </div>
      </div>

      {!collapsed && (
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          {nonEmpty.map((s) => {
            const on = selectedCategories.includes(s.label);
            return (
              <button
                key={s.id}
                type="button"
                aria-pressed={on}
                className={`cat-chip cat-${s.color}${on ? " on" : ""}`}
                title={s.description || `${s.label}: ${s.total}`}
                onClick={() => onToggleCategory(s.label)}
              >
                <span className="cat-dot" aria-hidden="true" />
                <span>{s.label}</span>
                <span className="n">{s.total}</span>
                {s.needs_review > 0 && (
                  <span className="sub-n" title={t("Needs review")}>
                    · {s.needs_review}
                  </span>
                )}
              </button>
            );
          })}
          {data.unclassified_count > 0 && (
            <button
              type="button"
              className={`cat-chip cat-slate${selectedCategories.includes(t("Unclassified")) ? " on" : ""}`}
              onClick={() => onToggleCategory(t("Unclassified"))}
            >
              <span>{t("Unclassified")}</span>
              <span className="n">{data.unclassified_count}</span>
            </button>
          )}
        </div>
      )}
    </div>
  );
}

// ---- PR Detail sidebar: Classification Card + Inline Editor ------------------------------------

export function PrClassificationCard({
  repo,
  number,
  classification,
}: {
  repo: string;
  number: number;
  classification: PrClassification | null | undefined;
}) {
  const t = useT();
  const toast = useToast();
  const tax = useRepoTaxonomy(repo);
  const [editing, setEditing] = useState(false);
  const [catId, setCatId] = useState(classification?.category_id ?? "");
  const [topicMode, setTopicMode] = useState(classification?.topic_id ?? "");
  const [newTopicTitle, setNewTopicTitle] = useState("");
  const [learn, setLearn] = useState(true);

  useEffect(() => {
    setCatId(classification?.category_id ?? "");
    setTopicMode(classification?.topic_id ?? "");
  }, [classification?.category_id, classification?.topic_id]);

  const override = useAct(
    (body: Record<string, unknown>) => api.put(`/api/prs/${repo}/${number}/classification`, body),
    [["pr"], ["prs"], ["taxonomy", repo]],
  );
  const reclassify = useAct(
    () => api.post<{ event: string }>(`/api/prs/${repo}/${number}/classify`, {}),
    [["pr"], ["prs"], ["work"], ["taxonomy", repo]],
  );
  const proposeLabel = useAct(
    () => api.post<{ status: string; label: string }>(`/api/prs/${repo}/${number}/classification/propose-label`, {}),
    [["pr"], ["proposals"]],
  );
  const assignDefault = useBatchAssign(repo);

  const taxonomy = tax.data?.taxonomy;
  const topics = tax.data?.topics ?? [];

  const saveOverride = () => {
    const body: Record<string, unknown> = { learn };
    if (catId) body.category_id = catId;
    if (topicMode === "__new__") {
      if (newTopicTitle.trim()) body.new_topic_title = newTopicTitle.trim();
    } else {
      body.topic_id = topicMode;
    }
    override.mutate(body, {
      onSuccess: () => {
        setEditing(false);
        setNewTopicTitle("");
        toast({ title: t("Classification updated"), icon: "check" });
      },
    });
  };

  return (
    <Section
      title={t("Classification")}
      aside={
        <span className="row" style={{ gap: 4 }}>
          {taxonomy && (
            <button className="ghost sm" onClick={() => setEditing((v) => !v)}>
              {editing ? t("Cancel") : t("Edit")}
            </button>
          )}
          <button
            className="ghost sm"
            disabled={reclassify.isPending}
            title={t("Ask an agent to classify this PR again")}
            onClick={() =>
              reclassify.mutate(undefined, {
                onSuccess: (r) =>
                  toast({
                    title: t("Classifying pull request"),
                    icon: "sparkles",
                    action: r.event ? { label: t("Watch"), onClick: () => openJob(r.event) } : undefined,
                  }),
              })
            }
          >
            <Icon name="sparkles" size={13} />
          </button>
        </span>
      }
    >
      {classification ? (
        <div className="stack" style={{ gap: 8 }}>
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            <CategoryPill c={classification} />
            {classification.secondary_categories.map((sc) => (
              <span key={sc.id} className={`cat-pill compact cat-${sc.color}`}>
                {sc.label}
              </span>
            ))}
          </div>
          {classification.topic_title && (
            <div className="stack" style={{ gap: 4 }}>
              <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                <TopicPill title={classification.topic_title} overlap={classification.topic_overlap} />
                {classification.topic_issue && (
                  <Link to={issuePath(repo, classification.topic_issue)} className="small">
                    #{classification.topic_issue}
                  </Link>
                )}
              </div>
              {classification.topic_overlap && (
                <div className="small" style={{ color: "var(--warn)" }}>
                  ⚠ {classification.topic_overlap}
                </div>
              )}
            </div>
          )}
          {classification.rationale && <div className="small muted">{classification.rationale}</div>}
          <div className="row small muted" style={{ gap: 8, flexWrap: "wrap" }}>
            <span>
              {classification.overridden
                ? `${t("Pinned by")} ${classification.override_by ?? t("maintainer")}`
                : `${t("By")} ${t(classification.by)} · ${t(classification.confidence)}`}
            </span>
            {classification.overridden && (
              <button
                className="link-button small"
                disabled={override.isPending}
                onClick={() => override.mutate({ reset: true })}
              >
                {t("Reset override")}
              </button>
            )}
          </div>
          {/* Actionable links: default domain reviewers & optional GitHub label proposal */}
          {(classification.default_reviewers?.length || classification.github_label) ? (
            <div className="row" style={{ gap: 6, flexWrap: "wrap", paddingTop: 4 }}>
              {classification.default_reviewers && classification.default_reviewers.length > 0 && (
                <button
                  className="sm"
                  disabled={assignDefault.isPending}
                  title={classification.default_reviewers.map((r) => `@${r}`).join(", ")}
                  onClick={() =>
                    assignDefault.mutate(
                      { numbers: [number], logins: classification.default_reviewers!, role: "reviewer" },
                      {
                        onSuccess: () =>
                          toast({
                            title: t("Reviewers assigned"),
                            body: classification.default_reviewers!.map((r) => `@${r}`).join(", "),
                            icon: "check",
                          }),
                      },
                    )
                  }
                >
                  <Icon name="user" size={12} />
                  {t("Assign domain reviewers")}
                </button>
              )}
              {classification.github_label && (
                <button
                  className="sm ghost"
                  disabled={proposeLabel.isPending}
                  onClick={() =>
                    proposeLabel.mutate(undefined, {
                      onSuccess: (res) =>
                        toast({
                          title: res.status === "already_labeled" ? t("Label already on PR") : t("Label action submitted"),
                          body: res.label,
                          icon: "check",
                        }),
                    })
                  }
                >
                  <Icon name="tag" size={12} />
                  + {classification.github_label}
                </button>
              )}
            </div>
          ) : null}
        </div>
      ) : (
        <span className="small muted">{t("Not classified yet.")}</span>
      )}

      {editing && taxonomy && (
        <div className="stack" style={{ gap: 8, marginTop: 10, paddingTop: 10, borderTop: "1px solid var(--border)" }}>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Task category")}</span>
            <select value={catId} onChange={(e) => setCatId(e.target.value)}>
              {taxonomy.categories.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.label}
                </option>
              ))}
              <option value={taxonomy.fallback_id}>{taxonomy.fallback_label}</option>
            </select>
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Task topic")}</span>
            <select value={topicMode} onChange={(e) => setTopicMode(e.target.value)}>
              <option value="">{t("None (standalone PR)")}</option>
              {topics.map((tp) => (
                <option key={tp.id} value={tp.id}>
                  {tp.title} ({tp.pr_count})
                </option>
              ))}
              <option value="__new__">+ {t("Create new task topic…")}</option>
            </select>
          </label>
          {topicMode === "__new__" && (
            <input
              value={newTopicTitle}
              onChange={(e) => setNewTopicTitle(e.target.value)}
              placeholder={t("New topic title…")}
            />
          )}
          <label className="row small" style={{ gap: 6 }}>
            <input type="checkbox" checked={learn} onChange={(e) => setLearn(e.target.checked)} />
            <span>{t("Remember this choice for future classifications")}</span>
          </label>
          <div className="row" style={{ gap: 6 }}>
            <button className="primary sm" disabled={override.isPending} onClick={saveOverride}>
              {override.isPending ? t("Saving…") : t("Save")}
            </button>
            <button className="ghost sm" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
          </div>
        </div>
      )}
      <ErrorBox error={override.error || reclassify.error || proposeLabel.error || assignDefault.error} />
    </Section>
  );
}

// ---- PR Detail sidebar: Related / Same-Task / Overlapping PRs Card -----------------------------

export function RelatedPrsCard({
  repo,
  number,
  related,
}: {
  repo: string;
  number: number;
  related: RelatedPr[] | undefined;
}) {
  const t = useT();
  const agent = useAgent();
  if (!related || related.length === 0) return null;

  const compareAll = () => {
    const refs = [`${repo}#${number}`, ...related.slice(0, 5).map((r) => `${r.repo}#${r.number}`)].join(", ");
    agent.open({
      prompt: `${t("Compare these related PRs, check for duplicate work or conflicts, and advise review order")}: ${refs}`,
      send: true,
    });
  };

  return (
    <Section
      title={t("Related PRs")}
      aside={
        <button className="ghost sm" onClick={compareAll}>
          <Icon name="sparkles" size={13} />
          {t("Compare")}
        </button>
      }
    >
      <div className="stack" style={{ gap: 8 }}>
        {related.map((r) => (
          <div key={r.number} className="related-pr-row">
            <div className="row" style={{ gap: 6, flexWrap: "nowrap", alignItems: "flex-start" }}>
              <Tier tier={r.tier} />
              <div className="stack" style={{ gap: 2, minWidth: 0, flex: 1 }}>
                <Link to={prPath(r.repo, r.number)} style={{ color: "var(--text)", fontWeight: 550, fontSize: 13 }}>
                  #{r.number} {r.title}
                </Link>
                <div className="row small muted" style={{ gap: 6, flexWrap: "wrap" }}>
                  <span>@{r.author}</span>
                  <ReviewState state={r.review_state} />
                  {r.relation === "same_topic" ? (
                    <span className="pill tag">{t("Same task")}</span>
                  ) : (
                    <span className="pill status-warn" title={r.shared_paths.join(", ")}>
                      {t("Overlap")} {r.overlap_score ? `${Math.round(r.overlap_score * 100)}%` : ""}
                    </span>
                  )}
                </div>
              </div>
            </div>
          </div>
        ))}
      </div>
    </Section>
  );
}

// ---- Repository Settings: Taxonomy Studio & Active Topics Tab ----------------------------------

export function RepoCategoriesTab({ repo }: { repo: string }) {
  const t = useT();
  const toast = useToast();
  const agent = useAgent();
  const tax = useRepoTaxonomy(repo);
  const run = useTriggerClassify(repo);

  const [cats, setCats] = useState<PrCategoryDef[]>([]);
  const [fallbackLabel, setFallbackLabel] = useState("Other");
  const [notes, setNotes] = useState("");
  const [dirty, setDirty] = useState(false);

  const saveTax = useAct(
    () =>
      api.put<{ applied: boolean; reason: string }>(`/api/repos/${repo}/taxonomy`, {
        categories: cats,
        fallback_id: "other",
        fallback_label: fallbackLabel.trim() || "Other",
        grouping_notes: notes,
      }),
    [["taxonomy", repo], ["prs"], ["memory"]],
  );

  const updateTopic = useAct(
    ({ id, body }: { id: string; body: Record<string, unknown> }) => api.patch(`/api/repos/${repo}/topics/${id}`, body),
    [["taxonomy", repo], ["prs"]],
  );
  const deleteTopic = useAct(
    (id: string) => api.del(`/api/repos/${repo}/topics/${id}`),
    [["taxonomy", repo], ["prs"]],
  );

  useEffect(() => {
    const tdata = tax.data?.taxonomy;
    if (tdata && !dirty) {
      setCats(tdata.categories);
      setFallbackLabel(tdata.fallback_label || "Other");
      setNotes(tdata.grouping_notes || "");
    }
  }, [tax.data?.taxonomy, dirty]);

  if (tax.isLoading) {
    return (
      <div className="card">
        <Skeleton rows={6} />
      </div>
    );
  }
  const data = tax.data;
  if (!data) return <ErrorBox error={tax.error} />;

  const busy = !!data.active_job || run.isPending;

  const updateCat = (idx: number, patch: Partial<PrCategoryDef>) => {
    setDirty(true);
    setCats((prev) => prev.map((c, i) => (i === idx ? { ...c, ...patch } : c)));
  };

  const addCat = (preset?: Partial<PrCategoryDef>) => {
    setDirty(true);
    const n = cats.length + 1;
    setCats((prev) => [
      ...prev,
      {
        id: preset?.id || `category_${n}`,
        label: preset?.label || "",
        description: preset?.description || "",
        paths: preset?.paths || [],
        keywords: preset?.keywords || [],
        color: preset?.color || CATEGORY_COLORS[prev.length % CATEGORY_COLORS.length],
        default_reviewers: preset?.default_reviewers || [],
        github_label: preset?.github_label || null,
      },
    ]);
  };

  const removeCat = (idx: number) => {
    setDirty(true);
    setCats((prev) => prev.filter((_, i) => i !== idx));
  };

  const moveCat = (idx: number, dir: -1 | 1) => {
    const target = idx + dir;
    if (target < 0 || target >= cats.length) return;
    setDirty(true);
    setCats((prev) => {
      const next = [...prev];
      [next[idx], next[target]] = [next[target], next[idx]];
      return next;
    });
  };

  const acceptSuggestion = (s: TaxonomySuggestion) => {
    addCat({ id: s.id, label: s.label, description: s.description });
  };

  const start = (mode: "discover" | "batch" | "reconcile") =>
    run.mutate(
      { mode, classify_after: true },
      {
        onSuccess: (res) => {
          setDirty(false);
          toast({
            title: mode === "discover" ? t("Discovering PR categories") : t("Classifying pull requests"),
            body: t("Watch the agent work; the taxonomy updates when finished."),
            icon: "sparkles",
            action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
          });
        },
      },
    );

  return (
    <div className="stack" style={{ gap: 16 }}>
      <ClassifyProgress repo={repo} />

      <Section
        title={t("PR category taxonomy")}
        hint={
          data.source === "approved"
            ? t("Saved in knowledge/pr_taxonomy.yaml")
            : data.source === "auto"
              ? t("Auto-discovered from open PRs — review and save to lock in your repository's taxonomy")
              : t("Not configured yet")
        }
        aside={
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            <button className="sm" disabled={busy} onClick={() => start("discover")}>
              <Icon name="sparkles" size={13} />
              {t("Auto-discover from PRs")}
            </button>
            <button className="sm" disabled={busy || !data.taxonomy} onClick={() => start("reconcile")}>
              <Icon name="refresh" size={13} />
              {t("Reclassify all & merge tasks")}
            </button>
            <button
              className="agent sm"
              onClick={() =>
                agent.open({
                  context: { page: "repository", repo, number: null, label: repo },
                  prompt: `${t("Adjust the PR classification taxonomy for")} ${repo}: `,
                })
              }
            >
              <Icon name="sparkles" size={13} />
              {t("Adjust with agent")}
            </button>
          </div>
        }
      >
        {data.suggestions.length > 0 && (
          <div className="strip question" style={{ marginBottom: 12 }}>
            <Icon name="sparkles" size={14} />
            <div className="stack" style={{ gap: 4, flex: 1 }}>
              <strong>{t("Suggested new categories")}</strong>
              {data.suggestions.map((s) => (
                <div key={s.id} className="row small" style={{ gap: 8 }}>
                  <span>
                    <strong>{s.label}</strong> (<code>{s.id}</code>): {s.description}
                  </span>
                  <button className="sm right" onClick={() => acceptSuggestion(s)}>
                    + {t("Add")}
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}

        {cats.length === 0 ? (
          <Empty icon="filter">
            {t("No PR categories defined yet. Click Auto-discover from PRs to let an agent propose a tailored taxonomy, or add categories manually.")}
            <div style={{ marginTop: 10 }}>
              <button className="sm" onClick={() => addCat()}>
                <Icon name="plus" size={13} /> {t("Add category")}
              </button>
            </div>
          </Empty>
        ) : (
          <div className="stack" style={{ gap: 10 }}>
            {cats.map((c, idx) => (
              <div key={`${c.id}-${idx}`} className="tax-cat-editor">
                <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                  <select
                    value={c.color}
                    aria-label={t("Color")}
                    onChange={(e) => updateCat(idx, { color: e.target.value as CategoryColor })}
                    style={{ width: 92 }}
                  >
                    {CATEGORY_COLORS.map((col) => (
                      <option key={col} value={col}>
                        {col}
                      </option>
                    ))}
                  </select>
                  <span className={`cat-dot cat-dot-${c.color}`} style={{ width: 10, height: 10 }} />
                  <input
                    value={c.label}
                    onChange={(e) => updateCat(idx, { label: e.target.value })}
                    placeholder={t("Display name (e.g. New Real Robot)")}
                    className="tax-grow"
                  />
                  <input
                    value={c.id}
                    onChange={(e) => updateCat(idx, { id: e.target.value })}
                    placeholder="slug_id"
                    className="mono"
                    style={{ width: 150 }}
                  />
                  <button className="ghost icon sm" title={t("Move up")} disabled={idx === 0} onClick={() => moveCat(idx, -1)}>
                    ↑
                  </button>
                  <button className="ghost icon sm" title={t("Move down")} disabled={idx === cats.length - 1} onClick={() => moveCat(idx, 1)}>
                    ↓
                  </button>
                  <button className="ghost icon sm" title={t("Remove")} onClick={() => removeCat(idx)}>
                    <Icon name="x" size={13} />
                  </button>
                </div>
                <textarea
                  rows={2}
                  value={c.description}
                  onChange={(e) => updateCat(idx, { description: e.target.value })}
                  placeholder={t("Boundary rules for the agent (what belongs here and what does not)")}
                />
                <div className="tax-cat-meta">
                  <label className="stack" style={{ gap: 2 }}>
                    <span className="small muted">{t("Path hints (comma-separated globs)")}</span>
                    <input
                      value={c.paths.join(", ")}
                      onChange={(e) =>
                        updateCat(idx, {
                          paths: e.target.value
                            .split(",")
                            .map((s) => s.trim())
                            .filter(Boolean),
                        })
                      }
                      placeholder="src/envs/**, configs/sim/**"
                    />
                  </label>
                  <label className="stack" style={{ gap: 2 }}>
                    <span className="small muted">{t("Keywords (comma-separated)")}</span>
                    <input
                      value={c.keywords.join(", ")}
                      onChange={(e) =>
                        updateCat(idx, {
                          keywords: e.target.value
                            .split(",")
                            .map((s) => s.trim())
                            .filter(Boolean),
                        })
                      }
                      placeholder="simulator, env, benchmark"
                    />
                  </label>
                  <label className="stack" style={{ gap: 2 }}>
                    <span className="small muted">{t("Default reviewers (GitHub logins)")}</span>
                    <input
                      value={c.default_reviewers.join(", ")}
                      onChange={(e) =>
                        updateCat(idx, {
                          default_reviewers: e.target.value
                            .split(",")
                            .map((s) => s.trim().replace(/^@/, ""))
                            .filter(Boolean),
                        })
                      }
                      placeholder="alice, bob"
                    />
                  </label>
                  <label className="stack" style={{ gap: 2 }}>
                    <span className="small muted">{t("Optional GitHub label")}</span>
                    <input
                      value={c.github_label ?? ""}
                      onChange={(e) => updateCat(idx, { github_label: e.target.value.trim() || null })}
                      placeholder="area/simulator"
                    />
                  </label>
                </div>
              </div>
            ))}

            <div className="row" style={{ gap: 10, flexWrap: "wrap", alignItems: "flex-start" }}>
              <label className="stack tax-grow" style={{ gap: 4 }}>
                <span className="small muted">{t("Repository classification rules (grouping notes)")}</span>
                <textarea
                  rows={2}
                  value={notes}
                  onChange={(e) => {
                    setDirty(true);
                    setNotes(e.target.value);
                  }}
                  placeholder={t("e.g. Prefer primary intent: new feature integrations go to their subsystem, small fixes go to Bug Fix.")}
                />
              </label>
              <label className="stack" style={{ gap: 4, width: 180 }}>
                <span className="small muted">{t("Fallback label")}</span>
                <input
                  value={fallbackLabel}
                  onChange={(e) => {
                    setDirty(true);
                    setFallbackLabel(e.target.value);
                  }}
                />
              </label>
            </div>

            <div className="row" style={{ gap: 8, flexWrap: "wrap", paddingTop: 4 }}>
              <button className="sm" onClick={() => addCat()}>
                <Icon name="plus" size={13} /> {t("Add category")}
              </button>
              <span className="spacer" />
              {data.corrections_count > 0 && (
                <span className="small muted">
                  {data.corrections_count} {t("learned human corrections")}
                </span>
              )}
              <button
                className="primary"
                disabled={saveTax.isPending || cats.some((c) => !c.label.trim() || !c.id.trim())}
                onClick={() =>
                  saveTax.mutate(undefined, {
                    onSuccess: (res) => {
                      setDirty(false);
                      toast({
                        title: res.applied ? t("Taxonomy saved") : t("Taxonomy change proposed"),
                        body: res.applied ? t("Saved to knowledge/pr_taxonomy.yaml.") : res.reason,
                        icon: res.applied ? "check" : "inbox",
                      });
                    },
                  })
                }
              >
                {saveTax.isPending
                  ? t("Saving…")
                  : data.can_configure
                    ? t("Save taxonomy")
                    : t("Propose taxonomy change")}
              </button>
            </div>
          </div>
        )}
        <ErrorBox error={saveTax.error || run.error} />
      </Section>

      {/* Active Topics management */}
      <Section title={t("Active task topics")} hint={`${data.topics.length} ${t("active")}`}>
        {data.topics.length === 0 ? (
          <Empty icon="tag">{t("No multi-PR task topics yet. Run Reclassify all & merge tasks to cluster related PRs.")}</Empty>
        ) : (
          <div className="stack" style={{ gap: 8 }}>
            {data.topics.map((tp: PrTopicSummary) => (
              <div key={tp.id} className="tax-topic-row">
                <div className="stack" style={{ gap: 3, flex: 1, minWidth: 0 }}>
                  <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                    <strong>{tp.title}</strong>
                    {tp.category_label && (
                      <CategoryPill
                        compact
                        c={{
                          category_id: tp.category_id || "other",
                          category_label: tp.category_label,
                          category_color: tp.category_color || "slate",
                        }}
                      />
                    )}
                    <span className="small muted">
                      {tp.pr_count} PRs · {tp.needs_review} {t("needs review")}
                    </span>
                    {tp.issue_number && (
                      <Link to={issuePath(repo, tp.issue_number)} className="small">
                        Issue #{tp.issue_number}
                      </Link>
                    )}
                  </div>
                  {tp.summary && <span className="small muted">{tp.summary}</span>}
                  {tp.overlap_warning && (
                    <div className="row small" style={{ gap: 8, color: "var(--warn)" }}>
                      <span>⚠ {tp.overlap_warning}</span>
                      <button
                        className="link-button small"
                        onClick={() => updateTopic.mutate({ id: tp.id, body: { overlap_warning: "" } })}
                      >
                        {t("Dismiss warning")}
                      </button>
                    </div>
                  )}
                </div>
                <div className="row" style={{ gap: 6 }}>
                  <Link
                    className="button ghost sm"
                    to={`/prs?repo=${encodeURIComponent(repo)}&f.topic=${encodeURIComponent(tp.title)}`}
                  >
                    {t("View PRs")}
                  </Link>
                  <button
                    className="ghost sm"
                    title={t("Archive topic")}
                    onClick={() => deleteTopic.mutate(tp.id)}
                  >
                    <Icon name="x" size={13} />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
        <ErrorBox error={updateTopic.error || deleteTopic.error} />
      </Section>
    </div>
  );
}

// ---- Repository Statistics tab: Backlog by PR Category -----------------------------------------

export function CategoryBacklogCard({ repo }: { repo: string }) {
  const t = useT();
  const tax = useRepoTaxonomy(repo);
  const data = tax.data;
  if (!data || data.stats.every((s) => s.total === 0)) return null;
  const rows = data.stats.filter((s) => s.total > 0).sort((a, b) => b.total - a.total);
  const maxTotal = Math.max(1, ...rows.map((r) => r.total));

  return (
    <Section title={t("Open PR backlog by category")} hint={`${data.total_open} ${t("open")}`}>
      <div className="stack" style={{ gap: 8 }}>
        {rows.map((s: CategoryStat) => (
          <div key={s.id} className="cat-stat-row">
            <div className="row cat-stat-label">
              <span className={`cat-dot cat-dot-${s.color}`} />
              <Link
                to={`/prs?repo=${encodeURIComponent(repo)}&f.category=${encodeURIComponent(s.label)}`}
                style={{ color: "var(--text)", fontWeight: 550, fontSize: 13 }}
              >
                {s.label}
              </Link>
            </div>
            <div className="cat-stat-track">
              <div
                className={`cat-stat-fill cat-bg-${s.color}`}
                style={{ width: `${Math.max(4, Math.round((s.total / maxTotal) * 100))}%` }}
              />
            </div>
            <div className="row small num cat-stat-nums">
              <strong>{s.total}</strong>
              <span className="muted">
                {s.needs_review} {t("needs review")}
              </span>
              {s.avg_age_days != null && (
                <span className="muted" title={t("Average open age")}>
                  ~{s.avg_age_days}d
                </span>
              )}
            </div>
          </div>
        ))}
      </div>
    </Section>
  );
}
