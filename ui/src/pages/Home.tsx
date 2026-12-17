// Home: the control center, in one column. A status line; for newcomers, the steps to
// get going; what agents are doing for the user right now; the PRs to review with one
// click (and when reviews run on their own); and every decision waiting on the user,
// answerable in place.

import { useQuery } from "@tanstack/react-query";
import { useMemo, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { addressedTo, api, type Me, type ServiceView } from "../api";
import { BranchCiAlertBanner } from "../branchCi";
import { CaughtUp, ErrorBox, prPath, Status, Tier, timeOf, useAct, When } from "../components";
import { useMemoryChanges, useProposals, usePrs, useQuestions, useRepos, useService } from "../data";
import { useT } from "../i18n";
import { RepoTabs, useRepoScope } from "../repoScope";
import { Icon } from "../icons";
import { Markdown } from "../markdown";
import { canFixServicePrCi, describeServicePrMerge } from "../prActions";
import { ProposalCard, ServiceFixCiButton, ServiceMergeBaseButton, ThreadReplyBatchCard } from "../proposal";
import { groupThreadReplyProposals } from "../proposalThread";
import { Skeleton, useRememberedView, useTab } from "../ui";
import { ACTIVE, useWork } from "../jobs";
import { AgentWork, GettingStarted, ReviewCard } from "./homeParts";
import { HomeProjectPulse } from "../mainlines";
import { ToursCard } from "../tour";
import { ChangeCard } from "./Memory";
import { QuestionCard } from "./Questions";

const NEEDS_REVIEW = new Set(["NEW_REVIEW", "FOLLOWUP_REVIEW", "APPROVED_NEW_COMMITS"]);

type Kind = "ci_failed" | "question" | "proposal" | "memory" | "update";

interface ScheduledFailure {
  repo: string;
  number: number;
  title: string;
  url: string;
  detail: string;
  failed_jobs: string[];
  causes: string[];
  since: string | null;
  scheduled_by: string;
  conflict: boolean;
}

interface FeedItem {
  id: string;
  kind: Kind;
  at: string | null;
  node: ReactNode;
  mine?: boolean;
}

const KIND_LABEL: Record<Kind, string> = {
  ci_failed: "Scheduled CI failed",
  question: "Agent question",
  proposal: "Approval",
  memory: "Memory change",
  update: "Service update",
};

function greeting(): string {
  const h = new Date().getHours();
  return h < 5 ? "Good evening" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
}

export default function HomePage({ me }: { me: Me }) {
  const t = useT();
  const prs = usePrs();
  const questions = useQuestions("pending");
  const proposals = useProposals();
  const memory = useMemoryChanges();
  const repos = useRepos();
  const service = useService();
  const myFailures = useQuery({
    queryKey: ["merge-schedule", "my-failures"],
    queryFn: () => api.get<{ failures: ScheduledFailure[] }>("/api/merge-schedule/my-failures"),
    refetchInterval: 30_000,
  });

  // One repository at a time: priorities come from each repository's own rubric, so
  // PRs, counts, and tiers are never mixed across repositories.
  const repoRows = repos.data ?? [];
  const names = (repos.data ? repoRows.map((r) => r.repo) : (me.repos ?? [])).slice().sort((a, b) => a.localeCompare(b));
  const [scope, setScope] = useRepoScope(names);
  const viewParams = useRememberedView("home", scope);
  const [, setSearchParams] = useSearchParams();
  const activeCategory = viewParams.get("rcat") || null;
  const activeTopic = viewParams.get("rtopic") || null;
  const activeMainline = viewParams.get("rmain") || null;
  const setHomeFilter = (changes: { rcat?: string | null; rtopic?: string | null; rmain?: string | null }) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        for (const [k, v] of Object.entries(changes)) {
          if (!v) next.delete(k);
          else next.set(k, v);
        }
        return next;
      },
      { replace: true },
    );
  const inScope = (repo: string | null | undefined) => !scope || !repo || repo === scope;
  const allRows = prs.data ?? [];
  const rows = allRows.filter((p) => !scope || p.repo === scope);
  const needs = rows.filter((p) => NEEDS_REVIEW.has(p.review_state));
  const byTier = (tier: string) => rows.filter((p) => p.tier === tier).length;
  const repoQuery = scope ? `&repo=${encodeURIComponent(scope)}` : "";
  const sv = service.data;
  const updates = serviceUpdates(sv);
  const work = useWork(false);

  const items = useMemo<FeedItem[]>(() => {
    const out: FeedItem[] = [];
    for (const f of (myFailures.data?.failures ?? []).filter((x) => inScope(x.repo))) {
      out.push({ id: `ci_failed:${f.repo}#${f.number}`, kind: "ci_failed", at: f.since, node: <ScheduledFailureCard item={f} />, mine: true });
    }
    for (const q of (questions.data ?? []).filter((x) => inScope(x.repo) && addressedTo(x, me.login))) out.push({ id: q.id, kind: "question", at: q.created_at, node: <QuestionCard question={q} compact />, mine: q.asked_for === me.login });
    for (const entry of groupThreadReplyProposals(
      (proposals.data ?? []).filter((x) => inScope(x.repo) && (x.waits_on_me ?? x.can_decide !== false)),
    )) {
      if (entry.kind === "thread_reply_batch") {
        const latestAt = entry.proposals.reduce<string | null>(
          (best, p) => (!best || (timeOf(p.created_at) ?? 0) > (timeOf(best) ?? 0) ? p.created_at : best),
          null,
        );
        out.push({
          id: entry.key,
          kind: "proposal",
          at: latestAt ?? entry.proposals[0]?.created_at ?? null,
          node: <ThreadReplyBatchCard proposals={entry.proposals} repo={entry.repo} number={entry.number} />,
        });
      } else {
        const p = entry.proposal;
        out.push({ id: p.id, kind: "proposal", at: p.created_at, node: <ProposalCard proposal={p} compact /> });
      }
    }
    for (const c of (memory.data ?? []).filter((x) => !scope || !x.repos.length || x.repos.includes(scope))) out.push({ id: c.id, kind: "memory", at: c.created_at, node: <ChangeCard change={c} compact /> });
    for (const u of updates) out.push(u);
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [myFailures.data, questions.data, proposals.data, memory.data, updates, me.login, scope]);

  const counts: Record<Kind, number> = { ci_failed: 0, question: 0, proposal: 0, memory: 0, update: 0 };
  for (const i of items) counts[i.kind] += 1;
  const tabs = [
    { id: "all", label: t("All"), count: items.length },
    ...(counts.ci_failed ? [{ id: "ci_failed", label: t("CI failures"), count: counts.ci_failed }] : []),
    { id: "question", label: t("Questions"), count: counts.question },
    { id: "proposal", label: t("Approvals"), count: counts.proposal },
    { id: "memory", label: t("Memory"), count: counts.memory },
    { id: "update", label: t("Updates"), count: counts.update },
  ];
  const [show, setShow] = useTab(tabs, "show", viewParams);
  const [order, setOrder] = useTab(
    [
      { id: "new", label: t("Newest first") },
      { id: "old", label: t("Oldest first") },
    ],
    "order",
    viewParams,
  );
  // Questions block a running agent, so they lead; then by time.
  const feed = items
    .filter((i) => show === "all" || i.kind === show)
    .sort((a, b) => {
      if (!!a.mine !== !!b.mine) return a.mine ? -1 : 1;
      if ((a.kind === "question") !== (b.kind === "question")) return a.kind === "question" ? -1 : 1;
      const d = (timeOf(b.at) ?? 0) - (timeOf(a.at) ?? 0);
      return order === "old" ? -d : d;
    });
  const loadingFeed = questions.isLoading || proposals.isLoading || memory.isLoading;
  const first = (me.name || me.login).split(" ")[0];

  // A repository's scoring jobs count as one: they run as a batch.
  const active = (work.data ?? []).filter((j) => ACTIVE.has(j.status));
  const running = active.filter((j) => j.playbook !== "evaluate").length + new Set(active.filter((j) => j.playbook === "evaluate").map((j) => j.repo)).size;
  const p0 = byTier("P0");
  const p1 = byTier("P1");
  return (
    <div className="home">
      <div className="hero">
        <div className="titles">
          <h1>
            {t(greeting())}, {first}
          </h1>
          <p className="status-line">
            <a href="#decisions">
              <Icon name="inbox" size={14} />
              {items.length ? `${items.length} ${t(items.length === 1 ? "decision waits for you" : "decisions wait for you")}` : t("Nothing waits for your decision.")}
            </a>
            <Link to={`/prs?tab=review${repoQuery}`}>
              <Icon name="pr" size={14} />
              {prs.isLoading ? "…" : needs.length} {t("PRs need review")}
            </Link>
            {p0 > 0 && (
              <Link to={`/prs?f.tier=P0${repoQuery}`} title={t("Open PRs at P0")}>
                <Tier tier="P0" /> {p0}
              </Link>
            )}
            {p1 > 0 && (
              <Link to={`/prs?f.tier=P1${repoQuery}`} title={t("Open PRs at P1")}>
                <Tier tier="P1" /> {p1}
              </Link>
            )}
            {running > 0 && (
              <a href="#work">
                <span className="pulse" /> {running} {t(running === 1 ? "agent working" : "agents working")}
              </a>
            )}
            <Link to="/service">
              <Icon name={me.paused ? "pause" : "server"} size={14} />
              {me.paused ? t("Paused") : t("Running")}
              {sv?.status?.pending.length ? ` · ${sv.status.pending.length} ${t("updates to deploy")}` : ""}
            </Link>
          </p>
        </div>
        <Link to="/guide/home" className="guide-link" title={t("How this page works")} aria-label={t("How this page works")}>
          <Icon name="compass" size={15} />
          <span className="hide-narrow">{t("Guide")}</span>
        </Link>
      </div>

      <RepoTabs names={names} scope={scope} onPick={setScope} count={(repo) => allRows.filter((p) => p.repo === repo && NEEDS_REVIEW.has(p.review_state)).length} />
      <BranchCiAlertBanner repo={scope} />
      {!repos.isLoading && (repoRows.length === 0 || repoRows.some((r) => !r.active)) ? (
        <GettingStarted repos={repoRows} />
      ) : (
        <ToursCard welcome />
      )}
      <AgentWork me={me} />
      {scope && me.can_see_feishu !== false && (
        <HomeProjectPulse
          repo={scope}
          activeCategory={activeCategory}
          onPickCategory={(id) => setHomeFilter({ rcat: id, rtopic: null, rmain: null })}
        />
      )}
      <ReviewCard
        rows={needs}
        all={rows}
        loading={prs.isLoading}
        me={me}
        searchParams={viewParams}
        activeCategory={activeCategory}
        activeTopic={activeTopic}
        activeMainline={activeMainline}
        onPickCategory={(id) => setHomeFilter({ rcat: id, rtopic: null, rmain: null })}
        onPickTopic={(id) => setHomeFilter({ rtopic: id, rcat: null, rmain: null })}
        onPickMainline={(id) => setHomeFilter({ rmain: id, rcat: null, rtopic: null })}
      />

      <section id="decisions" className="stack" style={{ gap: 12, minWidth: 0 }}>
        <div className="decisions-head">
          <h2 style={{ fontSize: 17 }}>{t("Needs your decision")}</h2>
          <span className="spacer" />
          <div className="decisions-tabs row" style={{ gap: 4, flexWrap: "wrap" }}>
            {tabs.map((tab) => (
              <button key={tab.id} className={`chip-btn ${show === tab.id ? "on" : ""}`} style={{ borderStyle: "solid", height: 30 }} onClick={() => setShow(tab.id)}>
                {tab.label}
                {tab.count ? <span className="muted">{tab.count}</span> : null}
              </button>
            ))}
          </div>
          <button className="ghost sm decisions-sort" onClick={() => setOrder(order === "new" ? "old" : "new")} title={t("Sort")}>
            <Icon name={order === "new" ? "sortDesc" : "sortAsc"} size={14} />
            {order === "new" ? t("Newest first") : t("Oldest first")}
          </button>
        </div>
        <ErrorBox error={questions.error || proposals.error || memory.error} />
        {loadingFeed ? (
          <div className="card">
            <Skeleton rows={6} />
          </div>
        ) : feed.length === 0 ? (
          <div className="card">
            <CaughtUp>{show === "all" ? t("You're all caught up.") : t("Nothing of this kind waits for you.")}</CaughtUp>
          </div>
        ) : (
          <div className="feed">
            {feed.slice(0, 30).map((i) => (
              <div key={i.id} className={`feed-item kind-${i.kind}`}>
                <div className="head">
                  <span className="kind-chip">{t(KIND_LABEL[i.kind])}</span>
                  {i.mine && (
                    <span className={`pill ${i.kind === "ci_failed" ? "status-bad" : "status-warn"}`}>
                      {i.kind === "ci_failed" ? t("needs your fix") : t("asks you")}
                    </span>
                  )}
                </div>
                {i.node}
              </div>
            ))}
            {feed.length > 30 && (
              <span className="small muted">
                {feed.length - 30} {t("more")}: <Link to="/inbox">{t("Approvals")}</Link> · <Link to="/questions">{t("Questions")}</Link> ·{" "}
                <Link to="/memory">{t("Memory")}</Link>
              </span>
            )}
          </div>
        )}
      </section>
    </div>
  );
}

