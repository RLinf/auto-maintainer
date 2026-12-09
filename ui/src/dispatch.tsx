// Repository Task Dispatch Center UI:
// - useRepoDispatch(repo)
// - HomeMyDeskCard (compact personal priority buckets for Home.tsx)
// - DispatchTab (Ball-in-court pipeline, AI weekly sprint plan, team capacity/OOO roster, smart triage)
// - RadarDigestTab (SLA & bottleneck radar, Feishu interactive digest & alert push center)

import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  api,
  type AssignedPrItem,
  type BallInCourt,
  type DeliverableStage,
  type DigestConfig,
  type MemberLoadStatus,
  type MemberWorkload,
  type PrRow,
  type RepoDispatchView,
} from "./api";
import { useAgent } from "./agent";
import { ElapsedAge, Empty, ErrorBox, issuePath, prPath, Quality, Section, Tier, useAct, When } from "./components";
import { priorityRank, usePrs } from "./data";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { ProjectBadge, STAGE_LABEL, usePushFeishuFeedback } from "./mainlines";
import { Markdown } from "./markdown";
import { openJob } from "./openJob";
import { ProgressInline } from "./progress";
import { Skeleton, useToast } from "./ui";
import { Person } from "./avatar";

export function useRepoDispatch(repo: string) {
  return useQuery({
    queryKey: ["dispatch", repo],
    queryFn: () => api.get<RepoDispatchView>(`/api/repos/${repo}/dispatch`),
    enabled: !!repo,
    refetchInterval: (q) => (q.state.data?.active_job ? 8_000 : false),
  });
}

const COURT_META: { key: BallInCourt; label: string }[] = [
  { key: "triage", label: "Needs triage" },
  { key: "reviewer", label: "Waiting on reviewer" },
  { key: "author", label: "Waiting on author" },
  { key: "ci", label: "CI blocked" },
  { key: "merge", label: "Ready to merge" },
];

const LOAD_STATUS_LABEL: Record<MemberLoadStatus, string> = {
  available: "Available",
  busy: "Busy",
  overloaded: "Overloaded",
  ooo: "OOO",
  excluded: "Excluded",
};

const COURT_LABEL: Record<BallInCourt, string> = {
  triage: "Needs triage",
  reviewer: "Waiting on reviewer",
  author: "Waiting on author",
  ci: "CI blocked",
  merge: "Ready to merge",
};

// ---- Home Page: Personal "My Desk" Strip -------------------------------------------------------