// ---- scheduled CI failures in the feed ------------------------------------------------------

function ScheduledFailureCard({ item }: { item: ScheduledFailure }) {
  const t = useT();
  return (
    <div className="stack" style={{ gap: 6 }}>
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <Link to={prPath(item.repo, item.number)} style={{ fontWeight: 600 }}>
          <span className="mono muted">
            {item.repo}#{item.number}
          </span>{" "}
          {item.title}
        </Link>
        {item.since && (
          <span className="small muted">
            <When at={item.since} />
          </span>
        )}
      </div>
      {item.detail && (
        <span className="small" style={{ color: "var(--bad)" }}>
          {item.detail}
        </span>
      )}
      {item.causes.length > 0 && <Markdown className="md merge-causes" text={item.causes.slice(0, 3).join("\n")} />}
      <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
        <Link to={prPath(item.repo, item.number)} className="small">
          {t("Open PR")}
        </Link>
        <Link to="/merge#failure-lane" className="small">
          {t("Open failure lane")}
        </Link>
      </div>
    </div>
  );
}

// ---- service updates in the feed ------------------------------------------------------------

function serviceUpdates(v: ServiceView | undefined): FeedItem[] {
  if (!v?.code_repo || !v.can_approve) return [];
  const out: FeedItem[] = [];
  const s = v.status;
  if (s && s.pending.length && s.upstream_sha) {
    out.push({ id: `deploy:${s.upstream_sha}`, kind: "update", at: null, node: <DeployCard view={v} /> });
  }
  for (const pr of v.prs ?? []) {
    out.push({ id: `merge:${pr.number}`, kind: "update", at: null, node: <MergeCard pr={pr} repo={v.code_repo} branch={v.branch} /> });
  }
  return out;
}

function DeployCard({ view }: { view: ServiceView }) {
  const t = useT();
  const s = view.status!;
  const deploy = useAct((sha: string) => api.post("/api/service/deploy", { sha }), [["service"], ["audit"]]);
  return (
    <div className="stack">
      <div className="row">
        <strong>
          {s.pending.length} {t("commits on")} {view.branch} {t("are not running yet")}
        </strong>
      </div>
      <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>
        {s.pending.slice(0, 4).map((c) => (
          <li key={c.sha}>
            <code>{c.sha.slice(0, 8)}</code> {c.subject} <span className="muted">({c.author})</span>
          </li>
        ))}
        {s.pending.length > 4 && <li className="muted">…</li>}
      </ul>
      <div className="row">
        <button className="primary" disabled={deploy.isPending || s.dirty || deploy.isSuccess} onClick={() => deploy.mutate(s.upstream_sha!)}>
          <Icon name="upload" size={14} />
          {deploy.isSuccess ? t("Deploying…") : `${t("Deploy")} ${s.upstream_sha!.slice(0, 8)}`}
        </button>
        <Link to="/service" className="small">
          {t("Details")}
        </Link>
        {s.dirty && <span className="small muted">{t("The checkout has local changes; deploy is disabled.")}</span>}
      </div>
      <ErrorBox error={deploy.error} />
    </div>
  );
}