export function HomeMyDeskCard({ repo, login }: { repo: string; login: string }) {
  const t = useT();
  const q = useRepoDispatch(repo);
  const [bucket, setBucket] = useState<"blocking" | "action" | "ready" | "tasks">("blocking");

  if (!repo || q.isLoading || !q.data) return null;
  const desk = q.data.my_desk;
  const total =
    desk.blocking_others.length +
    desk.my_prs_need_action.length +
    desk.ready_to_land.length +
    desk.my_tasks.length;
  if (total === 0 && !desk.is_ooo) return null;

  const buckets = [
    { id: "blocking" as const, label: t("Blocking others"), count: desk.blocking_others.length },
    { id: "action" as const, label: t("My PRs need action"), count: desk.my_prs_need_action.length },
    { id: "ready" as const, label: t("Ready to land"), count: desk.ready_to_land.length },
    { id: "tasks" as const, label: t("My deliverables & issues"), count: desk.my_tasks.length },
  ].filter((b) => b.count > 0);

  const activeBucket = buckets.some((b) => b.id === bucket) ? bucket : (buckets[0]?.id ?? "blocking");

  return (
    <section className="card home-mydesk">
      <div className="home-cat-head">
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Icon name="user" size={16} />
          <strong style={{ fontSize: 15 }}>{t("My desk")}</strong>
          <span className="small muted">@{login}</span>
          {desk.is_ooo && (
            <span className="ml-alert-chip warn">
              {t("OOO")}
              {desk.ooo_until ? ` → ${desk.ooo_until}` : ""}
            </span>
          )}
        </div>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          {buckets.map((b) => (
            <button
              key={b.id}
              type="button"
              className={`chip-btn ${activeBucket === b.id ? "on" : ""}`}
              style={{ borderStyle: "solid", height: 28 }}
              onClick={() => setBucket(b.id)}
            >
              {b.label} <span className="n">{b.count}</span>
            </button>
          ))}
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}&tab=dispatch`} className="btn ghost sm">
            {t("Dispatch center")} →
          </Link>
        </div>
      </div>

      {activeBucket === "tasks" ? (
        <div className="list">
          {desk.my_tasks.slice(0, 6).map((item) => (
            <div key={item.id} className="list-row">
              {item.tier &&
                (item.kind === "deliverable" ? (
                  <span className={`ml-prio-tag prio-${item.tier.toLowerCase()}`}>{t(`Track ${item.tier}`)}</span>
                ) : (
                  <Tier tier={item.tier} />
                ))}
              <div className="stack tax-grow" style={{ gap: 2 }}>
                <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                  {item.kind === "issue" && item.number ? (
                    <Link to={issuePath(repo, item.number)} style={{ fontWeight: 550 }}>
                      {item.title}
                    </Link>
                  ) : (
                    <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} style={{ fontWeight: 550 }}>
                      {item.title}
                    </Link>
                  )}
                  {item.critical_path && <span className="ml-alert-chip bad">{t("Critical path")}</span>}
                </div>
                <span className="small muted">{item.subtitle}</span>
              </div>
              <span className="pill">
                {t(STAGE_LABEL[item.stage as DeliverableStage] ?? item.stage)}
              </span>
            </div>
          ))}
        </div>
      ) : (
        <div className="list">
          {(activeBucket === "blocking"
            ? desk.blocking_others
            : activeBucket === "action"
              ? desk.my_prs_need_action
              : desk.ready_to_land
          )
            .slice(0, 6)
            .map((p) => (
              <div key={p.number} className="list-row">
                <Tier tier={p.tier} />
                <div className="stack tax-grow" style={{ gap: 2 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <Link to={prPath(repo, p.number)} style={{ fontWeight: 550 }}>
                      #{p.number} {p.title}
                    </Link>
                    {p.mainline_title && <span className="pill">{p.mainline_title}</span>}
                    {p.overdue && <span className="ml-alert-chip bad">{Math.round(p.waiting_hours)}h</span>}
                  </div>
                  <span className="small muted">
                    {t(p.reason)} · {Math.round(p.waiting_hours)}h
                  </span>
                </div>
              </div>
            ))}
        </div>
      )}
    </section>
  );
}

// ---- Roadmap Tab: Dispatch & Workload ----------------------------------------------------------

export function DispatchTab({
  repo,
  onOpenFeishuGuide,
}: {
  repo: string;
  onOpenFeishuGuide?: (mode: "app" | "webhook") => void;
}) {
  const t = useT();
  const toast = useToast();
  const agent = useAgent();
  const q = useRepoDispatch(repo);
  const feedbackAct = usePushFeishuFeedback(repo);
  const [notifyFeishu, setNotifyFeishu] = useState(true);
  const [editingMember, setEditingMember] = useState<MemberWorkload | null>(null);
  const [courtFilter, setCourtFilter] = useState<BallInCourt | null>(null);
  const [search, setSearch] = useState("");
  const [assignedView, setAssignedView] = useState<"list" | "person">("list");
  const [assignedSort, setAssignedSort] = useState<"priority" | "ready" | "waiting" | "age" | "newest">("priority");
  const [assigneeFilter, setAssigneeFilter] = useState<string>("");
  const [overdueOnly, setOverdueOnly] = useState(false);
  const [showExcluded, setShowExcluded] = useState(false);
  const [pickerPr, setPickerPr] = useState<number | null>(null);
  const allPrsQ = usePrs();
  const prByNum = useMemo(() => {
    const map = new Map<number, PrRow>();
    for (const r of allPrsQ.data ?? []) {
      if (r.repo === repo) map.set(r.number, r);
    }
    return map;
  }, [allPrsQ.data, repo]);

  const assignAct = useAct(
    (payload: {
      items: { kind: "pr" | "issue"; number: number; login: string; role: "owner" | "reviewer" | "triager"; reason?: string }[];
      notify_feishu: boolean;
    }) => api.post<{ assigned: number; feishu_sent: number }>(`/api/repos/${repo}/dispatch/assign`, payload),
    [["dispatch", repo], ["prs"], ["issues"]],
  );

  const unassignPrAct = useAct(
    (payload: { number: number; login: string; role: "owner" | "reviewer" }) =>
      api.del(`/api/prs/${repo}/${payload.number}/assignees/${encodeURIComponent(payload.login)}?role=${payload.role}`),
    [["dispatch", repo], ["prs"], ["pr"]],
  );

  const planAct = useAct(
    () => api.post<{ run: string; event: string }>(`/api/repos/${repo}/dispatch/plan`, {}),
    [["dispatch", repo], ["work"]],
  );

  const syncMembersAct = useAct(
    (chat_id: string) =>
      api.post<{
        matched: { login: string; open_id: string; name: string; via: string }[];
        already_bound: number;
        unmatched: { open_id: string; name: string }[];
        total_members: number;
      }>(`/api/repos/${repo}/dispatch/feishu-sync-members`, { chat_id }),
    [["dispatch", repo]],
  );

  const saveMember = useAct(
    (payload: {
      login: string;
      weekly_review_cap: number;
      weekly_owner_cap: number;
      ooo_until: string | null;
      ooo_note: string;
      focus_areas: string[];
      feishu_open_id: string;
      exclude_from_review: boolean;
      exclude_reason: string;
    }) =>
      api.put(`/api/repos/${repo}/dispatch/members/${encodeURIComponent(payload.login)}`, {
        weekly_review_cap: payload.weekly_review_cap,
        weekly_owner_cap: payload.weekly_owner_cap,
        ooo_until: payload.ooo_until,
        ooo_note: payload.ooo_note,
        focus_areas: payload.focus_areas,
        feishu_open_id: payload.feishu_open_id,
        exclude_from_review: payload.exclude_from_review,
        exclude_reason: payload.exclude_reason,
      }),
    [["dispatch", repo]],
  );

  const needle = search.trim().toLowerCase();
  const data = q.data;
  const assignedPrs: AssignedPrItem[] = data?.assigned_prs ?? [];
  const filteredUnstaffed = useMemo(() => {
    const src = data?.unstaffed_prs ?? [];
    return src.filter((p) => {
      if (courtFilter && p.court !== courtFilter) return false;
      if (!needle) return true;
      const hay = `#${p.number} ${p.title} ${p.author} ${p.category_label ?? ""} ${p.mainline?.mainline_title ?? ""} ${p.suggestions.map((s) => `${s.login} ${s.alias}`).join(" ")}`.toLowerCase();
      return hay.includes(needle);
    });
  }, [data?.unstaffed_prs, courtFilter, needle]);

  const assignedLoginOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of assignedPrs) {
      for (const a of p.assignees) map.set(a.login.toLowerCase(), a.login);
    }
    return [...map.values()].sort((a, b) => a.localeCompare(b));
  }, [assignedPrs]);

  const filteredAssigned = useMemo(() => {
    const tierScore = (t?: string | null) => ({ P0: 4, P1: 3, P2: 2, P3: 1 }[t ?? ""] ?? 0);
    const list = assignedPrs.filter((p) => {
      if (courtFilter && p.court !== courtFilter) return false;
      if (overdueOnly && !p.overdue) return false;
      if (assigneeFilter && !p.assignees.some((a) => a.login.toLowerCase() === assigneeFilter.toLowerCase())) return false;
      if (!needle) return true;
      const hay = `#${p.number} ${p.title} ${p.author} ${p.category_label ?? ""} ${p.mainline?.mainline_title ?? ""} ${p.assignees.map((a) => a.login).join(" ")}`.toLowerCase();
      return hay.includes(needle);
    });
    return [...list].sort((a, b) => {
      const ra = prByNum.get(a.number);
      const rb = prByNum.get(b.number);
      if (assignedSort === "ready") {
        return (rb?.progress?.completeness?.value ?? 0) - (ra?.progress?.completeness?.value ?? 0) || b.waiting_hours - a.waiting_hours;
      }
      if (assignedSort === "waiting") return b.waiting_hours - a.waiting_hours;
      if (assignedSort === "age") return (b.age_hours ?? b.waiting_hours) - (a.age_hours ?? a.waiting_hours);
      if (assignedSort === "newest") return b.number - a.number;
      // priority (default, matches Home ranking)
      if (ra && rb) return priorityRank(rb) - priorityRank(ra);
      return tierScore(b.tier) - tierScore(a.tier) || b.waiting_hours - a.waiting_hours;
    });
  }, [assignedPrs, courtFilter, overdueOnly, assigneeFilter, needle, assignedSort, prByNum]);

  const groupedByPerson = useMemo(() => {
    const map = new Map<string, { login: string; items: { pr: AssignedPrItem; role: "owner" | "reviewer" }[] }>();
    for (const pr of filteredAssigned) {
      for (const a of pr.assignees) {
        const key = a.login.toLowerCase();
        const entry = map.get(key) ?? { login: a.login, items: [] };
        entry.items.push({ pr, role: a.role });
        map.set(key, entry);
      }
    }
    return [...map.values()].sort((a, b) => b.items.length - a.items.length || a.login.localeCompare(b.login));
  }, [filteredAssigned]);

  if (q.isLoading) {
    return (
      <div className="card">
        <Skeleton rows={6} />
      </div>
    );
  }
  if (q.error) return <ErrorBox error={q.error} />;
  if (!data) return null;

  const busy = !!data.active_job || planAct.isPending;
  const assignableMembers = data.workloads.filter((w) => !w.exclude_from_review && w.status !== "excluded");
  const excludedCount = data.workloads.filter((w) => w.exclude_from_review || w.status === "excluded").length;
  const visibleWorkloads = data.workloads.filter((w) => {
    if (!showExcluded && (w.exclude_from_review || w.status === "excluded")) return false;
    if (!needle) return true;
    const hay = `${w.login} ${w.alias} ${w.role} ${w.areas.join(" ")} ${w.focus_areas.join(" ")}`.toLowerCase();
    return hay.includes(needle);
  });

  const askAgentAboutPr = (number: number, title: string) =>
    agent.open({
      context: { page: "pr", repo, number, label: `${repo}#${number}` },
      prompt: `关于 PR #${number} (${title})：`,
    });

  const toggleExclude = (w: MemberWorkload) =>
    saveMember.mutate(
      {
        login: w.login,
        weekly_review_cap: w.weekly_review_cap,
        weekly_owner_cap: w.weekly_owner_cap,
        ooo_until: w.ooo_until,
        ooo_note: w.ooo_note,
        focus_areas: w.focus_areas,
        feishu_open_id: w.feishu_open_id,
        exclude_from_review: !w.exclude_from_review,
        exclude_reason: !w.exclude_from_review ? w.exclude_reason || "excluded" : "",
      },
      {
        onSuccess: () =>
          toast({
            title: !w.exclude_from_review
              ? `${t("Excluded from review recommendations")}: @${w.login}`
              : `${t("Re-enabled for review recommendations")}: @${w.login}`,
            icon: "check",
          }),
      },
    );

  const dispatchOne = (
    kind: "pr" | "issue",
    number: number,
    login: string,
    role: "owner" | "reviewer" | "triager",
    reason = "",
  ) =>
    assignAct.mutate(
      { items: [{ kind, number, login, role, reason }], notify_feishu: notifyFeishu },
      {
        onSuccess: (res) =>
          toast({
            title: `${t("Assigned")} @${login}`,
            body: res.feishu_sent > 0 ? t("Notification card sent to Feishu.") : undefined,
            icon: "check",
          }),
      },
    );

  const applyAllRebalance = () => {
    const items = data.sprint_plan?.rebalance ?? [];
    if (!items.length) return;
    assignAct.mutate(
      {
        items: items.map((it) => ({
          kind: it.kind,
          number: it.number,
          login: it.to_login,
          role: it.role,
          reason: it.reason,
        })),
        notify_feishu: notifyFeishu,
      },
      {
        onSuccess: (res) =>
          toast({
            title: `${t("Applied")} ${res.assigned} ${t("dispatch assignments")}`,
            icon: "check",
          }),
      },
    );
  };

  const assignAllUnstaffed = () => {
    const items = data.unstaffed_prs
      .filter((p) => p.suggestions.length > 0)
      .map((p) => ({
        kind: "pr" as const,
        number: p.number,
        login: p.suggestions[0].login,
        role: "reviewer" as const,
        reason: p.suggestions[0].reason,
      }));
    if (!items.length) return;
    assignAct.mutate(
      { items, notify_feishu: notifyFeishu },
      {
        onSuccess: (res) =>
          toast({
            title: `${t("Assigned")} ${res.assigned} PRs`,
            body: res.feishu_sent > 0 ? t("Notification card sent to Feishu.") : undefined,
            icon: "check",
          }),
      },
    );
  };

  const notifyMembers = (logins?: string[]) =>
    feedbackAct.mutate(
      { write_docs: false, notify_users: true, notify_group: false, logins: logins ?? null },
      {
        onSuccess: (res) =>
          toast({
            title:
              res.users_notified.length > 0
                ? `${t("Sent Feishu progress cards to")} ${res.users_notified.map((l) => `@${l}`).join(", ")}`
                : t("No Feishu members with pending alerts or configured contacts"),
            icon: res.users_notified.length > 0 ? "check" : "alert",
          }),
      },
    );

  const hasFeishuContacts = data.workloads.some((w) => !!w.feishu_open_id);

  return (
    <div className="stack" style={{ gap: 16 }}>
      {/* Ball-in-court pipeline strip + search */}
      <section className="card stack" style={{ gap: 10 }}>
        <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
          <strong>{t("PR ball-in-court pipeline")}</strong>
          {(courtFilter || search) && (
            <button
              type="button"
              className="ghost sm"
              onClick={() => {
                setCourtFilter(null);
                setSearch("");
              }}
            >
              {t("Clear filter")}
            </button>
          )}
          <span className="spacer" />
          <button
            type="button"
            className="sm"
            onClick={() =>
              agent.open({
                context: { page: "roadmap", repo, number: null, label: `${t("PR Assignment")} · ${repo}` },
              })
            }
          >
            <Icon name="sparkles" size={13} />
            {t("Assign or schedule CI via agent")}
          </button>
          {data.feishu_configured && (
            <label className="row small" style={{ gap: 5 }}>
              <input
                type="checkbox"
                checked={notifyFeishu}
                onChange={(e) => setNotifyFeishu(e.target.checked)}
              />
              {t("Notify assignee via Feishu")}
            </label>
          )}
        </div>
        <div className="dispatch-court-grid">
          {COURT_META.map((c) => {
            const active = courtFilter === c.key;
            return (
              <button
                key={c.key}
                type="button"
                className={`dispatch-court-tile clickable court-${c.key}${active ? " on" : ""}`}
                aria-pressed={active}
                onClick={() => setCourtFilter(active ? null : c.key)}
                title={t("Click to filter PRs by this stage")}
              >
                <span className="dispatch-court-num">{data.court_counts[c.key] ?? 0}</span>
                <span className="small muted">{t(c.label)}</span>
              </button>
            );
          })}
        </div>
        <label className="search dispatch-search" style={{ maxWidth: 480 }}>
          <Icon name="search" size={14} />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && setSearch("")}
            placeholder={t("Search PRs, assignees, reviewers, categories, or members…")}
            aria-label={t("Search")}
          />
          {search && (
            <button type="button" className="ghost icon sm" aria-label={t("Clear")} onClick={() => setSearch("")}>
              <Icon name="x" size={13} />
            </button>
          )}
        </label>
      </section>

      {/* AI Weekly Sprint & Dispatch Plan */}
      <Section
        title={t("AI weekly sprint & dispatch plan")}
        collapsible
        defaultCollapsed={!data.sprint_plan}
        storageKey={`am.dispatch.plan.${repo}`}
        aside={
          <button
            type="button"
            className="primary sm"
            disabled={busy}
            onClick={() =>
              planAct.mutate(undefined, {
                onSuccess: (res) =>
                  toast({
                    title: t("Generating weekly sprint & dispatch plan"),
                    body: t("Running in the background; this page updates automatically."),
                    icon: "sparkles",
                    action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
                  }),
              })
            }
          >
            <Icon name="sparkles" size={14} />
            {busy ? t("Planning…") : t("Generate weekly plan")}
          </button>
        }
      >
        {!data.sprint_plan ? (
          <div className="small muted">
            {t("Let an agent synthesize this week's Must-Land PRs, Must-Start mainline gaps, reviewer rebalance assignments, and items to defer.")}
          </div>
        ) : (
          <div className="stack" style={{ gap: 12 }}>
            <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
              <strong>{data.sprint_plan.headline}</strong>
              <span className="small muted">
                <When at={data.sprint_plan.generated_at} />
              </span>
            </div>
            <div className="dispatch-plan-grid">
              <div className="dispatch-plan-col">
                <strong className="small">{t("Must land")} ({data.sprint_plan.must_land.length})</strong>
                {data.sprint_plan.must_land.length === 0 ? (
                  <span className="small muted">{t("None")}</span>
                ) : (
                  data.sprint_plan.must_land.map((it) => (
                    <div key={`land-${it.number}`} className="dispatch-plan-item">
                      <Link to={prPath(repo, it.number)} style={{ fontWeight: 550 }}>
                        PR #{it.number} {it.title}
                      </Link>
                      <span className="small muted">{it.reason}</span>
                      {it.next_step && <span className="small">→ {it.next_step}</span>}
                    </div>
                  ))
                )}
              </div>

              <div className="dispatch-plan-col">
                <strong className="small">{t("Must start")} ({data.sprint_plan.must_start.length})</strong>
                {data.sprint_plan.must_start.length === 0 ? (
                  <span className="small muted">{t("None")}</span>
                ) : (
                  data.sprint_plan.must_start.map((it, idx) => (
                    <div key={`start-${idx}`} className="dispatch-plan-item">
                      <strong>{it.title}</strong>
                      <span className="small muted">{it.reason}</span>
                      {it.suggested_owner && (
                        <span className="small">
                          {t("Suggested owner")}: @{it.suggested_owner}
                        </span>
                      )}
                    </div>
                  ))
                )}
              </div>

              <div className="dispatch-plan-col">
                <div className="row">
                  <strong className="small">{t("Rebalance")} ({data.sprint_plan.rebalance.length})</strong>
                  {data.can_assign && data.sprint_plan.rebalance.length > 0 && (
                    <button
                      type="button"
                      className="primary sm right"
                      disabled={assignAct.isPending}
                      onClick={applyAllRebalance}
                    >
                      {t("Apply all")}
                    </button>
                  )}
                </div>
                {data.sprint_plan.rebalance.length === 0 ? (
                  <span className="small muted">{t("None")}</span>
                ) : (
                  data.sprint_plan.rebalance.map((it, idx) => (
                    <div key={`reb-${idx}`} className="dispatch-plan-item">
                      <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                        <Link
                          to={it.kind === "pr" ? prPath(repo, it.number) : issuePath(repo, it.number)}
                          style={{ fontWeight: 550 }}
                        >
                          {it.kind === "pr" ? "PR" : "Issue"} #{it.number}
                        </Link>
                        <span className="small">→ @{it.to_login} ({it.role})</span>
                        {data.can_assign && (
                          <button
                            type="button"
                            className="ghost sm right"
                            disabled={assignAct.isPending}
                            onClick={() => dispatchOne(it.kind, it.number, it.to_login, it.role, it.reason)}
                          >
                            {t("Apply")}
                          </button>
                        )}
                      </div>
                      <span className="small muted">{it.reason}</span>
                    </div>
                  ))
                )}
              </div>

              <div className="dispatch-plan-col">
                <strong className="small">{t("Defer")} ({data.sprint_plan.defer.length})</strong>
                {data.sprint_plan.defer.length === 0 ? (
                  <span className="small muted">{t("None")}</span>
                ) : (
                  data.sprint_plan.defer.map((it) => (
                    <div key={`def-${it.number}`} className="dispatch-plan-item">
                      <Link to={prPath(repo, it.number)} style={{ fontWeight: 550 }}>
                        PR #{it.number}
                      </Link>
                      <span className="small muted">{it.reason}</span>
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        )}
        <ErrorBox error={planAct.error || assignAct.error} />
      </Section>

      {/* Assigned PRs Overview (shown FIRST, aligned with Home progress & sorting/filtering) */}
      <Section
        title={`${t("Assigned PRs")} (${filteredAssigned.length}${filteredAssigned.length !== assignedPrs.length ? ` / ${assignedPrs.length}` : ""})`}
        collapsible
        storageKey={`am.dispatch.assigned.${repo}`}
        aside={
          assignedPrs.length > 0 && (
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              <select
                className="dispatch-mini-select"
                value={assigneeFilter}
                aria-label={t("Filter by assignee")}
                onChange={(e) => setAssigneeFilter(e.target.value)}
              >
                <option value="">{t("All assignees")}</option>
                {assignedLoginOptions.map((login) => (
                  <option key={login} value={login}>
                    @{login}
                  </option>
                ))}
              </select>
              <select
                className="dispatch-mini-select"
                value={assignedSort}
                aria-label={t("Sort")}
                onChange={(e) => setAssignedSort(e.target.value as typeof assignedSort)}
              >
                <option value="priority">{t("Priority")}</option>
                <option value="ready">{t("Closest to ready")}</option>
                <option value="waiting">{t("Longest waiting")}</option>
                <option value="age">{t("Longest open")}</option>
                <option value="newest">{t("Newest first")}</option>
              </select>
              <button
                type="button"
                className={`chip-btn${overdueOnly ? " on" : ""}`}
                style={{ borderStyle: "solid", height: 26, fontSize: 12 }}
                onClick={() => setOverdueOnly((v) => !v)}
              >
                {t("Overdue only")}
              </button>
              <button
                type="button"
                className={`chip-btn${assignedView === "list" ? " on" : ""}`}
                style={{ borderStyle: "solid", height: 26, fontSize: 12 }}
                onClick={() => setAssignedView("list")}
              >
                {t("By PR")}
              </button>
              <button
                type="button"
                className={`chip-btn${assignedView === "person" ? " on" : ""}`}
                style={{ borderStyle: "solid", height: 26, fontSize: 12 }}
                onClick={() => setAssignedView("person")}
              >
                {t("By assignee")}
              </button>
            </div>
          )
        }
      >
        {filteredAssigned.length === 0 ? (
          <div className="small muted">
            {courtFilter || search || assigneeFilter || overdueOnly
              ? t("No assigned PRs match the current filter.")
              : t("No open PRs have assigned owners or reviewers yet.")}
          </div>
        ) : assignedView === "person" ? (
          <div className="dispatch-assigned-groups">
            {groupedByPerson.map((g) => {
              const wl = data.workloads.find((w) => w.login.toLowerCase() === g.login.toLowerCase());
              return (
                <div key={g.login} className="dispatch-person-group">
                  <div className="row" style={{ gap: 8, flexWrap: "wrap", marginBottom: 6 }}>
                    <strong>
                      <Person login={g.login} />
                    </strong>
                    {wl?.alias && <span className="small muted">({wl.alias})</span>}
                    <span className="pill">{g.items.length} PRs</span>
                    {wl && <span className={`ml-stage load-${wl.status}`}>{t(LOAD_STATUS_LABEL[wl.status])}</span>}
                  </div>
                  <div className="stack" style={{ gap: 6 }}>
                    {g.items.map(({ pr, role }) => {
                      const prRow = prByNum.get(pr.number);
                      return (
                        <div key={`${g.login}-${pr.number}-${role}`} className="row dispatch-person-pr-row" style={{ gap: 6, flexWrap: "wrap" }}>
                          <Tier tier={pr.tier} />
                          <Link to={prPath(repo, pr.number)} style={{ fontWeight: 520, color: "var(--text)" }}>
                            #{pr.number} {pr.title}
                          </Link>
                          <span className="pill">{role === "owner" ? t("Owner") : t("Reviewer")}</span>
                          <span className={`pill dispatch-court-pill court-${pr.court}`}>{t(COURT_LABEL[pr.court])}</span>
                          {prRow && <ProgressInline p={prRow.progress} />}
                          <ElapsedAge at={pr.created_at ?? prRow?.created_at} hours={pr.age_hours} />
                          {pr.overdue && <span className="ml-alert-chip bad">{Math.round(pr.waiting_hours)}h</span>}
                          <span className="spacer" />
                          {data.can_assign && (
                            <button
                              type="button"
                              className="ghost sm"
                              disabled={unassignPrAct.isPending}
                              title={t("Remove assignment")}
                              onClick={() =>
                                unassignPrAct.mutate(
                                  { number: pr.number, login: g.login, role },
                                  { onSuccess: () => toast({ title: `${t("Removed")} @${g.login}`, icon: "check" }) },
                                )
                              }
                            >
                              <Icon name="x" size={12} />
                            </button>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="list">
            {filteredAssigned.map((p) => {
              const showPicker = pickerPr === p.number;
              const prRow = prByNum.get(p.number);
              return (
                <div key={p.number} className="list-row pr-row dispatch-triage-row">
                  <Tier tier={p.tier} />
                  <div className="main stack" style={{ gap: 5 }}>
                    <Link to={prPath(repo, p.number)} className="t" style={{ color: "var(--text)" }}>
                      {p.title}
                    </Link>
                    <div className="meta home-pr-meta">
                      <span>#{p.number}</span>
                      <span>·</span>
                      <Person login={p.author} />
                      <span>·</span>
                      <ElapsedAge at={p.created_at ?? prRow?.created_at} hours={p.age_hours} />
                      <span>·</span>
                      <span>
                        {Math.round(p.waiting_hours)}h {t("waiting")}
                      </span>
                      {prRow ? (
                        <ProjectBadge pr={prRow} compact />
                      ) : p.mainline ? (
                        <ProjectBadge pr={{ mainline: p.mainline, classification: null }} compact />
                      ) : null}
                    </div>
                    <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                      {p.assignees.map((a) => (
                        <span key={`${a.login}-${a.role}`} className="pill dispatch-assignee-pill">
                          <Person login={a.login} />
                          <span className="muted">({a.role === "owner" ? t("Owner") : t("Reviewer")})</span>
                          {data.can_assign && (
                            <button
                              type="button"
                              className="dispatch-pill-x"
                              disabled={unassignPrAct.isPending}
                              aria-label={`${t("Remove")} @${a.login}`}
                              title={`${t("Remove")} @${a.login}`}
                              onClick={() =>
                                unassignPrAct.mutate(
                                  { number: p.number, login: a.login, role: a.role },
                                  { onSuccess: () => toast({ title: `${t("Removed")} @${a.login}`, icon: "check" }) },
                                )
                              }
                            >
                              ×
                            </button>
                          )}
                        </span>
                      ))}
                      {data.can_assign && (
                        <button
                          type="button"
                          className="ghost sm"
                          onClick={() => setPickerPr(showPicker ? null : p.number)}
                        >
                          <Icon name="plus" size={12} />
                          {showPicker ? t("Close") : t("Add / Reassign")}
                        </button>
                      )}
                      <button
                        type="button"
                        className="ghost sm"
                        onClick={() => askAgentAboutPr(p.number, p.title)}
                      >
                        <Icon name="sparkles" size={12} />
                        {t("Tell agent")}
                      </button>
                    </div>
                    {showPicker && data.can_assign && (
                      <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        {p.suggestions.slice(0, 2).map((s) => (
                          <button
                            key={s.login}
                            type="button"
                            className="chip-btn dispatch-rec-chip"
                            style={{ borderStyle: "solid" }}
                            disabled={assignAct.isPending}
                            title={s.reason}
                            onClick={() => {
                              dispatchOne("pr", p.number, s.login, "reviewer", s.reason);
                              setPickerPr(null);
                            }}
                          >
                            <Icon name="plus" size={11} />@{s.login}
                            <span className="muted">· {s.reason}</span>
                          </button>
                        ))}
                        <QuickAssignPicker
                          members={assignableMembers}
                          excludeLogins={[p.author, ...p.assignees.map((a) => a.login)]}
                          disabled={assignAct.isPending}
                          onPick={(login, role) => {
                            dispatchOne("pr", p.number, login, role, "");
                            setPickerPr(null);
                          }}
                        />
                      </div>
                    )}
                  </div>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap", flexShrink: 0, alignItems: "center" }}>
                    {prRow && <ProgressInline p={prRow.progress} />}
                    {prRow && (prRow.quality || prRow.quick_quality) && (
                      <Quality quality={prRow.quality} quick={prRow.quick_quality} head={prRow.head} compact />
                    )}
                    <span className={`pill dispatch-court-pill court-${p.court}`}>{t(COURT_LABEL[p.court])}</span>
                    {p.overdue && <span className="ml-alert-chip bad">{Math.round(p.waiting_hours)}h</span>}
                  </div>
                </div>
              );
            })}
          </div>
        )}
        <ErrorBox error={unassignPrAct.error} />
      </Section>

      {/* Unstaffed PRs Triage Queue (shown SECOND after Assigned PRs) */}
      <Section
        title={`${t("Unstaffed PRs needing triage")} (${filteredUnstaffed.length}${filteredUnstaffed.length !== data.unstaffed_prs.length ? ` / ${data.unstaffed_prs.length}` : ""})`}
        collapsible
        storageKey={`am.dispatch.unstaffed.${repo}`}
        aside={
          data.can_assign &&
          filteredUnstaffed.some((p) => p.suggestions.length > 0) && (
            <button
              type="button"
              className="primary sm"
              disabled={assignAct.isPending}
              onClick={assignAllUnstaffed}
            >
              <Icon name="check" size={14} />
              {t("Assign all by recommendation")}
            </button>
          )
        }
      >
        {filteredUnstaffed.length === 0 ? (
          <div className="small muted">
            {courtFilter || search
              ? t("No unstaffed PRs match the current filter.")
              : t("Every non-draft open PR already has an owner or reviewer.")}
          </div>
        ) : (
          <div className="list">
            {filteredUnstaffed.map((p) => {
              const prRow = prByNum.get(p.number);
              return (
                <div key={p.number} className="list-row pr-row dispatch-triage-row">
                  <Tier tier={p.tier} />
                  <div className="main stack" style={{ gap: 5 }}>
                    <Link to={prPath(repo, p.number)} className="t" style={{ color: "var(--text)" }}>
                      {p.title}
                    </Link>
                    <div className="meta home-pr-meta">
                      <span>#{p.number}</span>
                      <span>·</span>
                      <Person login={p.author} />
                      <span>·</span>
                      <ElapsedAge at={p.created_at ?? prRow?.created_at} hours={p.age_hours} />
                      <span>·</span>
                      <span>
                        {Math.round(p.waiting_hours)}h {t("waiting")}
                      </span>
                      {prRow ? (
                        <ProjectBadge pr={prRow} compact />
                      ) : p.mainline ? (
                        <ProjectBadge pr={{ mainline: p.mainline, classification: null }} compact />
                      ) : null}
                    </div>
                    <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                      {p.suggestions.length > 0 && (
                        <>
                          <span className="small muted">{t("Recommended")}:</span>
                          {p.suggestions.map((s) => (
                            <button
                              key={s.login}
                              type="button"
                              className="chip-btn dispatch-rec-chip"
                              style={{ borderStyle: "solid" }}
                              disabled={assignAct.isPending || !data.can_assign}
                              title={s.reason}
                              onClick={() => dispatchOne("pr", p.number, s.login, "reviewer", s.reason)}
                            >
                              <Icon name="plus" size={11} />
                              @{s.login}
                              {s.alias && <span className="muted">({s.alias})</span>}
                              <span className="muted">· {s.reason}</span>
                            </button>
                          ))}
                        </>
                      )}
                      {data.can_assign && (
                        <QuickAssignPicker
                          members={assignableMembers}
                          excludeLogins={[p.author]}
                          disabled={assignAct.isPending}
                          onPick={(login, role) => dispatchOne("pr", p.number, login, role, "")}
                        />
                      )}
                      <button
                        type="button"
                        className="ghost sm"
                        onClick={() => askAgentAboutPr(p.number, p.title)}
                        title={t("Ask agent to assign, reassign, or schedule CI for this PR")}
                      >
                        <Icon name="sparkles" size={12} />
                        {t("Tell agent")}
                      </button>
                    </div>
                  </div>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap", flexShrink: 0, alignItems: "center" }}>
                    {prRow && <ProgressInline p={prRow.progress} />}
                    {prRow && (prRow.quality || prRow.quick_quality) && (
                      <Quality quality={prRow.quality} quick={prRow.quick_quality} head={prRow.head} compact />
                    )}
                    <span className={`pill dispatch-court-pill court-${p.court}`}>{t(COURT_LABEL[p.court])}</span>
                    {p.overdue && <span className="ml-alert-chip bad">{Math.round(p.waiting_hours)}h</span>}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </Section>

      {/* Team Capacity & OOO Roster */}
      <Section
        title={`${t("Team capacity & workload")} (${visibleWorkloads.length})`}
        collapsible
        storageKey={`am.dispatch.roster.${repo}`}
        aside={
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            {excludedCount > 0 && (
              <button
                type="button"
                className="ghost sm"
                onClick={() => setShowExcluded((v) => !v)}
              >
                {showExcluded ? t("Hide excluded") : `${t("Show excluded")} (${excludedCount})`}
              </button>
            )}
            {data.can_configure && data.feishu_configured && data.digest_config.chat_id && (
              <button
                type="button"
                className="ghost sm"
                disabled={syncMembersAct.isPending}
                onClick={() =>
                  syncMembersAct.mutate(data.digest_config.chat_id, {
                    onSuccess: (res) =>
                      toast({
                        title:
                          res.matched.length > 0
                            ? `${t("Synced Feishu IDs")}: ${res.matched.map((m) => `@${m.login}`).join(", ")}`
                            : t("No new Feishu members matched"),
                        body: `${t("Already linked")}: ${res.already_bound} · ${t("Unmatched")}: ${res.unmatched.length}`,
                        icon: res.matched.length > 0 ? "check" : "alert",
                      }),
                  })
                }
              >
                <Icon name="refresh" size={13} />
                {syncMembersAct.isPending ? t("Syncing…") : t("Sync Feishu group IDs")}
              </button>
            )}
            {data.feishu_configured && hasFeishuContacts && (
              <button
                type="button"
                className="sm"
                disabled={feedbackAct.isPending}
                onClick={() => notifyMembers()}
              >
                <Icon name="send" size={13} />
                {feedbackAct.isPending ? t("Sending…") : t("Notify members on Feishu")}
              </button>
            )}
          </div>
        }
      >
        {editingMember && (
          <MemberCapacityEditor
            member={editingMember}
            saving={saveMember.isPending}
            onSave={(vals) =>
              saveMember.mutate(vals, {
                onSuccess: () => {
                  setEditingMember(null);
                  toast({ title: `${t("Capacity updated for")} @${vals.login}`, icon: "check" });
                },
              })
            }
            onCancel={() => setEditingMember(null)}
          />
        )}
        {visibleWorkloads.length === 0 ? (
          <div className="small muted">
            {t("No team members found yet. Add members to the repository's People record or assign PRs to track workload.")}
          </div>
        ) : (
          <div className="dispatch-roster-grid">
            {visibleWorkloads.map((w) => {
              const loadPct = Math.min(100, Math.round(w.load_ratio * 100));
              const isExcluded = Boolean(w.exclude_from_review || w.status === "excluded");
              return (
                <div key={w.login} className={`dispatch-member-card status-${w.status}`}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <strong>
                      <Person login={w.login} />
                    </strong>
                    {w.alias && <span className="small muted">({w.alias})</span>}
                    <span className={`ml-stage load-${w.status} right`}>{t(LOAD_STATUS_LABEL[w.status])}</span>
                  </div>
                  <div className="ml-progress-track">
                    <div className={`ml-progress-fill load-bar-${w.status}`} style={{ width: `${loadPct}%` }} />
                  </div>
                  <div className="row small muted" style={{ gap: 10, flexWrap: "wrap" }}>
                    <span>
                      {t("Reviews")}: {w.active_reviews}/{w.weekly_review_cap}
                    </span>
                    <span>
                      {t("Owned PRs")}: {w.owned_prs}/{w.weekly_owner_cap}
                    </span>
                    {w.owned_issues > 0 && (
                      <span>
                        {t("Issues")}: {w.owned_issues}
                      </span>
                    )}
                  </div>
                  {isExcluded && (
                    <div className="small muted">
                      {t("Excluded from PR review recommendations")}
                      {w.exclude_reason ? ` · ${w.exclude_reason}` : ""}
                    </div>
                  )}
                  {w.is_ooo && (
                    <div className="small" style={{ color: "var(--warn)" }}>
                      {t("OOO until")} {w.ooo_until}
                      {w.ooo_note ? ` · ${w.ooo_note}` : ""}
                    </div>
                  )}
                  {(w.areas.length > 0 || w.focus_areas.length > 0) && (
                    <div className="row" style={{ gap: 4, flexWrap: "wrap" }}>
                      {[...w.areas, ...w.focus_areas].slice(0, 4).map((a) => (
                        <span key={a} className="pill">
                          {a}
                        </span>
                      ))}
                    </div>
                  )}
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    {w.feishu_open_id && (
                      <>
                        <span className="small muted" title={w.feishu_open_id}>
                          Feishu ✓
                        </span>
                        {data.feishu_configured && (
                          <button
                            type="button"
                            className="ghost sm"
                            disabled={feedbackAct.isPending}
                            title={t("Send personal progress & review reminders to this member on Feishu")}
                            onClick={() => notifyMembers([w.login])}
                          >
                            <Icon name="send" size={12} />
                            {t("DM progress")}
                          </button>
                        )}
                      </>
                    )}
                    {data.can_configure && (
                      <button
                        type="button"
                        className="ghost sm"
                        disabled={saveMember.isPending}
                        onClick={() => toggleExclude(w)}
                      >
                        {isExcluded ? t("Allow review") : t("Exclude review")}
                      </button>
                    )}
                    <button
                      type="button"
                      className="ghost sm right"
                      onClick={() => setEditingMember(w)}
                    >
                      <Icon name="pencil" size={12} />
                      {t("Capacity / OOO")}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
        <ErrorBox error={saveMember.error || feedbackAct.error || syncMembersAct.error} />
      </Section>

      {/* Unowned P0/P1 Issues Queue */}
      {data.unowned_issues.length > 0 && (
        <Section
          title={`${t("Unowned P0/P1 & tracking issues")} (${data.unowned_issues.length})`}
          collapsible
          storageKey={`am.dispatch.issues.${repo}`}
        >
          <div className="list">
            {data.unowned_issues.map((iss) => (
              <div key={iss.number} className="list-row dispatch-triage-row">
                <Tier tier={iss.tier} />
                <div className="stack tax-grow" style={{ gap: 4 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <Link to={issuePath(repo, iss.number)} style={{ fontWeight: 550 }}>
                      #{iss.number} {iss.title}
                    </Link>
                    <span className="pill">{iss.category}</span>
                  </div>
                  {iss.suggestions.length > 0 && (
                    <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                      <span className="small muted">{t("Assign owner")}:</span>
                      {iss.suggestions.map((s) => (
                        <button
                          key={s.login}
                          type="button"
                          className="chip-btn"
                          style={{ borderStyle: "solid", height: 26 }}
                          disabled={assignAct.isPending}
                          onClick={() => dispatchOne("issue", iss.number, s.login, "owner", s.reason)}
                        >
                          <Icon name="plus" size={11} />@{s.login}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
        </Section>
      )}
      {/* SLA Radar & Feishu Group Digest Push */}
      <RadarDigestTab repo={repo} onOpenFeishuGuide={onOpenFeishuGuide} />
    </div>
  );
}

function QuickAssignPicker({
  members,
  excludeLogins,
  disabled,
  onPick,
}: {
  members: MemberWorkload[];
  excludeLogins: string[];
  disabled: boolean;
  onPick: (login: string, role: "reviewer" | "owner") => void;
}) {
  const t = useT();
  const [selected, setSelected] = useState("");
  const [custom, setCustom] = useState("");
  const [role, setRole] = useState<"reviewer" | "owner">("reviewer");
  const excluded = new Set(excludeLogins.map((x) => x.toLowerCase()));
  const options = members.filter((m) => !excluded.has(m.login.toLowerCase()));
  const targetLogin = (selected === "__custom__" ? custom : selected).trim().replace(/^@/, "");

  return (
    <span className="dispatch-inline-picker">
      <select
        className="dispatch-mini-select"
        value={selected}
        disabled={disabled}
        aria-label={t("Choose member")}
        onChange={(e) => setSelected(e.target.value)}
      >
        <option value="">{t("Other member…")}</option>
        {options.map((m) => (
          <option key={m.login} value={m.login}>
            @{m.login}
            {m.alias ? ` (${m.alias})` : ""} · {m.active_reviews}/{m.weekly_review_cap}
            {m.is_ooo ? ` [${t("OOO")}]` : ""}
          </option>
        ))}
        <option value="__custom__">{t("Type GitHub login…")}</option>
      </select>
      {selected === "__custom__" && (
        <input
          className="dispatch-mini-input"
          value={custom}
          disabled={disabled}
          placeholder="@github_login"
          onChange={(e) => setCustom(e.target.value)}
        />
      )}
      {selected && (
        <>
          <select
            className="dispatch-mini-select"
            value={role}
            disabled={disabled}
            aria-label={t("Role")}
            onChange={(e) => setRole(e.target.value as "reviewer" | "owner")}
          >
            <option value="reviewer">{t("Reviewer")}</option>
            <option value="owner">{t("Owner")}</option>
          </select>
          <button
            type="button"
            className="primary sm"
            disabled={disabled || !targetLogin}
            onClick={() => {
              if (!targetLogin) return;
              onPick(targetLogin, role);
              setSelected("");
              setCustom("");
            }}
          >
            {t("Assign")}
          </button>
        </>
      )}
    </span>
  );
}

function MemberCapacityEditor({
  member,
  saving,
  onSave,
  onCancel,
}: {
  member: MemberWorkload;
  saving: boolean;
  onSave: (vals: {
    login: string;
    weekly_review_cap: number;
    weekly_owner_cap: number;
    ooo_until: string | null;
    ooo_note: string;
    focus_areas: string[];
    feishu_open_id: string;
    exclude_from_review: boolean;
    exclude_reason: string;
  }) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const [revCap, setRevCap] = useState(member.weekly_review_cap);
  const [ownCap, setOwnCap] = useState(member.weekly_owner_cap);
  const [oooUntil, setOooUntil] = useState(member.ooo_until ?? "");
  const [oooNote, setOooNote] = useState(member.ooo_note);
  const [focus, setFocus] = useState(member.focus_areas.join(", "));
  const [feishuId, setFeishuId] = useState(member.feishu_open_id);
  const [excludeReview, setExcludeReview] = useState(Boolean(member.exclude_from_review));
  const [excludeReason, setExcludeReason] = useState(member.exclude_reason ?? "");

  return (
    <div className="tax-cat-editor" style={{ marginBottom: 12 }}>
      <strong className="small">
        {t("Edit capacity & OOO")}: @{member.login}
      </strong>
      <div className="ml-editor-grid">
        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("Weekly review cap")}</span>
          <input type="number" min={0} max={50} value={revCap} onChange={(e) => setRevCap(Number(e.target.value))} />
        </label>
        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("Weekly owner cap")}</span>
          <input type="number" min={0} max={50} value={ownCap} onChange={(e) => setOwnCap(Number(e.target.value))} />
        </label>
        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("OOO until (YYYY-MM-DD)")}</span>
          <input value={oooUntil} onChange={(e) => setOooUntil(e.target.value)} placeholder="2026-05-01" />
        </label>
        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("Feishu email or open_id (for DM reminders)")}</span>
          <input value={feishuId} onChange={(e) => setFeishuId(e.target.value)} placeholder="alice@company.com / ou_..." />
        </label>
      </div>
      <div className="ml-editor-grid">
        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("Focus areas (comma-separated)")}</span>
          <input value={focus} onChange={(e) => setFocus(e.target.value)} placeholder="envs, reward, real-robot" />
        </label>
        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("OOO note")}</span>
          <input value={oooNote} onChange={(e) => setOooNote(e.target.value)} placeholder={t("Conference / vacation")} />
        </label>
      </div>
      <div className="ml-editor-grid">
        <label className="row small" style={{ gap: 6 }}>
          <input
            type="checkbox"
            checked={excludeReview}
            onChange={(e) => setExcludeReview(e.target.checked)}
          />
          {t("Exclude from PR review recommendations")}
        </label>
        {excludeReview && (
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Exclusion reason (optional)")}</span>
            <input
              value={excludeReason}
              onChange={(e) => setExcludeReason(e.target.value)}
              placeholder={t("e.g. Bot / PM / Non-reviewer")}
            />
          </label>
        )}
      </div>
      <div className="row" style={{ gap: 8 }}>
        <button
          type="button"
          className="primary sm"
          disabled={saving}
          onClick={() =>
            onSave({
              login: member.login,
              weekly_review_cap: revCap,
              weekly_owner_cap: ownCap,
              ooo_until: oooUntil.trim() || null,
              ooo_note: oooNote.trim(),
              focus_areas: focus
                .split(",")
                .map((x) => x.trim())
                .filter(Boolean),
              feishu_open_id: feishuId.trim(),
              exclude_from_review: excludeReview,
              exclude_reason: excludeReason.trim(),
            })
          }
        >
          {saving ? t("Saving…") : t("Save")}
        </button>
        <button type="button" className="ghost sm" onClick={onCancel}>
          {t("Cancel")}
        </button>
      </div>
    </div>
  );
}

// ---- Roadmap Tab: SLA Radar & Feishu Digest ----------------------------------------------------

export function RadarDigestTab({
  repo,
  onOpenFeishuGuide,
}: {
  repo: string;
  onOpenFeishuGuide?: (mode: "app" | "webhook") => void;
}) {
  const t = useT();
  const toast = useToast();
  const q = useRepoDispatch(repo);
  const [cfg, setCfg] = useState<DigestConfig>({
    enabled: false,
    chat_id: "",
    cadence: "daily",
    alert_on_sla: false,
    dm_reminders: true,
    language: "zh",
    reply_language: "auto",
    last_sent_at: null,
  });
  const [syncedCfg, setSyncedCfg] = useState(false);

  useEffect(() => {
    if (q.data?.digest_config && !syncedCfg) {
      setCfg({
        ...q.data.digest_config,
        dm_reminders: q.data.digest_config.dm_reminders ?? true,
        language: q.data.digest_config.language ?? "zh",
        reply_language: q.data.digest_config.reply_language ?? "auto",
      });
      setSyncedCfg(true);
    }
  }, [q.data?.digest_config, syncedCfg]);

  const saveCfg = useAct(
    (payload: {
      enabled: boolean;
      chat_id: string;
      cadence: "daily" | "weekly";
      alert_on_sla: boolean;
      dm_reminders: boolean;
      language: "zh" | "en";
      reply_language: "auto" | "zh" | "en";
    }) => api.put(`/api/repos/${repo}/dispatch/digest-config`, payload),
    [["dispatch", repo]],
  );

  const sendCard = useAct(
    (payload: { kind: "digest" | "sla"; chat_id?: string | null }) =>
      api.post<{ sent: boolean; dms_sent?: number; items_count: number; detail?: string }>(
        `/api/repos/${repo}/dispatch/send-digest`,
        payload,
      ),
    [["dispatch", repo]],
  );

  const assignAct = useAct(
    (payload: { items: { kind: "pr" | "issue"; number: number; login: string; role: "owner" | "reviewer" }[]; notify_feishu: boolean }) =>
      api.post(`/api/repos/${repo}/dispatch/assign`, payload),
    [["dispatch", repo], ["prs"], ["issues"]],
  );

  if (q.isLoading) {
    return (
      <div className="card">
        <Skeleton rows={6} />
      </div>
    );
  }
  if (q.error) return <ErrorBox error={q.error} />;
  const data = q.data;
  if (!data) return null;

  return (
    <div className="stack" style={{ gap: 16 }}>
      {/* SLA & Bottleneck Radar */}
      <Section
        title={`${t("SLA & bottleneck radar")} (${data.sla_alerts.length})`}
        collapsible
        storageKey={`am.dispatch.radar.${repo}`}
        aside={
          data.feishu_configured &&
          data.sla_alerts.length > 0 && (
            <button
              type="button"
              className="sm"
              disabled={sendCard.isPending}
              onClick={() =>
                sendCard.mutate(
                  { kind: "sla", chat_id: cfg.chat_id || null },
                  {
                    onSuccess: (res) =>
                      toast({
                        title: res.sent ? t("SLA alerts pushed to Feishu") : t("Feishu card not sent"),
                        icon: res.sent ? "check" : "alert",
                      }),
                  },
                )
              }
            >
              <Icon name="send" size={13} />
              {t("Push SLA alerts to Feishu")}
            </button>
          )
        }
      >
        {data.sla_alerts.length === 0 ? (
          <Empty icon="check">{t("No SLA breaches or critical bottlenecks right now.")}</Empty>
        ) : (
          <div className="list">
            {data.sla_alerts.map((al, idx) => (
              <div key={`${al.kind}-${al.number ?? idx}`} className="list-row">
                <span className={`ml-alert-chip ${al.severity === "critical" ? "bad" : "warn"}`}>
                  {al.severity === "critical" ? t("Critical") : t("Warn")}
                </span>
                <div className="stack tax-grow" style={{ gap: 3 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    {al.number ? (
                      <Link
                        to={al.item_type === "issue" ? issuePath(repo, al.number) : prPath(repo, al.number)}
                        style={{ fontWeight: 550 }}
                      >
                        {al.item_type === "issue" ? "Issue" : "PR"} #{al.number} {al.title}
                      </Link>
                    ) : (
                      <strong>{al.title}</strong>
                    )}
                    {al.mainline_title && <span className="pill">{al.mainline_title}</span>}
                  </div>
                  <span className="small muted">{al.summary}</span>
                </div>
                {al.recommended_assignee && al.number && data.can_assign && (
                  <button
                    type="button"
                    className="sm"
                    disabled={assignAct.isPending}
                    onClick={() =>
                      assignAct.mutate(
                        {
                          items: [
                            {
                              kind: al.item_type,
                              number: al.number!,
                              login: al.recommended_assignee!,
                              role: al.item_type === "issue" ? "owner" : "reviewer",
                            },
                          ],
                          notify_feishu: data.feishu_configured,
                        },
                        {
                          onSuccess: () =>
                            toast({
                              title: `${t("Assigned")} @${al.recommended_assignee}`,
                              icon: "check",
                            }),
                        },
                      )
                    }
                  >
                    {t("Assign")} @{al.recommended_assignee}
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </Section>

      {/* Feishu Digest & Push Center */}
      <Section
        title={t("Feishu digest & alert push")}
        tour="feishu-digest"
        collapsible
        storageKey={`am.dispatch.digest.${repo}`}
        aside={
          data.feishu_configured && (
            <button
              type="button"
              className="primary sm"
              disabled={sendCard.isPending}
              onClick={() =>
                sendCard.mutate(
                  { kind: "digest", chat_id: cfg.chat_id || null },
                  {
                    onSuccess: (res) =>
                      toast({
                        title:
                          res.sent || (res.dms_sent ?? 0) > 0
                            ? `${t("Digest card sent to Feishu")}${res.dms_sent ? ` · ${t("Personal DMs")}: ${res.dms_sent}` : ""}`
                            : t("Feishu webhook/chat_id not configured"),
                        icon: res.sent || (res.dms_sent ?? 0) > 0 ? "check" : "alert",
                      }),
                  },
                )
              }
            >
              <Icon name="send" size={14} />
              {sendCard.isPending ? t("Sending…") : t("Send digest to Feishu now")}
            </button>
          )
        }
      >
        <div className="stack" style={{ gap: 12 }}>
          {!data.feishu_configured && (
            <div className="feishu-gotcha-box" role="status">
              <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                <Icon name="alert" size={15} />
                <span className="small tax-grow">
                  {t("Configure a Feishu group Custom Bot Webhook in 1 minute, or connect a Feishu app to push digest cards.")}
                </span>
                <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                  {onOpenFeishuGuide && (
                    <button
                      type="button"
                      className="primary sm"
                      onClick={() => onOpenFeishuGuide("webhook")}
                    >
                      <Icon name="compass" size={13} />
                      {t("Open Feishu setup guide")}
                    </button>
                  )}
                  <Link to="/settings?tab=system" className="btn ghost sm">
                    {t("Configure Feishu")} →
                  </Link>
                </div>
              </div>
            </div>
          )}

          <div className="row" style={{ gap: 16, flexWrap: "wrap" }}>
            <label className="row small" style={{ gap: 6 }}>
              <input
                type="checkbox"
                checked={cfg.enabled}
                disabled={!data.can_configure}
                onChange={(e) => setCfg({ ...cfg, enabled: e.target.checked })}
              />
              {t("Enable scheduled Feishu digest")}
            </label>
            <label className="row small" style={{ gap: 6 }}>
              <input
                type="checkbox"
                checked={cfg.dm_reminders ?? true}
                disabled={!data.can_configure}
                onChange={(e) => setCfg({ ...cfg, dm_reminders: e.target.checked })}
              />
              {t("Also DM personal review reminders & suggestions")}
            </label>
          </div>

          <div className="dispatch-digest-grid">
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">{t("Cadence")}</span>
              <select
                value={cfg.cadence}
                disabled={!data.can_configure}
                onChange={(e) => setCfg({ ...cfg, cadence: e.target.value as "daily" | "weekly" })}
              >
                <option value="daily">{t("Daily")}</option>
                <option value="weekly">{t("Weekly (Monday)")}</option>
              </select>
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">{t("Feishu group chat_id (optional)")}</span>
              <input
                value={cfg.chat_id}
                disabled={!data.can_configure}
                onChange={(e) => setCfg({ ...cfg, chat_id: e.target.value })}
                placeholder="oc_... (default: Webhook)"
              />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">{t("Digest & Feishu language")}</span>
              <select
                value={cfg.language ?? "zh"}
                disabled={!data.can_configure}
                onChange={(e) => setCfg({ ...cfg, language: e.target.value as "zh" | "en" })}
              >
                <option value="zh">中文 (Chinese)</option>
                <option value="en">English</option>
              </select>
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">{t("Bot reply language")}</span>
              <select
                value={cfg.reply_language ?? "auto"}
                disabled={!data.can_configure}
                onChange={(e) => setCfg({ ...cfg, reply_language: e.target.value as "auto" | "zh" | "en" })}
              >
                <option value="auto">{t("Match user language (auto)")}</option>
                <option value="zh">中文 (Chinese)</option>
                <option value="en">English</option>
              </select>
            </label>
          </div>

          <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
            {data.can_configure && (
              <button
                type="button"
                className="sm"
                disabled={saveCfg.isPending}
                onClick={() =>
                  saveCfg.mutate(
                    {
                      enabled: cfg.enabled,
                      chat_id: cfg.chat_id,
                      cadence: cfg.cadence,
                      alert_on_sla: cfg.alert_on_sla,
                      dm_reminders: cfg.dm_reminders ?? true,
                      language: cfg.language ?? "zh",
                      reply_language: cfg.reply_language ?? "auto",
                    },
                    { onSuccess: () => toast({ title: t("Digest settings saved"), icon: "check" }) },
                  )
                }
              >
                {saveCfg.isPending ? t("Saving…") : t("Save digest settings")}
              </button>
            )}
            {data.digest_config.last_sent_at && (
              <span className="small muted">
                {t("Last sent")} <When at={data.digest_config.last_sent_at} />
              </span>
            )}
          </div>

          <div className="dispatch-digest-preview">
            <div className="small muted" style={{ marginBottom: 6 }}>
              {t("Live digest preview")}
            </div>
            <Markdown className="md" text={data.digest_preview} />
          </div>

          <ErrorBox error={saveCfg.error || sendCard.error || assignAct.error} />
        </div>
      </Section>
    </div>
  );
}