function MergeCard({ pr, repo, branch }: { pr: NonNullable<ServiceView["prs"]>[number]; repo: string; branch?: string }) {
  const t = useT();
  const base = pr.base ?? branch ?? "main";
  const state = describeServicePrMerge(pr);
  const ciReason = state.reasonKey
    ? state.checkNames.length
      ? `${t(state.reasonKey)}: ${state.checkNames.slice(0, 3).join(", ")}`
      : t(state.reasonKey)
    : null;
  const blockedTitle = [state.conflicting ? `${t("conflicts with")} ${base}` : null, ciReason].filter(Boolean).join(" · ") || undefined;
  const merge = useAct((n: number) => api.post(`/api/service/prs/${n}/merge`), [["service"], ["audit"]]);
  return (
    <div className="stack">
      <div className="row" style={{ flexWrap: "wrap" }}>
        <strong>{pr.title}</strong>
        <a href={pr.url} target="_blank" rel="noreferrer" className="small">
          {repo}#{pr.number} <Icon name="external" size={12} />
        </a>
        {state.conflicting && <Status value="conflict" />}
        <Status value={state.ciPill} label={t(state.ciLabel)} />
      </div>
      <span className="small muted">
        {t("A self-improvement PR on")} <code>{pr.branch}</code>.{" "}
        {state.ready ? t("Review it on GitHub; merging needs your approval here.") : blockedTitle}
      </span>
      <div className="row" style={{ flexWrap: "wrap" }}>
        {pr.self_improvement && canFixServicePrCi(state) && (
          <ServiceFixCiButton number={pr.number} failed={state.checkNames} prominent={!state.conflicting} />
        )}
        {pr.self_improvement && (
          <ServiceMergeBaseButton number={pr.number} base={base} conflicting={state.conflicting} />
        )}
        <button
          className={state.ready ? "primary" : ""}
          disabled={merge.isPending || merge.isSuccess || !state.ready}
          title={blockedTitle}
          onClick={() => merge.mutate(pr.number)}
        >
          <Icon name="merge" size={14} />
          {merge.isSuccess ? t("Merged") : t("Approve and merge")}
        </button>
      </div>
      <ErrorBox error={merge.error} />
    </div>
  );
}
