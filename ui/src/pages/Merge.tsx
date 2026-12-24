// Merge scheduling (design 5.5): maintainers choose which ready PRs merge and in what
// order; the service gets each one's CI going the way the repository starts it, watches
// it, reruns what flakes, sends what really fails to the failure lane with its root
// cause, and merges what passes. Everyone who sees the repository sees the page;
// arranging merges needs a maintainer, and the settings go through the configuration
// gate (a non-maintainer's change becomes a proposal).

import { ResolveConflictsButton } from "../proposal";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useAgent } from "../agent";
import { api } from "../api";
import { Empty, ErrorBox, PageHead, prPath, Section, useAct, When } from "../components";
import { useMe, useRepos } from "../data";
import { BranchCiAlertBanner } from "../branchCi";
import { FixCiButton } from "../fixCi";
import { useT } from "../i18n";
import { Icon } from "../icons";
import { Markdown } from "../markdown";
import { openJob } from "../openJob";
import { RepoTabs, useRepoScope } from "../repoScope";
import { Skeleton, useToast } from "../ui";

type Phase = "queued" | "updating" | "resolving" | "fixing" | "starting" | "running" | "rerunning" | "diagnosing" | "approval" | "merging" | "blocked" | "failed" | "held" | "merged";

interface CiSummary {
  state: string;
  passed: number;
  running: number;
  failed: string[];
}

interface Row {
  number: number;
  title: string;
  author: string;
  url: string;
  updated_at: string | null;
  behind: boolean;
  /** It conflicts with its base branch (``base``). */
  conflict: boolean;
  base: string;
  ci: CiSummary;
}

interface Scheduled extends Row {
  phase: Phase;
  detail: string;
  /** Why a blocked one is: ``workflow_scope`` (the service's sign-in lacks it),
   * ``person_scope`` (the scheduler's own sign-in lacks it), ``scheduler_sign_in`` (a base merge
   * waits for the scheduler to sign in), ``forge_rules``, ``refused``. */
  blocked_on?: string;
  since: string | null;
  scheduled_by: string;
  auto: boolean;
  failed_jobs: string[];
  causes: string[];
  finding: string;
  approval_needed: boolean;
  stale: boolean;
  /** It follows commits pushed after it was scheduled, which its scheduler has not
   * seen: a fork's held workflows wait for them to approve running them. */
  unseen: boolean;
  job: { id: string; status: string; playbook: string } | null;
  forced: boolean;
}

interface GateCheck {
  condition: string;
  name: string;
  ok: boolean;
  detail: string;
}

interface NotReady extends Row {
  draft?: boolean;
  reasons: string[];
  checks?: GateCheck[];
}

interface CiStart {
  how: string;
  gate_jobs: string[];
  summary_jobs: string[];
  start_minutes: number;
  run_minutes: number;
  gate_label: string | null;
  reruns: number;
  optional_checks: string[];
}

interface Draft {
  draft: {
    how: string;
    gate_label: string;
    gate_jobs: string[];
    summary_jobs: string[];
    start_minutes: number;
    run_minutes: number;
    merge_notes: string;
    approvals: number;
    ready: string[];
    optional_checks: string[];
    blocking_roles: string[];
    diagnose: "agent" | "patterns";
    max_reruns: number;
    backoff_seconds: number;
    rerun_unknown: number;
    root_cause: boolean;
    flake_patterns: Pattern[];
    merge_method: string;
    subject: string;
    preserve_trailers: string[];
    update_branch: boolean;
    parallel: number;
    required_workflows: string[];
    cancelled_is_failure: boolean;
    resolve_conflicts: boolean;
    resolve_kinds: ResolveKind[];
    signoff_from_authors: boolean;
    arming_who: string;
  };
  dropped: string[];
  by: string;
  at: string;
  source?: "words" | "investigation";
  words?: string;
}

interface Pattern {
  id: string;
  pattern: string;
  category: "flaky" | "infra";
  description: string;
  own?: boolean;
}

interface Flaky {
  diagnose: "agent" | "patterns";
  max_reruns: number;
  backoff_seconds: number;
  rerun_unknown: number;
  root_cause: boolean;
  patterns: Pattern[];
  suggestions: (Pattern & { from: string; by: string; at: string })[];
}

interface ResolveKind {
  name: string;
  paths: string[];
  description: string;
  enabled: boolean;
}

interface Freeze {
  start: string;
  end: string;
  reason: string;
}

interface Merging {
  enabled: boolean;
  method: string;
  methods: string[] | null;
  subject: string;
  preserve_trailers: string[];
  signoff_from_authors: boolean;
  update_branch: boolean;
  requires_up_to_date: boolean | null;
  parallel: number;
  required_workflows: string[];
  cancelled_is_failure: boolean;
  approvals: number;
  approvals_required: number | null;
  arming_who: string;
  freezes: Freeze[];
  resolve: { enabled: boolean; union_only: boolean; kinds: ResolveKind[] };
  /** The schedule fixes static checks' findings by itself (``merge.schedule.fix``). */
  fix: { enabled: boolean; max_lines: number };
  /** The schedule resolves all non-steering conflicts and all non-infra CI failures by itself (``merge.schedule.resolve_all``). */
  resolve_all: boolean;
  merge_queue: boolean | null;
  warnings: string[];
}

/** An open PR whose workflow runs hold or wait for CI machines now. */
interface CiNow {
  number: number;
  title: string;
  author: string;
  url: string;
  workflows: string[];
  runs: number;
  jobs: number;
  since: string | null;
  scheduled: boolean;
  /** The scheduled PR whose turn it is: its CI is the schedule's. */
  holds_turn: boolean;
}

interface MergeView {
  repo: string;
  me?: string;
  ci_now: CiNow[];
  enabled: boolean;
  can_arrange: boolean;
  can_configure: boolean;
  github_permission?: string;
  signed_in: boolean;
  mode: "serial" | "parallel";
  parallel: number;
  auto: boolean;
  auto_by: string | null;
  resolve_all: boolean;
  paused: boolean;
  checking: boolean;
  check_progress: { done: number; total: number } | null;
  rules: {
    approvals: number;
    code_owners: boolean | null;
    last_push: boolean | null;
    threads: boolean;
    up_to_date: boolean | null;
    update_branch: boolean;
    required_checks: string[] | null;
    required_workflows: string[];
    methods: string[] | null;
    method: string;
    fork_approval: string | null;
    blocking_labels: string[];
    notes: string;
    hygiene: string[];
    ready: string[];
    ready_set: boolean;
    blocking_roles: string[];
    label_roles: Record<string, string>;
    subject: string;
    preserve_trailers: string[];
    cancelled_is_failure: boolean;
  };
  ci_start: CiStart;
  flaky: Flaky;
  merging: Merging;
  draft: Draft | null;
  rules_job: { id: string; status: string } | null;
  scope_request: { scopes: string[]; login: string; state: string; started_at: string; owner: boolean; code?: string; url?: string } | null;
  scheduled: Scheduled[];
  failed: Scheduled[];
  candidates: Row[];
  not_ready: NotReady[];
  merged: { number: number; title: string; at: string; since: string | null }[];
}

interface Saved {
  applied: boolean;
  reason: string | null;
}

const PHASE: Record<Phase, { label: string; cls: string }> = {
  queued: { label: "Waiting for its turn", cls: "job-waiting" },
  updating: { label: "Merging the base in", cls: "job-running" },
  resolving: { label: "Resolving conflicts", cls: "job-running" },
  fixing: { label: "Fixing lint", cls: "job-running" },
  starting: { label: "Starting CI", cls: "job-running" },
  running: { label: "CI running", cls: "job-running" },
  rerunning: { label: "Rerunning a flake", cls: "job-running" },
  diagnosing: { label: "Diagnosing failures", cls: "job-running" },
  approval: { label: "CI passed, waiting to meet the merge rules", cls: "status-warn" },
  merging: { label: "Merging", cls: "job-running" },
  blocked: { label: "Merge blocked", cls: "status-warn" },
  failed: { label: "Failed", cls: "status-bad" },
  held: { label: "Held back", cls: "status-warn" },
  merged: { label: "Merged", cls: "job-done" },
};

const FORK_APPROVAL: Record<string, string> = {
  first_time_contributors_new_to_github: "first-time contributors new to GitHub",
  first_time_contributors: "first-time contributors",
  all_external_contributors: "every outside contributor",
};

export default function MergePage() {
  const t = useT();
  const me = useMe();
  const repos = useRepos();
  const names = (repos.data ? repos.data.map((r) => r.repo) : (me.data?.repos ?? [])).slice().sort((a, b) => a.localeCompare(b));
  const [scope, setScope] = useRepoScope(names);
  const toast = useToast();
  const q = useQuery({
    queryKey: ["merge-schedule", scope],
    queryFn: () => api.get<MergeView>(`/api/merge-schedule/${scope}/view`),
    enabled: !!scope,
    placeholderData: keepPreviousData,
    // Faster while every PR is being read again; SSE pushes live changes otherwise.
    refetchInterval: (query) => (query.state.data?.checking ? 2_000 : 60_000),
  });
  const v = q.data;
  const check = useAct(() => api.post<{ started: boolean; prs: number }>(`/api/merge-schedule/${scope}/check`), [["merge-schedule"]]);
  const checking = check.isPending || !!v?.checking;
  const progress = v?.check_progress;
  const checkLabel = !checking
    ? t("Check all PRs")
    : progress && progress.total
      ? `${t("Checking")} ${progress.done} / ${progress.total}`
      : progress
        ? t("Listing the open PRs…")
        : t("Checking all PRs…");
  return (
    <>
      <PageHead
        title={t("Merge scheduling")}
        sub={t("Choose which ready PRs merge and in what order. The service starts their CI the way the repository starts it, reruns what flakes, sets real failures aside with their cause, and merges what passes.")}
        actions={
          v?.enabled && (
            <span className="row" style={{ gap: 10, flexWrap: "nowrap" }}>
              {checking && progress && progress.total > 0 && (
                <progress
                  className="check-progress"
                  max={progress.total}
                  value={progress.done}
                  aria-label={t("PRs read from GitHub again")}
                  title={`${progress.done} / ${progress.total} ${t("PRs read from GitHub again")}`}
                />
              )}
              <button
                disabled={checking}
                title={t("Read every open PR from GitHub again now, instead of at the next poll")}
                onClick={() =>
                  check.mutate(undefined, {
                    onSuccess: (out) =>
                      toast({
                        title: out.started ? `${t("Checking")} ${out.prs} ${t("PRs")}` : t("Already checking"),
                        body: t("Each PR is read from GitHub again; the lists update as they are read."),
                        icon: "refresh",
                      }),
                    onError: (e) => toast({ title: t("Not started"), body: String((e as Error).message), icon: "x" }),
                  })
                }
              >
                <Icon name="refresh" size={14} />
                {checkLabel}
              </button>
            </span>
          )
        }
      />
      <RepoTabs names={names} scope={scope} onPick={setScope} />
      {(!scope && repos.isLoading) || (q.isLoading && !v && !!scope) ? (
        <Skeleton rows={6} />
      ) : !scope ? (
        <Empty icon="merge">{t("No repository here yet.")}</Empty>
      ) : !v ? (
        <ErrorBox error={q.error} />
      ) : !v.enabled ? (
        <TurnOn v={v} />
      ) : (
        <div className="stack" style={{ gap: 18 }}>
          <ScopeBanner v={v} />
          <GithubPermBanner v={v} />
          <BranchCiAlertBanner repo={v.repo} />
          <MyFailedBanner v={v} />
          <Controls v={v} />
          <ScheduleSection v={v} />
          {v.failed.length > 0 && <FailureLane v={v} />}
          {v.ci_now.length > 0 && <CiNowSection v={v} />}
          <Candidates v={v} />
          <NotReadyList v={v} />
          {v.draft && <DraftRules v={v} draft={v.draft} />}
          <div className="merge-grid">
            <RulesCard v={v} />
            <CiStartCard v={v} />
          </div>
          <div className="merge-grid">
            <MergingCard v={v} />
            <ConflictsCard v={v} />
            <LintFixCard v={v} />
          </div>
          <FlakyCard v={v} />
          {v.merged.length > 0 && <MergedList v={v} />}
        </div>
      )}
    </>
  );
}

function useSaveSettings(repo: string) {
  const t = useT();
  const toast = useToast();
  const save = useAct((body: Record<string, unknown>) => api.put<Saved>(`/api/merge-schedule/${repo}/settings`, body), [["merge-schedule"]]);
  return (body: Record<string, unknown>) =>
    save.mutate(body, {
      onSuccess: (out) =>
        toast({
          title: out.applied ? t("Saved") : t("Proposed to the maintainers"),
          body: out.applied ? undefined : out.reason || undefined,
          icon: out.applied ? "check" : "inbox",
        }),
      onError: (e) => toast({ title: t("Not saved"), body: String((e as Error).message ?? e), icon: "x" }),
    });
}

const PERM_RANK: Record<string, number> = {
  none: 0,
  read: 1,
  triage: 2,
  write: 3,
  maintain: 4,
  admin: 5,
};

function GithubPermBanner({ v }: { v: MergeView }) {
  const t = useT();
  const who = v.merging.arming_who;
  const perm = v.github_permission;
  if (!v.can_arrange || !perm || !who || who === "codeowners") return null;
  if ((PERM_RANK[perm] ?? 0) >= (PERM_RANK[who] ?? 0)) return null;
  return (
    <div className="card row small" style={{ gap: 8, borderColor: "var(--warn)", color: "var(--warn)" }}>
      <Icon name="alert" size={14} />
      <span>
        {t("You have merge-schedule permission on the service, but your GitHub permission on")} <span className="mono">{v.repo}</span>{" "}
        {t("is")} <strong className="mono">{perm}</strong> — {t("scheduling merges here requires GitHub")}{" "}
        <strong className="mono">{who}</strong> {t("access")}.
      </span>
    </div>
  );
}

function MyFailedBanner({ v }: { v: MergeView }) {
  const t = useT();
  if (!v.me) return null;
  const me = v.me.toLowerCase();
  const mine = v.failed.filter((f) => f.scheduled_by.toLowerCase() === me);
  if (!mine.length) return null;
  return (
    <div className="card row small" style={{ gap: 8, flexWrap: "wrap", borderColor: "var(--bad)", color: "var(--bad)" }}>
      <Icon name="alert" size={14} />
      <span>
        <strong>
          {mine.length} {t(mine.length === 1 ? "PR you scheduled failed CI and needs your fix" : "PRs you scheduled failed CI and need your fix")}:
        </strong>{" "}
        {mine.map((f, i) => (
          <span key={f.number}>
            {i > 0 && ", "}
            <Link to={prPath(v.repo, f.number)} style={{ color: "inherit", textDecoration: "underline" }}>
              #{f.number}
            </Link>
          </span>
        ))}
        {" · "}
        <a href="#failure-lane" style={{ color: "inherit", textDecoration: "underline" }}>
          {t("Jump to failure lane")}
        </a>
      </span>
    </div>
  );
}

function TurnOn({ v }: { v: MergeView }) {
  const t = useT();
  const save = useSaveSettings(v.repo);
  return (
    <Section tour="merge-schedule" title={t("Merge scheduling is off for this repository")}>
      <div className="stack" style={{ gap: 10 }}>
        <span className="small muted">
          {t("Turned on, the PRs a maintainer schedules here merge through the service: it runs their CI and merges the ones that pass. Nothing merges that nobody scheduled.")}
        </span>
        <div>
          <button className="primary" onClick={() => save({ enabled: true })}>
            <Icon name="merge" size={14} />
            {v.can_configure ? t("Turn on merge scheduling") : t("Propose turning it on")}
          </button>
        </div>
      </div>
    </Section>
  );
}

function Controls({ v }: { v: MergeView }) {
  const t = useT();
  const save = useSaveSettings(v.repo);
  const [parallel, setParallel] = useState(String(v.parallel));
  useEffect(() => setParallel(String(v.parallel)), [v.parallel]);
  return (
    <section className="card merge-controls">
      <div className="merge-control">
        <span className="small muted">{t("How they run")}</span>
        {v.mode === "serial" ? (
          <strong className="small">{t("One at a time: each merges the base in and runs its CI after the one before it merged, since PRs must be up to date with the base.")}</strong>
        ) : (
          <span className="row small" style={{ gap: 6, flexWrap: "wrap" }}>
            <strong>{t("Several at once, up to")}</strong>
            <input
              className="merge-number"
              value={parallel}
              inputMode="numeric"
              disabled={!v.can_configure}
              aria-label={t("How many run their CI at once")}
              onChange={(e) => setParallel(e.target.value.replace(/\D/g, ""))}
              onBlur={() => {
                const n = Math.min(20, Math.max(1, Number(parallel) || v.parallel));
                if (n !== v.parallel) save({ parallel: n });
                setParallel(String(n));
              }}
            />
            <span className="muted">{t("PRs run their CI at the same time.")}</span>
          </span>
        )}
      </div>
      <label className="merge-control merge-auto">
        <input type="checkbox" checked={v.auto} disabled={!v.can_configure} onChange={(e) => save({ auto: e.target.checked })} />
        <span className="stack" style={{ gap: 2 }}>
          <strong className="small">{t("Schedule ready PRs automatically")}</strong>
          <span className="small muted">
            {v.auto
              ? `${t("Every PR that becomes ready is scheduled as")} ${v.auto_by ?? "?"}. ${t("A fork's held workflows still wait for a person to approve them.")}`
              : t("Off: ready PRs wait below until a maintainer schedules them.")}
          </span>
        </span>
      </label>
      <label className="merge-control merge-auto">
        <input type="checkbox" checked={v.resolve_all} disabled={!v.can_configure} onChange={(e) => save({ resolve_all: e.target.checked })} />
        <span className="stack" style={{ gap: 2 }}>
          <strong className="small">{t("Automatically resolve all PR issues")}</strong>
          <span className="small muted">
            {v.resolve_all
              ? t("On: on its turn, an agent resolves conflicts with the base (except agent instruction files) and fixes CI failures confirmed to be caused by this PR (pushed up to 120 lines in scope; flaky/external failures are skipped, and larger or out-of-scope fixes wait under Approvals).")
              : t("Off: the schedule handles only the minor conflicts and lint failures allowed below.")}
          </span>
        </span>
      </label>
      {v.paused && (
        <span className="pill status-warn" style={{ alignSelf: "center" }}>
          {t("Paused: nothing is merged until the pause ends")}
        </span>
      )}
    </section>
  );
}

/** Open the live view of the agent's work on a PR: its steps, the commands and
 * files it used, its output. Shown while an agent works, or when it is diagnosing. */
function WatchButton({ job, busy }: { job: Scheduled["job"]; busy: boolean }) {
  const t = useT();
  if (!job || (!busy && job.status !== "running")) return null;
  return (
    <button className="sm" title={t("See what the agent is doing")} onClick={() => openJob(job.id)}>
      <Icon name="eye" size={13} />
      {t("Watch")}
    </button>
  );
}

function PrLink({ repo, row }: { repo: string; row: Pick<Row, "number" | "title"> }) {
  return (
    <Link to={prPath(repo, row.number)} className="merge-pr">
      <span className="mono muted">#{row.number}</span> <span className="merge-title">{row.title}</span>
    </Link>
  );
}

function CiLine({ ci }: { ci: CiSummary }) {
  const t = useT();
  const text =
    ci.state === "gated"
      ? t("CI not started (its label is missing)")
      : ci.state === "approval"
        ? t("CI waits for a maintainer's approval")
        : ci.state === "running"
          ? `${ci.running} ${t("running")}, ${ci.passed} ${t("passed")}`
          : ci.state === "failed"
            ? `${t("Failed")}: ${ci.failed.join(", ") || t("cancelled")}`
            : ci.state === "passed"
              ? t("CI passed")
              : ci.state === "stopped"
                ? t("CI stopped at its gate")
                : t("No CI yet");
  const tone = ci.state === "failed" ? "var(--bad)" : ci.state === "passed" ? "var(--ok)" : "var(--muted)";
  return (
    <span className="small" style={{ color: tone }}>
      <Icon name="activity" size={12} /> {text}
    </span>
  );
}

function useCheckOne(repo: string) {
  const t = useT();
  const toast = useToast();
  const check = useAct((n: number) => api.post(`/api/merge-schedule/${repo}/${n}/check`), [["merge-schedule"]]);
  return (n: number) =>
    check.mutate(n, {
      onSuccess: () => toast({ title: `${t("Checking")} #${n}`, body: t("It is read from GitHub again, and the schedule looks at its step again."), icon: "refresh" }),
      onError: (e) => toast({ title: t("Not checked"), body: String((e as Error).message), icon: "x" }),
    });
}

/** Read one scheduled PR from GitHub again and have the schedule look at its step
 * again: its CI, its approvals, whether it may merge. */
function CheckOneButton({ check, number }: { check: (n: number) => void; number: number }) {
  const t = useT();
  return (
    <button className="sm ghost" aria-label={t("Check it now")} title={t("Read it from GitHub again now, and have the schedule look at its CI and merge rules again")} onClick={() => check(number)}>
      <Icon name="refresh" size={13} />
    </button>
  );
}

/** Talk with the agent about one scheduled PR: the conversation starts from its place
 * in the schedule and the steps the schedule took (web/chat.py:_page_block). */
function AskButton({ repo, number }: { repo: string; number: number }) {
  const t = useT();
  const agent = useAgent();
  return (
    <button
      className="sm ghost"
      aria-label={t("Ask the agent about it")}
      title={t("Ask the agent about it: it reads this PR's place in the schedule and the steps the schedule took")}
      onClick={() =>
        agent.open({
          context: { page: "merge", repo, number, label: `${repo}#${number}` },
          prompt: t("Why is it where it is in the schedule, and what would move it on?"),
          send: false,
        })
      }
    >
      <Icon name="message" size={13} />
    </button>
  );
}

function ScheduleSection({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const order = useAct((numbers: number[]) => api.put(`/api/merge-schedule/${v.repo}/order`, { numbers }), [["merge-schedule"]]);
  const retry = useAct((n: number) => api.post(`/api/merge-schedule/${v.repo}/${n}/retry`), [["merge-schedule"]]);
  const remove = useAct((n: number) => api.del(`/api/merge-schedule/${v.repo}/${n}`), [["merge-schedule"]]);
  const check = useCheckOne(v.repo);
  const move = (i: number, by: number) => {
    const numbers = v.scheduled.map((s) => s.number);
    const j = i + by;
    if (j < 0 || j >= numbers.length) return;
    [numbers[i], numbers[j]] = [numbers[j], numbers[i]];
    order.mutate([...numbers, ...v.failed.map((f) => f.number)], { onError: (e) => toast({ title: t("Not moved"), body: String((e as Error).message), icon: "x" }) });
  };
  return (
    <Section tour="merge-schedule" title={t("Schedule")} hint={`${v.scheduled.length}`}>
      {v.scheduled.length === 0 ? (
        <Empty icon="merge">{v.candidates.length ? t("Nothing scheduled. Schedule a ready PR below.") : t("Nothing scheduled.")}</Empty>
      ) : (
        <ol className="list merge-list">
          {v.scheduled.map((s, i) => {
            const p = PHASE[s.phase] ?? PHASE.queued;
            const showDetail = !!s.detail && s.detail !== s.finding && !(s.phase === "running" && /^\d+ passed, \d+ running$/.test(s.detail));
            return (
              <li key={s.number} className="list-row merge-row">
                <span className="merge-pos mono">{i + 1}</span>
                <div className="stack merge-main">
                  <PrLink repo={v.repo} row={s} />
                  <span className="row merge-meta">
                    <span className={`pill ${p.cls}`}>{t(s.phase === "fixing" && v.resolve_all ? "Fixing CI" : p.label)}</span>
                    {showDetail && <span className={`small muted ${s.phase === "blocked" ? "" : "clamp1"}`}>{t(s.detail)}</span>}
                    {s.since && (
                      <span className="small muted">
                        <When at={s.since} />
                      </span>
                    )}
                  </span>
                  <span className="row merge-meta">
                    <CiLine ci={s.ci} />
                    <span className="small muted">
                      {t("scheduled by")} {s.scheduled_by}
                      {s.auto && ` (${t("automatically")})`}
                      {s.forced && ` (${t("by hand, before it was ready")})`}
                      {s.unseen && ` · ${t("with commits pushed since")}`}
                    </span>
                  </span>
                  {s.approval_needed && (
                    <span className="small" style={{ color: "var(--warn)" }}>
                      {t("GitHub holds this fork's workflows until a person approves running them:")} <Link to={prPath(v.repo, s.number)}>{t("Run CI on the PR page")}</Link>
                    </span>
                  )}
                  {s.finding && <span className="small merge-finding">{s.finding}</span>}
                </div>
                <WatchButton job={s.job} busy={s.phase === "diagnosing" || s.phase === "resolving" || s.phase === "fixing"} />
                <AskButton repo={v.repo} number={s.number} />
                <CheckOneButton check={check} number={s.number} />
                {v.can_arrange && (
                  <div className="row merge-actions">
                    {s.phase === "blocked" && (
                      <button className="sm" disabled={retry.isPending} title={t("Try its merge again now")} onClick={() => retry.mutate(s.number)}>
                        {t("Retry")}
                      </button>
                    )}
                    <button className="sm ghost" aria-label={t("Move up")} title={t("Move up")} disabled={i === 0 || order.isPending} onClick={() => move(i, -1)}>
                      ↑
                    </button>
                    <button className="sm ghost" aria-label={t("Move down")} title={t("Move down")} disabled={i === v.scheduled.length - 1 || order.isPending} onClick={() => move(i, 1)}>
                      ↓
                    </button>
                    <button className="sm" disabled={remove.isPending} onClick={() => remove.mutate(s.number)}>
                      {t("Unschedule")}
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ol>
      )}
      <ErrorBox error={order.error || remove.error || retry.error} />
    </Section>
  );
}

/** Every open PR whose CI holds or waits for CI machines now. Where scheduled PRs
 * take turns, only the CI of the one whose turn it is counts (the schedule cancels
 * the other scheduled PRs' own); a maintainer cancels the rest here. */
function CiNowSection({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const cancel = useAct((n: number) => api.post<{ runs: number[] }>(`/api/merge-schedule/${v.repo}/${n}/cancel-ci`), [["merge-schedule"]]);
  const turn = v.ci_now.find((r) => r.holds_turn);
  const contending = v.mode === "serial" && turn !== undefined && v.ci_now.length > 1;
  return (
    <Section
      title={t("CI running now")}
      hint={contending ? t("Only the CI of the PR whose turn it is counts now; the others take CI machines from it.") : `${v.ci_now.length}`}
    >
      <div className="list">
        {v.ci_now.map((r) => (
          <div key={r.number} className="list-row merge-row">
            <span className="merge-pos">
              <Icon name="activity" size={14} />
            </span>
            <div className="stack merge-main">
              <PrLink repo={v.repo} row={r} />
              <span className="row merge-meta">
                <span className={`pill ${r.holds_turn ? "job-running" : ""}`}>{r.holds_turn ? t("Its turn") : r.scheduled ? t("Scheduled") : t("Not scheduled")}</span>
                <span className="small muted">
                  {r.workflows.join(", ")} · {r.jobs} {t("jobs running or waiting")}
                </span>
                {r.since && (
                  <span className="small muted">
                    <When at={r.since} />
                  </span>
                )}
              </span>
            </div>
            {v.can_arrange && !r.holds_turn && (
              <div className="row merge-actions">
                <button
                  className="sm"
                  disabled={cancel.isPending}
                  title={t("Cancel its unfinished workflow runs, so they leave the CI machines to the PR whose turn it is; a scheduled PR runs them again on its own turn")}
                  onClick={() => cancel.mutate(r.number, { onSuccess: () => toast({ title: t("Its CI is cancelled"), icon: "check" }) })}
                >
                  {t("Cancel CI")}
                </button>
              </div>
            )}
          </div>
        ))}
      </div>
      <ErrorBox error={cancel.error} />
    </Section>
  );
}

function FailureLane({ v }: { v: MergeView }) {
  const t = useT();
  const retry = useAct((n: number) => api.post(`/api/merge-schedule/${v.repo}/${n}/retry`), [["merge-schedule"]]);
  const flaky = useAct((n: number) => api.post(`/api/merge-schedule/${v.repo}/${n}/flaky`), [["merge-schedule"]]);
  const remove = useAct((n: number) => api.del(`/api/merge-schedule/${v.repo}/${n}`), [["merge-schedule"]]);
  const check = useCheckOne(v.repo);
  const me = (v.me ?? "").toLowerCase();
  return (
    <div id="failure-lane">
      <Section tour="merge-failed" title={t("Failure lane")} hint={t("Set aside after their CI really failed; the next PR took the turn.")}>
        <div className="list">
          {v.failed.map((f) => {
            const isMine = !!me && f.scheduled_by.toLowerCase() === me;
            return (
              <div key={f.number} className="list-row merge-row">
                <span className="merge-pos">
                  <Icon name="x" size={14} />
                </span>
                <div className="stack merge-main">
                  <PrLink repo={v.repo} row={f} />
                  <span className="row merge-meta">
                    <span className="small" style={{ color: "var(--bad)" }}>
                      {f.detail}
                    </span>
                    {f.since && (
                      <span className="small muted">
                        <When at={f.since} />
                      </span>
                    )}
                    <span className="small muted">
                      {t("scheduled by")} {f.scheduled_by}
                    </span>
                    {isMine && <span className="pill status-bad">{t("Scheduled by you · needs fix")}</span>}
                  </span>
                  {f.causes.length > 0 && <Markdown className="md merge-causes" text={f.causes.join("\n")} />}
                  {f.finding && <span className="small merge-finding">{f.finding}</span>}
                </div>
                <WatchButton job={f.job} busy={false} />
                <AskButton repo={v.repo} number={f.number} />
                <CheckOneButton check={check} number={f.number} />
                {v.can_arrange && (
                  <div className="row merge-actions">
                    {f.conflict && <ResolveConflictsButton repo={v.repo} number={f.number} base={f.base} canPush={v.signed_in} size="sm" />}
                    <FixCiButton repo={v.repo} number={f.number} failed={f.failed_jobs.length ? f.failed_jobs : f.ci.failed} canPush={v.signed_in} size="sm" />
                    <button className="sm" disabled={retry.isPending} onClick={() => retry.mutate(f.number)}>
                      {t("Retry")}
                    </button>
                    <button
                      className="sm"
                      disabled={flaky.isPending || !f.failed_jobs.length}
                      title={t("Mark these failures flaky, so the same failure is rerun from now on, and run them again")}
                      onClick={() => flaky.mutate(f.number)}
                    >
                      {t("Flaky, rerun")}
                    </button>
                    <button className="sm ghost" disabled={remove.isPending} onClick={() => remove.mutate(f.number)}>
                      {t("Unschedule")}
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
        <ErrorBox error={retry.error || remove.error || flaky.error} />
      </Section>
    </div>
  );
}

function Candidates({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const schedule = useAct((n: number) => api.post(`/api/merge-schedule/${v.repo}/schedule`, { number: n }), [["merge-schedule"]]);
  const all = useAct(async () => {
    for (const c of v.candidates) await api.post(`/api/merge-schedule/${v.repo}/schedule`, { number: c.number });
  }, [["merge-schedule"]]);
  return (
    <Section
      title={t("Ready to schedule")}
      hint={v.auto ? t("Automatic scheduling adds these as they become ready.") : t("They meet the conditions to schedule. Scheduled, a PR merges the base in, runs its CI, and merges.")}
      aside={
        v.can_arrange &&
        v.candidates.length > 1 && (
          <button className="sm" disabled={all.isPending} onClick={() => all.mutate(undefined)}>
            {t("Schedule all")}
          </button>
        )
      }
    >
      {v.candidates.length === 0 ? (
        <Empty icon="check">{t("No PR meets the conditions to schedule right now.")}</Empty>
      ) : (
        <div className="list">
          {v.candidates.map((c) => (
            <div key={c.number} className="list-row merge-row">
              <div className="stack merge-main">
                <PrLink repo={v.repo} row={c} />
                <span className="row merge-meta">
                  <span className="small muted">{c.author}</span>
                  <CiLine ci={c.ci} />
                  {c.behind && v.mode === "serial" && <span className="small muted">{t("behind the base: it merges it in on its turn")}</span>}
                </span>
              </div>
              {v.can_arrange && (
                <button
                  className="primary sm"
                  disabled={schedule.isPending}
                  onClick={() =>
                    schedule.mutate(c.number, {
                      onSuccess: () => toast({ title: `${t("Scheduled")} #${c.number}`, icon: "merge" }),
                      onError: (e) => toast({ title: t("Not scheduled"), body: String((e as Error).message), icon: "x" }),
                    })
                  }
                >
                  {t("Schedule")}
                </button>
              )}
            </div>
          ))}
        </div>
      )}
      <ErrorBox error={all.error} />
    </Section>
  );
}

const CONDITION_LABELS: Record<string, string> = {
  approvals: "Approvals",
  threads_resolved: "Unresolved threads",
  no_changes_requested: "Changes requested",
  no_blocking_labels: "Blocking label",
  no_conflict: "Conflict",
  not_draft: "Draft",
  hygiene: "Hygiene",
};

function formatCheckLabel(c: GateCheck, t: (s: string) => string): string {
  if (c.name.startsWith("hygiene:")) {
    const id = c.name.slice("hygiene:".length).replace(/_/g, " ");
    return `${t("Hygiene")} (${id})${c.detail ? `: ${t(c.detail)}` : ""}`;
  }
  const base = t(CONDITION_LABELS[c.condition] ?? c.name.replace(/_/g, " "));
  if (c.condition === "not_draft" && !c.ok) return t("Draft PR");
  if (!c.detail) return base;
  return `${base}: ${c.detail}`;
}

function NotReadyList({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const force = useAct((n: number) => api.post(`/api/merge-schedule/${v.repo}/schedule`, { number: n, force: true }), [["merge-schedule"]]);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<string>("all");
  const [showAll, setShowAll] = useState(false);
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  if (!v.not_ready.length) return null;

  const failingOf = (r: NotReady): GateCheck[] =>
    r.checks && r.checks.length > 0
      ? r.checks.filter((c) => !c.ok)
      : r.reasons.map((x) => ({ condition: x.split(":")[0].trim().replace(/ /g, "_"), name: x, ok: false, detail: "" }));

  const almostReadyCount = v.not_ready.filter((r) => !r.draft && failingOf(r).length === 1).length;
  const condCounts = new Map<string, number>();
  for (const r of v.not_ready) {
    const seen = new Set(failingOf(r).map((c) => c.condition));
    for (const cond of seen) condCounts.set(cond, (condCounts.get(cond) ?? 0) + 1);
  }
  const activeConds = [...READY].filter((c) => (condCounts.get(c) ?? 0) > 0);

  const q = query.trim().toLowerCase();
  const filtered = v.not_ready.filter((r) => {
    const failing = failingOf(r);
    if (filter === "almost" && (r.draft || failing.length !== 1)) return false;
    if (filter !== "all" && filter !== "almost" && !failing.some((c) => c.condition === filter)) return false;
    if (!q) return true;
    const hay = `#${r.number} ${r.number} ${r.title} ${r.author} ${r.reasons.join(" ")}`.toLowerCase();
    return hay.includes(q);
  });

  const LIMIT = 15;
  const visible = showAll || q ? filtered : filtered.slice(0, LIMIT);
  const hiddenCount = filtered.length - visible.length;

  return (
    <Section
      title={t("Not ready yet")}
      hint={t("Open PRs not yet schedulable and the exact conditions holding each one back, sorted by fewest blockers first.")}
      aside={
        <input
          className="merge-search"
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t("Filter by #PR, title, author, or reason…")}
          aria-label={t("Filter not-ready PRs")}
        />
      }
    >
      <div className="row merge-filters">
        <button className={`chip-btn sm ${filter === "all" ? "on" : ""}`} onClick={() => setFilter("all")}>
          {t("All")} <span className="n">{v.not_ready.length}</span>
        </button>
        {almostReadyCount > 0 && (
          <button className={`chip-btn sm ${filter === "almost" ? "on" : ""}`} onClick={() => setFilter("almost")}>
            {t("Almost ready")} <span className="n">{almostReadyCount}</span>
          </button>
        )}
        {activeConds.map((c) => (
          <button key={c} className={`chip-btn sm ${filter === c ? "on" : ""}`} onClick={() => setFilter(c)}>
            {t(CONDITION_LABELS[c] ?? c)} <span className="n">{condCounts.get(c)}</span>
          </button>
        ))}
      </div>
      {filtered.length === 0 ? (
        <Empty icon="check">{t("No open PR matches this filter.")}</Empty>
      ) : (
        <div className="list">
          {visible.map((r) => {
            const checks = r.checks ?? [];
            const failing = failingOf(r);
            const passed = checks.filter((c) => c.ok).length;
            const isOpen = !!expanded[r.number];
            return (
              <div key={r.number} className="list-row merge-row">
                <div className="stack merge-main">
                  <span className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                    <PrLink repo={v.repo} row={r} />
                    {r.draft && <span className="pill merge-draft-pill">{t("Draft")}</span>}
                  </span>
                  <span className="row merge-meta">
                    <span className="small muted">{r.author}</span>
                    <CiLine ci={r.ci} />
                    {checks.length > 0 && (
                      <button
                        type="button"
                        className="merge-check-toggle small muted"
                        onClick={() => setExpanded((prev) => ({ ...prev, [r.number]: !prev[r.number] }))}
                      >
                        {passed}/{checks.length} {t("met")} {isOpen ? "▴" : "▾"}
                      </button>
                    )}
                  </span>
                  <div className="row merge-blockers">
                    {failing.map((c, i) => (
                      <span key={`${c.name}-${i}`} className={`pill merge-blocker ${c.condition === "not_draft" ? "is-muted" : ""}`}>
                        {formatCheckLabel(c, t)}
                      </span>
                    ))}
                  </div>
                  {isOpen && checks.length > 0 && (
                    <ul className="merge-checklist">
                      {checks.map((c, i) => (
                        <li key={`${c.name}-${i}`} className={`small ${c.ok ? "is-ok" : "is-fail"}`}>
                          <Icon name={c.ok ? "check" : "x"} size={12} />{" "}
                          <span>{formatCheckLabel(c, t)}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                {v.can_arrange && (
                  <button
                    className="sm ghost"
                    disabled={force.isPending}
                    title={t("Run its CI on its turn though it is not ready; it merges once the merge rules hold")}
                    onClick={() =>
                      force.mutate(r.number, {
                        onSuccess: () => toast({ title: `${t("Scheduled by hand")} #${r.number}`, icon: "merge" }),
                        onError: (e) => toast({ title: t("Not scheduled"), body: String((e as Error).message), icon: "x" }),
                      })
                    }
                  >
                    {t("Schedule anyway")}
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}
      {!q && (hiddenCount > 0 || (showAll && filtered.length > LIMIT)) && (
        <div className="row" style={{ marginTop: 10 }}>
          <button className="sm ghost" onClick={() => setShowAll((s) => !s)}>
            {showAll ? t("Show fewer") : `${t("Show all")} (${filtered.length})`}
          </button>
        </div>
      )}
    </Section>
  );
}

function Yes({ on, children }: { on: boolean | null; children: React.ReactNode }) {
  if (!on) return null;
  return (
    <li className="small">
      <Icon name="check" size={12} /> {children}
    </li>
  );
}

const READY = ["approvals", "threads_resolved", "no_changes_requested", "not_draft", "no_blocking_labels", "no_conflict", "hygiene"] as const;

function conditionText(c: string, r: MergeView["rules"], t: (s: string) => string): React.ReactNode {
  switch (c) {
    case "approvals":
      return `${r.approvals} ${t("approvals from people with write access")}${r.code_owners ? `, ${t("a code owner's among them")}` : ""}${r.last_push ? `; ${t("the last push approved by someone else")}` : ""}`;
    case "threads_resolved":
      return t("Every review conversation is resolved");
    case "no_changes_requested":
      return t("No reviewer requested changes");
    case "not_draft":
      return t("Not a draft");
    case "no_blocking_labels":
      return `${t("None of the labels")} ${r.blocking_labels.join(", ") || "—"}`;
    case "no_conflict":
      return t("No conflict with the base");
    case "hygiene":
      return (
        <>
          {t("The repository's checks pass:")} <span className="mono">{r.hygiene.join(", ") || "—"}</span>
        </>
      );
    default:
      return c;
  }
}

function RulesCard({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const r = v.rules;
  const [editing, setEditing] = useState(false);
  const [editingLabels, setEditingLabels] = useState(false);
  const [picked, setPicked] = useState<string[]>(r.ready);
  useEffect(() => setPicked(r.ready), [r.ready.join(",")]);
  const save = useAct((ready: string[] | null) => api.put<Saved>(`/api/merge-schedule/${v.repo}/ready`, { ready }), [["merge-schedule"]]);
  const done = (out: Saved) => {
    toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" });
    setEditing(false);
  };
  const optional = new Set(v.ci_start.optional_checks.map((c) => c.toLowerCase()));
  const checks = [...(r.required_checks ?? []).filter((c) => !optional.has(c.toLowerCase())), ...r.required_workflows.map((w) => `${w} (${t("workflow")})`)];
  const after = READY.filter((c) => !r.ready.includes(c) && (c !== "hygiene" || r.hygiene.length) && (c !== "no_blocking_labels" || r.blocking_labels.length));
  return (
    <Section title={t("Conditions")} hint={t("Read from GitHub's branch rules and the repository's profile")}>
      <div className="stack" style={{ gap: 14 }}>
        {v.rules_job && (
          <span className="row small merge-finding" style={{ gap: 8 }}>
            <Icon name="sparkles" size={13} />
            {t("An agent is drafting the rules.")}
            <button className="sm right" onClick={() => openJob(v.rules_job!.id)}>
              <Icon name="eye" size={13} />
              {t("Watch")}
            </button>
          </span>
        )}
        {v.can_configure && <DescribeBox v={v} />}
        <div className="stack" style={{ gap: 6 }}>
          <div className="row" style={{ gap: 8 }}>
            <strong className="small">{t("Schedulable when")}</strong>
            {!r.ready_set && <span className="small muted">({t("every condition of the merge rules")})</span>}
            {v.can_configure && !editing && (
              <button className="sm ghost right" onClick={() => setEditing(true)}>
                {t("Edit")}
              </button>
            )}
          </div>
          {editing ? (
            <div className="stack" style={{ gap: 6 }}>
              {READY.map((c) => (
                <label key={c} className="row small" style={{ gap: 8 }}>
                  <input type="checkbox" checked={picked.includes(c)} onChange={(e) => setPicked(e.target.checked ? [...picked, c] : picked.filter((x) => x !== c))} />
                  <span>{conditionText(c, r, t)}</span>
                </label>
              ))}
              <div className="row" style={{ gap: 8 }}>
                <button className="sm ghost" disabled={save.isPending} onClick={() => save.mutate(null, { onSuccess: done })}>
                  {t("Use the merge rules")}
                </button>
                <button className="sm ghost right" onClick={() => setEditing(false)}>
                  {t("Cancel")}
                </button>
                <button className="sm primary" disabled={save.isPending} onClick={() => save.mutate(READY.filter((c) => picked.includes(c)), { onSuccess: done })}>
                  {t("Save")}
                </button>
              </div>
              <ErrorBox error={save.error} />
            </div>
          ) : (
            <ul className="merge-rules">
              {r.ready.length === 0 && <li className="small muted">{t("Every open PR")}</li>}
              {r.ready.map((c) => (
                <Yes key={c} on>
                  {conditionText(c, r, t)}
                </Yes>
              ))}
              <li className="small muted">{t("It need not be up to date with the base: the service merges the base in before its CI runs.")}</li>
            </ul>
          )}
        </div>
        <div className="stack" style={{ gap: 6 }}>
          <div className="row" style={{ gap: 8 }}>
            <strong className="small">{t("Merges after its CI when")}</strong>
            {v.can_configure && !editingLabels && (
              <button className="sm ghost right" onClick={() => setEditingLabels(true)}>
                {t("Edit")}
              </button>
            )}
          </div>
          {editingLabels && <BlockingEditor v={v} onDone={() => setEditingLabels(false)} />}
          <ul className="merge-rules">
            {checks.length > 0 && (
              <Yes on>
                {t("Required checks pass:")} <span className="mono">{checks.join(", ")}</span>
              </Yes>
            )}
            {v.ci_start.optional_checks.length > 0 && (
              <li className="small muted">
                {t("May stay unpassed:")} <span className="mono">{v.ci_start.optional_checks.join(", ")}</span>
              </li>
            )}
            {after.map((c) => (
              <Yes key={c} on>
                {conditionText(c, r, t)}
              </Yes>
            ))}
            {r.blocking_labels.length === 0 && <li className="small muted">{t("No label holds the merge back")}</li>}
            <Yes on={r.up_to_date || r.update_branch}>{t("Up to date with the base: the service merges it in before CI runs")}</Yes>
            <li className="small muted">
              {t("Merges with")} {r.method}
              {r.methods && ` (${t("allowed")}: ${r.methods.join(", ") || t("none")})`}
              {r.fork_approval && `; ${t("GitHub holds the workflows of")} ${t(FORK_APPROVAL[r.fork_approval] ?? r.fork_approval)}`}
            </li>
          </ul>
          {after.length > 0 && <span className="small muted">{t("A PR whose CI passed waits for these without holding the turn; then it merges on its next turn, merging the base in and running its CI again first if the base moved.")}</span>}
        </div>
      </div>
      {r.notes && <Markdown className="md merge-notes" text={r.notes} />}
    </Section>
  );
}

function BlockingEditor({ v, onDone }: { v: MergeView; onDone: () => void }) {
  const t = useT();
  const toast = useToast();
  const roles = Object.entries(v.rules.label_roles);
  const [picked, setPicked] = useState<string[]>(v.rules.blocking_roles);
  const save = useAct((r: string[]) => api.put<Saved>(`/api/merge-schedule/${v.repo}/blocking`, { roles: r }), [["merge-schedule"]]);
  return (
    <div className="stack merge-draft" style={{ gap: 6 }}>
      <span className="small muted">{t("Hold the merge back while a PR has one of these labels:")}</span>
      {roles.length === 0 && <span className="small muted">{t("The profile gives no labels to roles.")}</span>}
      {roles.map(([role, label]) => (
        <label key={role} className="row small" style={{ gap: 8 }}>
          <input type="checkbox" checked={picked.includes(role)} onChange={(e) => setPicked(e.target.checked ? [...picked, role] : picked.filter((x) => x !== role))} />
          <span className="mono">{label}</span>
          <span className="muted">({role})</span>
        </label>
      ))}
      <div className="row" style={{ gap: 8 }}>
        <button className="sm ghost right" onClick={onDone}>
          {t("Cancel")}
        </button>
        <button
          className="sm primary"
          disabled={save.isPending}
          onClick={() =>
            save.mutate(picked, {
              onSuccess: (out) => {
                toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" });
                onDone();
              },
            })
          }
        >
          {t("Save")}
        </button>
      </div>
      <ErrorBox error={save.error} />
    </div>
  );
}

function CiStartCard({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const s = v.ci_start;
  const investigate = useAct(() => api.post<{ event: string }>(`/api/merge-schedule/${v.repo}/investigate`), [["merge-schedule"]]);
  return (
    <Section
      title={t("How CI starts")}
      hint={t("What the scheduler acts on")}
      aside={
        v.can_configure &&
        !editing && (
          <div className="row" style={{ gap: 6 }}>
            <button
              className="sm"
              disabled={investigate.isPending}
              title={t("An agent reads the workflows and the contribution guide and drafts this; you save the draft.")}
              onClick={() =>
                investigate.mutate(undefined, {
                  onSuccess: (out) => toast({ title: t("Investigating the CI"), body: t("The draft shows here when the agent is done."), icon: "sparkles", action: { label: t("Watch"), onClick: () => openJob(out.event) } }),
                })
              }
            >
              <Icon name="sparkles" size={13} />
              {t("Investigate")}
            </button>
            <button className="sm ghost" onClick={() => setEditing(true)}>
              {t("Edit")}
            </button>
          </div>
        )
      }
    >
      {editing ? (
        <CiStartForm v={v} onDone={() => setEditing(false)} />
      ) : (
        <div className="stack" style={{ gap: 8 }}>
          {s.how ? <Markdown className="md merge-notes" text={s.how} /> : <span className="small muted">{t("Not described yet. Investigate to have an agent read the workflows, or describe it yourself.")}</span>}
          <ul className="merge-rules">
            <li className="small">
              {t("Gate label")}: {s.gate_label ? <span className="mono">{s.gate_label}</span> : <span className="muted">{t("none: CI starts on push")}</span>}
            </li>
            {s.gate_jobs.length > 0 && (
              <li className="small">
                {t("Gate jobs (their failure means CI did not start)")}: <span className="mono">{s.gate_jobs.join(", ")}</span>
              </li>
            )}
            {s.summary_jobs.length > 0 && (
              <li className="small">
                {t("Summary jobs (never the failure)")}: <span className="mono">{s.summary_jobs.join(", ")}</span>
              </li>
            )}
            {s.optional_checks.length > 0 && (
              <li className="small">
                {t("Optional checks (may stay unpassed for a merge)")}: <span className="mono">{s.optional_checks.join(", ")}</span>
              </li>
            )}
            <li className="small muted">
              {t("Looked into when CI has not started after")} {s.start_minutes} {t("minutes, or still runs after")} {s.run_minutes}; {t("flakes are rerun up to")} {s.reruns} {t("times")}
            </li>
          </ul>
        </div>
      )}
      <ErrorBox error={investigate.error} />
    </Section>
  );
}

function CiStartForm({ v, onDone }: { v: MergeView; onDone: () => void }) {
  const t = useT();
  const toast = useToast();
  const d = null as Draft["draft"] | null;
  const s = v.ci_start;
  const [how, setHow] = useState(d?.how ?? s.how);
  const [label, setLabel] = useState(d ? d.gate_label : (s.gate_label ?? ""));
  const [gates, setGates] = useState((d?.gate_jobs ?? s.gate_jobs).join(", "));
  const [summaries, setSummaries] = useState((d?.summary_jobs ?? s.summary_jobs).join(", "));
  const [start, setStart] = useState(String(d?.start_minutes ?? s.start_minutes));
  const [run, setRun] = useState(String(d?.run_minutes ?? s.run_minutes));
  const [notes, setNotes] = useState(d?.merge_notes ?? v.rules.notes);
  const [optional, setOptional] = useState((d?.optional_checks ?? s.optional_checks).join(", "));
  const list = (x: string) => x.split(/[,\n]/).map((y) => y.trim()).filter(Boolean);
  const save = useAct(
    () =>
      api.put<Saved>(`/api/merge-schedule/${v.repo}/ci-start`, {
        how,
        gate_label: label.trim(),
        gate_jobs: list(gates),
        summary_jobs: list(summaries),
        start_minutes: Math.max(1, Number(start) || 5),
        run_minutes: Math.max(5, Number(run) || 180),
        merge_notes: notes,
        approvals: d?.approvals || null,
        optional_checks: list(optional),
        ready: d?.ready?.length ? d.ready : null,
      }),
    [["merge-schedule"]],
  );
  return (
    <div className="stack" style={{ gap: 8 }}>
      <label className="stack small" style={{ gap: 2 }}>
        {t("How CI starts, in plain words")}
        <textarea rows={4} value={how} onChange={(e) => setHow(e.target.value)} />
      </label>
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <label className="stack small" style={{ gap: 2, flex: "1 1 140px" }}>
          {t("Gate label")}
          <input value={label} placeholder="run-ci" onChange={(e) => setLabel(e.target.value)} />
        </label>
        <label className="stack small" style={{ gap: 2, flex: "0 1 120px" }}>
          {t("Start within (minutes)")}
          <input value={start} inputMode="numeric" onChange={(e) => setStart(e.target.value.replace(/\D/g, ""))} />
        </label>
        <label className="stack small" style={{ gap: 2, flex: "0 1 120px" }}>
          {t("Finish within (minutes)")}
          <input value={run} inputMode="numeric" onChange={(e) => setRun(e.target.value.replace(/\D/g, ""))} />
        </label>
      </div>
      <label className="stack small" style={{ gap: 2 }}>
        {t("Gate jobs (their failure means CI did not start)")}
        <input value={gates} placeholder="check-changes" onChange={(e) => setGates(e.target.value)} />
      </label>
      <label className="stack small" style={{ gap: 2 }}>
        {t("Summary jobs (never the failure)")}
        <input value={summaries} placeholder="ci-test-finish" onChange={(e) => setSummaries(e.target.value)} />
      </label>
      <label className="stack small" style={{ gap: 2 }}>
        {t("Optional checks (may stay unpassed for a merge)")}
        <input value={optional} placeholder="DCO" onChange={(e) => setOptional(e.target.value)} />
      </label>
      <label className="stack small" style={{ gap: 2 }}>
        {t("What the repository asks before a merge, beyond GitHub's rules")}
        <textarea rows={2} value={notes} onChange={(e) => setNotes(e.target.value)} />
      </label>
      <div className="row" style={{ gap: 8 }}>
        <button className="ghost right" onClick={onDone}>
          {t("Cancel")}
        </button>
        <button
          className="primary"
          disabled={save.isPending}
          onClick={() =>
            save.mutate(undefined, {
              onSuccess: (out) => {
                toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" });
                onDone();
              },
            })
          }
        >
          {save.isPending ? t("Saving…") : t("Save")}
        </button>
      </div>
      <ErrorBox error={save.error} />
    </div>
  );
}

function MergedList({ v }: { v: MergeView }) {
  const t = useT();
  return (
    <details className="card merge-details">
      <summary>
        <strong>{t("Merged lately")}</strong> <span className="muted small">({v.merged.length})</span>
      </summary>
      <div className="list">
        {v.merged.map((m) => (
          <div key={`${m.number}:${m.at}`} className="list-row merge-row">
            <Icon name="merge" size={14} />
            <Link to={prPath(v.repo, m.number)} className="merge-pr">
              <span className="mono muted">#{m.number}</span> <span className="merge-title">{m.title}</span>
            </Link>
            <span className="small muted right">
              <When at={m.at} />
            </span>
          </div>
        ))}
      </div>
    </details>
  );
}

function DescribeBox({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const [text, setText] = useState("");
  const describe = useAct((words: string) => api.post<{ event: string }>(`/api/merge-schedule/${v.repo}/describe`, { text: words }), [["merge-schedule"]]);
  return (
    <div className="stack" style={{ gap: 6 }}>
      <strong className="small">{t("Describe the rules in your words")}</strong>
      <textarea
        rows={3}
        value={text}
        placeholder={t("For example: schedulable once it has the approvals the branch needs and every comment is resolved; the action-required label does not block a merge; DCO may fail; rerun a flaky job twice, and every other failure once before it counts.")}
        onChange={(e) => setText(e.target.value)}
      />
      <div className="row" style={{ gap: 8 }}>
        <span className="small muted">{t("An agent turns your words into the settings below and shows them for you to save.")}</span>
        <button
          className="sm primary right"
          disabled={describe.isPending || text.trim().length < 3}
          onClick={() =>
            describe.mutate(text.trim(), {
              onSuccess: (out) => {
                setText("");
                toast({ title: t("Turning your words into rules"), body: t("The draft shows on this page when the agent is done."), icon: "sparkles", action: { label: t("Watch"), onClick: () => openJob(out.event) } });
              },
            })
          }
        >
          <Icon name="sparkles" size={13} />
          {t("Turn into rules")}
        </button>
      </div>
      <ErrorBox error={describe.error} />
    </div>
  );
}

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

function DraftRules({ v, draft }: { v: MergeView; draft: Draft }) {
  const t = useT();
  const toast = useToast();
  // A draft from an older version may lack a list: read it as empty, never crash.
  const raw = draft.draft;
  const d = {
    ...raw,
    ready: raw.ready ?? [],
    blocking_roles: raw.blocking_roles ?? [],
    optional_checks: raw.optional_checks ?? [],
    gate_jobs: raw.gate_jobs ?? [],
    summary_jobs: raw.summary_jobs ?? [],
    flake_patterns: raw.flake_patterns ?? [],
    preserve_trailers: raw.preserve_trailers ?? [],
    required_workflows: raw.required_workflows ?? [],
    resolve_kinds: raw.resolve_kinds ?? [],
    resolve_conflicts: raw.resolve_conflicts ?? v.merging.resolve.enabled,
    signoff_from_authors: raw.signoff_from_authors ?? v.merging.signoff_from_authors,
    arming_who: raw.arming_who ?? v.merging.arming_who,
  };
  const r = v.rules;
  const m = v.merging;
  const s = v.ci_start;
  const f = v.flaky;
  const labelOf = (role: string) => r.label_roles[role] ?? role;
  const list = (xs: string[]) => xs.join(", ") || "—";
  const conds = (xs: string[]) => xs.map((c) => conditionText(c, r, t)).reduce<React.ReactNode[]>((acc, x, i) => (i ? [...acc, "; ", x] : [x]), []);
  const judge = (x: string) => (x === "agent" ? t("flake patterns, then an agent's look") : t("flake patterns only"));
  const rows: { label: string; was: React.ReactNode; now: React.ReactNode; changed: boolean }[] = [
    { label: t("Schedulable when"), was: conds(r.ready), now: conds(d.ready), changed: !same([...r.ready].sort(), [...d.ready].sort()) },
    { label: t("Labels that hold a merge back"), was: list(r.blocking_roles.map(labelOf)), now: list(d.blocking_roles.map(labelOf)), changed: !same(r.blocking_roles, d.blocking_roles) },
    { label: t("Optional checks (may stay unpassed for a merge)"), was: list(s.optional_checks), now: list(d.optional_checks), changed: !same(s.optional_checks, d.optional_checks) },
    { label: t("Gate label"), was: s.gate_label || "—", now: d.gate_label || "—", changed: (s.gate_label || "") !== d.gate_label },
    { label: t("Gate jobs"), was: list(s.gate_jobs), now: list(d.gate_jobs), changed: !same(s.gate_jobs, d.gate_jobs) },
    { label: t("Summary jobs"), was: list(s.summary_jobs), now: list(d.summary_jobs), changed: !same(s.summary_jobs, d.summary_jobs) },
    { label: t("Start within (minutes)"), was: s.start_minutes, now: d.start_minutes, changed: s.start_minutes !== d.start_minutes },
    { label: t("Finish within (minutes)"), was: s.run_minutes, now: d.run_minutes, changed: s.run_minutes !== d.run_minutes },
    { label: t("A flake is judged by"), was: judge(f.diagnose), now: judge(d.diagnose), changed: f.diagnose !== d.diagnose },
    { label: t("Reruns of a flake per commit"), was: f.max_reruns, now: d.max_reruns, changed: f.max_reruns !== d.max_reruns },
    { label: t("Seconds between reruns"), was: f.backoff_seconds, now: d.backoff_seconds, changed: f.backoff_seconds !== d.backoff_seconds },
    { label: t("Reruns of any other failure first"), was: f.rerun_unknown, now: d.rerun_unknown, changed: f.rerun_unknown !== d.rerun_unknown },
    { label: t("Look for the root cause"), was: f.root_cause ? t("yes") : t("no"), now: d.root_cause ? t("yes") : t("no"), changed: f.root_cause !== d.root_cause },
    {
      label: t("Flake patterns"),
      was: list(f.patterns.map((p) => p.id)),
      now: list(d.flake_patterns.map((p) => p.id)),
      changed: !same(
        f.patterns.map((p) => [p.id, p.pattern, p.category]),
        d.flake_patterns.map((p) => [p.id, p.pattern, p.category]),
      ),
    },
    { label: t("Merges with"), was: r.method, now: d.merge_method, changed: r.method !== d.merge_method },
    { label: t("Commit subject"), was: r.subject, now: d.subject, changed: r.subject !== d.subject },
    { label: t("Trailers a squash keeps"), was: list(r.preserve_trailers), now: list(d.preserve_trailers), changed: !same(r.preserve_trailers, d.preserve_trailers) },
    { label: t("Merges the base in before merging"), was: r.update_branch ? t("yes") : t("no"), now: d.update_branch ? t("yes") : t("no"), changed: r.update_branch !== d.update_branch },
    { label: t("How many run their CI at once"), was: v.parallel, now: d.parallel, changed: v.parallel !== d.parallel },
    { label: t("Workflows that must pass"), was: list(r.required_workflows), now: list(d.required_workflows), changed: !same(r.required_workflows, d.required_workflows) },
    { label: t("A cancelled job counts as a failure"), was: r.cancelled_is_failure ? t("yes") : t("no"), now: d.cancelled_is_failure ? t("yes") : t("no"), changed: r.cancelled_is_failure !== d.cancelled_is_failure },
    { label: t("Resolve minor conflicts with the base"), was: m.resolve.enabled ? t("yes") : t("no"), now: d.resolve_conflicts ? t("yes") : t("no"), changed: m.resolve.enabled !== d.resolve_conflicts },
    {
      label: t("Kinds of conflict it resolves"),
      was: list(m.resolve.kinds.filter((k) => k.enabled).map((k) => k.name)),
      now: list(d.resolve_kinds.filter((k) => k.enabled).map((k) => k.name)),
      changed: !same(
        m.resolve.kinds.map((k) => [k.name, k.paths, k.description, k.enabled]),
        d.resolve_kinds.map((k) => [k.name, k.paths, k.description, k.enabled]),
      ),
    },
    { label: t("Sign off for the authors when no commit is signed off"), was: m.signoff_from_authors ? t("yes") : t("no"), now: d.signoff_from_authors ? t("yes") : t("no"), changed: m.signoff_from_authors !== d.signoff_from_authors },
    { label: t("Who may schedule"), was: t(WHO[m.arming_who] ?? m.arming_who), now: t(WHO[d.arming_who] ?? d.arming_who), changed: m.arming_who !== d.arming_who },
    { label: t("How CI starts"), was: s.how ? t("described") : "—", now: d.how ? t("described anew, below") : "—", changed: (s.how || "") !== d.how },
    { label: t("Before merging"), was: r.notes || "—", now: d.merge_notes || "—", changed: (r.notes || "") !== d.merge_notes },
  ];
  const changed = rows.filter((x) => x.changed);
  const save = useAct(() => api.post<Saved>(`/api/merge-schedule/${v.repo}/draft/apply`), [["merge-schedule"]]);
  const discard = useAct(() => api.del(`/api/merge-schedule/${v.repo}/draft`), [["merge-schedule"]]);
  return (
    <Section
      title={t("Draft rules")}
      hint={`${draft.source === "words" ? t("from your words") : t("from an investigation")} · ${draft.by}`}
      aside={
        <span className="small muted">
          <When at={draft.at} />
        </span>
      }
    >
      <div className="stack" style={{ gap: 10 }}>
        {draft.words && <blockquote className="small merge-words">{draft.words}</blockquote>}
        {changed.length === 0 ? (
          <span className="small muted">{t("It changes nothing: the settings already say this.")}</span>
        ) : (
          <table className="merge-diff small">
            <thead>
              <tr>
                <th>{t("Setting")}</th>
                <th>{t("Now")}</th>
                <th>{t("Draft")}</th>
              </tr>
            </thead>
            <tbody>
              {changed.map((x) => (
                <tr key={x.label}>
                  <td>{x.label}</td>
                  <td className="muted">{x.was}</td>
                  <td>
                    <strong>{x.now}</strong>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {(s.how || "") !== d.how && d.how && <Markdown className="md merge-notes" text={d.how} />}
        {(draft.dropped ?? []).length > 0 && (
          <span className="small muted">
            {t("Left out, as the repository does not have them")}: {draft.dropped.join("; ")}
          </span>
        )}
        {v.can_configure && (
          <div className="row" style={{ gap: 8 }}>
            <button className="sm ghost" disabled={discard.isPending} onClick={() => discard.mutate(undefined)}>
              {t("Discard")}
            </button>
            <button
              className="sm primary right"
              disabled={save.isPending || changed.length === 0}
              onClick={() =>
                save.mutate(undefined, {
                  onSuccess: (out) => toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" }),
                })
              }
            >
              {t("Save these rules")}
            </button>
          </div>
        )}
        <ErrorBox error={save.error || discard.error} />
      </div>
    </Section>
  );
}

const WHO: Record<string, string> = {
  write: "anyone with write access",
  maintain: "people with maintain access",
  admin: "admins",
  codeowners: "code owners of the PR's files",
};

const METHODS = ["squash", "merge", "rebase"] as const;

const csv = (x: string) =>
  x
    .split(/[,\n]/)
    .map((y) => y.trim())
    .filter(Boolean);

/** A date-time as a ``datetime-local`` input shows it, in the viewer's time zone. */
function localInput(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const off = d.getTimezoneOffset() * 60_000;
  return new Date(d.getTime() - off).toISOString().slice(0, 16);
}

/** How the repository's scheduled PRs merge: every setting, edited in place. */
function MergingCard({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const m = v.merging;
  const [editing, setEditing] = useState(false);
  const [method, setMethod] = useState(m.method);
  const [subject, setSubject] = useState(m.subject);
  const [trailers, setTrailers] = useState(m.preserve_trailers.join(", "));
  const [signoff, setSignoff] = useState(m.signoff_from_authors);
  const [updateBranch, setUpdateBranch] = useState(m.update_branch);
  const [parallel, setParallel] = useState(String(m.parallel));
  const [approvals, setApprovals] = useState(String(m.approvals));
  const [workflows, setWorkflows] = useState(m.required_workflows.join(", "));
  const [cancelled, setCancelled] = useState(m.cancelled_is_failure);
  const [who, setWho] = useState(m.arming_who);
  const [freezes, setFreezes] = useState<Freeze[]>(m.freezes);
  const reset = () => {
    setMethod(m.method);
    setSubject(m.subject);
    setTrailers(m.preserve_trailers.join(", "));
    setSignoff(m.signoff_from_authors);
    setUpdateBranch(m.update_branch);
    setParallel(String(m.parallel));
    setApprovals(String(m.approvals));
    setWorkflows(m.required_workflows.join(", "));
    setCancelled(m.cancelled_is_failure);
    setWho(m.arming_who);
    setFreezes(m.freezes);
  };
  const save = useAct((body: Record<string, unknown>) => api.put<Saved>(`/api/merge-schedule/${v.repo}/merging`, body), [["merge-schedule"]]);
  const done = (out: Saved) => {
    toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), body: out.applied ? undefined : out.reason || undefined, icon: out.applied ? "check" : "inbox" });
    setEditing(false);
  };
  const methods = m.methods?.length ? m.methods : [...METHODS];
  const yes = (b: boolean) => (b ? t("yes") : t("no"));
  return (
    <Section
      title={t("How it merges")}
      hint={t("How a scheduled PR merges once its CI passed")}
      aside={
        v.can_configure &&
        !editing && (
          <button className="sm ghost" onClick={() => (reset(), setEditing(true))}>
            {t("Edit")}
          </button>
        )
      }
    >
      {m.warnings.length > 0 && (
        <div className="stack" style={{ gap: 6, marginBottom: 10 }}>
          {m.warnings.map((w) => (
            <span key={w} className="small merge-finding" style={{ color: "var(--warn)" }}>
              <Icon name="alert" size={12} /> {t(w)}
            </span>
          ))}
        </div>
      )}
      {editing ? (
        <div className="stack" style={{ gap: 8 }}>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <label className="stack small" style={{ gap: 2, flex: "0 1 140px" }}>
              {t("Merge method")}
              <select value={method} onChange={(e) => setMethod(e.target.value)}>
                {methods.map((x) => (
                  <option key={x} value={x}>
                    {x}
                  </option>
                ))}
              </select>
            </label>
            <label className="stack small" style={{ gap: 2, flex: "1 1 200px" }}>
              {t("Commit subject")}
              <input className="mono" value={subject} placeholder="{title} (#{number})" onChange={(e) => setSubject(e.target.value)} />
            </label>
          </div>
          <label className="stack small" style={{ gap: 2 }}>
            {t("Trailers a squash keeps from the PR's commits")}
            <input className="mono" value={trailers} placeholder="Signed-off-by, Co-authored-by" onChange={(e) => setTrailers(e.target.value)} />
          </label>
          <label className="row small" style={{ gap: 8, alignItems: "flex-start", flexWrap: "nowrap" }}>
            <input type="checkbox" checked={signoff} onChange={(e) => setSignoff(e.target.checked)} />
            <span style={{ flex: 1 }}>
              {t("When no commit is signed off, sign the squash off in the name of the PR's commit authors")}
              <span className="muted"> {t("(the line certifies the Developer Certificate of Origin for them)")}</span>
            </span>
          </label>
          <label className="row small" style={{ gap: 8 }}>
            <input type="checkbox" checked={updateBranch} onChange={(e) => setUpdateBranch(e.target.checked)} />
            {t("Merge the base in before CI runs, even where GitHub does not require PRs to be up to date (then one at a time)")}
          </label>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <label className="stack small" style={{ gap: 2, flex: "1 1 150px" }}>
              {t("How many run their CI at once (when PRs need not be up to date)")}
              <input value={parallel} inputMode="numeric" onChange={(e) => setParallel(e.target.value.replace(/\D/g, ""))} />
            </label>
            <label className="stack small" style={{ gap: 2, flex: "1 1 150px" }}>
              {t("Approvals the repository asks for (at least GitHub's)")}
              <input value={approvals} inputMode="numeric" onChange={(e) => setApprovals(e.target.value.replace(/\D/g, ""))} />
            </label>
            <label className="stack small" style={{ gap: 2, flex: "1 1 150px" }}>
              {t("Who may schedule")}
              <select value={who} onChange={(e) => setWho(e.target.value)}>
                {Object.entries(WHO).map(([k, label]) => (
                  <option key={k} value={k}>
                    {t(label)}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <label className="stack small" style={{ gap: 2 }}>
            {t("Workflows that must pass, besides the checks GitHub requires")}
            <input value={workflows} placeholder="CI Test" onChange={(e) => setWorkflows(e.target.value)} />
          </label>
          <label className="row small" style={{ gap: 8 }}>
            <input type="checkbox" checked={cancelled} onChange={(e) => setCancelled(e.target.checked)} />
            {t("A cancelled job counts as a failure")}
          </label>
          <div className="stack" style={{ gap: 6 }}>
            <span className="small">{t("Merge freezes (nothing merges while one lasts)")}</span>
            {freezes.map((f, i) => (
              <div key={i} className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                <input type="datetime-local" value={localInput(f.start)} onChange={(e) => setFreezes(freezes.map((x, j) => (j === i ? { ...x, start: new Date(e.target.value).toISOString() } : x)))} />
                <input type="datetime-local" value={localInput(f.end)} onChange={(e) => setFreezes(freezes.map((x, j) => (j === i ? { ...x, end: new Date(e.target.value).toISOString() } : x)))} />
                <input style={{ flex: "1 1 120px" }} value={f.reason} placeholder={t("Why")} onChange={(e) => setFreezes(freezes.map((x, j) => (j === i ? { ...x, reason: e.target.value } : x)))} />
                <button className="sm ghost" onClick={() => setFreezes(freezes.filter((_, j) => j !== i))}>
                  {t("Remove")}
                </button>
              </div>
            ))}
            <div>
              <button
                className="sm ghost"
                onClick={() => {
                  const start = new Date();
                  setFreezes([...freezes, { start: start.toISOString(), end: new Date(start.getTime() + 86_400_000).toISOString(), reason: "" }]);
                }}
              >
                <Icon name="plus" size={13} />
                {t("Add a freeze")}
              </button>
            </div>
          </div>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <button
              className="sm ghost"
              disabled={save.isPending}
              title={t("Nothing merges through the schedule while it is off; scheduled PRs stay scheduled")}
              onClick={() => {
                if (window.confirm(t("Turn merge scheduling off for this repository?"))) save.mutate({ enabled: false }, { onSuccess: done });
              }}
            >
              {t("Turn merge scheduling off")}
            </button>
            <button className="sm ghost right" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
            <button
              className="sm primary"
              disabled={save.isPending}
              onClick={() =>
                save.mutate(
                  {
                    method,
                    subject,
                    preserve_trailers: csv(trailers),
                    signoff_from_authors: signoff,
                    update_branch: updateBranch,
                    parallel: Math.min(20, Math.max(1, Number(parallel) || m.parallel)),
                    approvals: Math.min(20, Math.max(0, Number(approvals) || 0)),
                    required_workflows: csv(workflows),
                    cancelled_is_failure: cancelled,
                    arming_who: who,
                    freezes,
                  },
                  { onSuccess: done },
                )
              }
            >
              {save.isPending ? t("Saving…") : t("Save")}
            </button>
          </div>
          <ErrorBox error={save.error} />
        </div>
      ) : (
        <ul className="merge-rules">
          <li className="small">
            {t("Merges with")} <strong>{m.method}</strong>
            {m.methods && <span className="muted"> ({t("allowed")}: {m.methods.join(", ") || t("none")})</span>}
            {m.merge_queue && <span className="muted">; {t("through GitHub's merge queue")}</span>}
          </li>
          <li className="small">
            {t("Commit subject")}: <span className="mono">{m.subject}</span>
          </li>
          <li className="small">
            {t("Trailers a squash keeps")}: <span className="mono">{m.preserve_trailers.join(", ") || "—"}</span>
          </li>
          <li className="small">
            {t("Sign off for the authors when no commit is signed off")}: <strong>{yes(m.signoff_from_authors)}</strong>
          </li>
          <li className="small">
            {t("Merges the base in before CI")}: <strong>{m.requires_up_to_date ? t("yes, GitHub requires PRs to be up to date") : m.update_branch ? t("yes, always") : t("only when it is behind and GitHub requires it")}</strong>
          </li>
          <li className="small">
            {t("How many run their CI at once")}: <strong>{m.requires_up_to_date || m.update_branch ? t("one at a time") : m.parallel}</strong>
          </li>
          <li className="small">
            {t("Approvals the repository asks for")}: <strong>{m.approvals}</strong>
            {m.approvals_required != null && <span className="muted"> ({t("GitHub requires")} {m.approvals_required})</span>}
          </li>
          <li className="small">
            {t("Workflows that must pass")}: <span className="mono">{m.required_workflows.join(", ") || "—"}</span>
          </li>
          <li className="small">
            {t("A cancelled job counts as a failure")}: <strong>{yes(m.cancelled_is_failure)}</strong>
          </li>
          <li className="small">
            {t("Who may schedule")}: <strong>{t(WHO[m.arming_who] ?? m.arming_who)}</strong> <span className="muted">({t("among people with merge-schedule permission")})</span>
          </li>
          <li className="small">
            {t("Merge freezes")}:{" "}
            {m.freezes.length === 0 ? (
              <span className="muted">{t("none")}</span>
            ) : (
              m.freezes.map((f) => (
                <span key={f.start} className="muted">
                  {new Date(f.start).toLocaleString()} – {new Date(f.end).toLocaleString()}
                  {f.reason && ` (${f.reason})`};{" "}
                </span>
              ))
            )}
          </li>
        </ul>
      )}
    </Section>
  );
}

/** Whether the schedule fixes a scheduled PR whose CI fails only on static checks. */
function LintFixCard({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const f = v.merging.fix;
  const [editing, setEditing] = useState(false);
  const [enabled, setEnabled] = useState(f.enabled);
  const [lines, setLines] = useState(String(f.max_lines));
  const save = useAct((body: Record<string, unknown>) => api.put<Saved>(`/api/merge-schedule/${v.repo}/merging`, body), [["merge-schedule"]]);
  const max = Number(lines);
  return (
    <Section
      title={t("Lint failures")}
      hint={t("Whether the schedule fixes what linters, formatters, and type checkers report")}
      aside={
        v.can_configure &&
        !editing && (
          <button
            className="sm ghost"
            onClick={() => {
              setEnabled(f.enabled);
              setLines(String(f.max_lines));
              setEditing(true);
            }}
          >
            {t("Edit")}
          </button>
        )
      }
    >
      {editing ? (
        <div className="stack" style={{ gap: 8 }}>
          <label className="row small" style={{ gap: 8 }}>
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            {t("Fix them by itself, with an agent, pushed as the maintainer who scheduled the PR")}
          </label>
          <label className="row small" style={{ gap: 8 }}>
            {t("At most this many changed lines")}
            <input type="number" min={1} max={1000} style={{ width: 90 }} value={lines} onChange={(e) => setLines(e.target.value)} />
          </label>
          <div className="row" style={{ gap: 8 }}>
            <button className="sm ghost right" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
            <button
              className="sm primary"
              disabled={save.isPending || !(max >= 1 && max <= 1000)}
              onClick={() =>
                save.mutate(
                  { fix: { enabled, max_lines: max } },
                  {
                    onSuccess: (out) => {
                      toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" });
                      setEditing(false);
                    },
                  },
                )
              }
            >
              {t("Save")}
            </button>
          </div>
          <ErrorBox error={save.error} />
        </div>
      ) : (
        <div className="stack" style={{ gap: 6 }}>
          {v.resolve_all && (
            <span className="small">
              <Icon name="check" size={12} />{" "}
              {t("Automatically resolve all PR issues is on: CI failures confirmed to be caused by this PR are fixed automatically (up to 120 lines within the PR's scope; flaky/external failures are skipped, and larger or out-of-scope fixes wait under Approvals).")}
            </span>
          )}
          <span className="small">
            {f.enabled ? (
              <>
                <Icon name="check" size={12} />{" "}
                {t("On its turn, a scheduled PR whose CI fails only on static checks gets an agent's fix at once; it is pushed as the maintainer who scheduled it when it changes only the files the checks name, in at most")} {f.max_lines}{" "}
                {t("lines. Any other fix waits under Approvals, and the PR goes to the failure lane.")}
              </>
            ) : (
              <span className="muted">{t("Off: a scheduled PR whose lint fails goes to the failure lane for a person.")}</span>
            )}
          </span>
        </div>
      )}
    </Section>
  );
}

/** Which conflicts with the base the schedule resolves by itself, and how. */
function ConflictsCard({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const r = v.merging.resolve;
  const [editing, setEditing] = useState(false);
  const [enabled, setEnabled] = useState(r.enabled);
  const [union, setUnion] = useState(r.union_only);
  const [kinds, setKinds] = useState<(ResolveKind & { pathsText: string })[]>([]);
  const start = () => {
    setEnabled(r.enabled);
    setUnion(r.union_only);
    setKinds(r.kinds.map((k) => ({ ...k, pathsText: k.paths.join(", ") })));
    setEditing(true);
  };
  const save = useAct((body: Record<string, unknown>) => api.put<Saved>(`/api/merge-schedule/${v.repo}/merging`, body), [["merge-schedule"]]);
  const edit = (i: number, patch: Partial<ResolveKind & { pathsText: string }>) => setKinds(kinds.map((k, j) => (j === i ? { ...k, ...patch } : k)));
  return (
    <Section
      title={t("Conflicts with the base")}
      hint={t("Which conflicts the schedule resolves by itself on a PR's turn")}
      aside={
        v.can_configure &&
        !editing && (
          <button className="sm ghost" onClick={start}>
            {t("Edit")}
          </button>
        )
      }
    >
      {editing ? (
        <div className="stack" style={{ gap: 8 }}>
          <label className="row small" style={{ gap: 8 }}>
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            {t("Resolve minor conflicts by itself, with an agent, pushed as the maintainer who scheduled the PR")}
          </label>
          <label className="row small" style={{ gap: 8 }}>
            <input type="checkbox" checked={union} onChange={(e) => setUnion(e.target.checked)} />
            {t("Only resolutions that combine both sides: no word neither side has, nothing either side added dropped")}
          </label>
          {kinds.map((k, i) => (
            <div key={i} className="stack merge-draft" style={{ gap: 6 }}>
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <input type="checkbox" checked={k.enabled} aria-label={t("Resolve this kind")} onChange={(e) => edit(i, { enabled: e.target.checked })} />
                <input className="mono" style={{ flex: "0 1 160px" }} value={k.name} placeholder="docs" onChange={(e) => edit(i, { name: e.target.value.toLowerCase().replace(/[^a-z0-9_-]/g, "") })} />
                <button className="sm ghost right" onClick={() => setKinds(kinds.filter((_, j) => j !== i))}>
                  {t("Remove")}
                </button>
              </div>
              <label className="stack small" style={{ gap: 2 }}>
                {t("Files (glob patterns: * within a folder, ** across folders)")}
                <input className="mono" value={k.pathsText} placeholder="**/*.md, docs/**/*.rst" onChange={(e) => edit(i, { pathsText: e.target.value })} />
              </label>
              <label className="stack small" style={{ gap: 2 }}>
                {t("Which conflicts in them count, and how to resolve them")}
                <textarea rows={2} value={k.description} onChange={(e) => edit(i, { description: e.target.value })} />
              </label>
            </div>
          ))}
          <div className="row" style={{ gap: 8 }}>
            <button className="sm ghost" onClick={() => setKinds([...kinds, { name: "", paths: [], pathsText: "", description: "", enabled: true }])}>
              <Icon name="plus" size={13} />
              {t("Add a kind")}
            </button>
            <button className="sm ghost right" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
            <button
              className="sm primary"
              disabled={save.isPending || kinds.some((k) => !k.name || !csv(k.pathsText).length)}
              onClick={() =>
                save.mutate(
                  { resolve: { enabled, union_only: union, kinds: kinds.map(({ pathsText, ...k }) => ({ ...k, paths: csv(pathsText) })) } },
                  {
                    onSuccess: (out) => {
                      toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" });
                      setEditing(false);
                    },
                  },
                )
              }
            >
              {t("Save")}
            </button>
          </div>
          <ErrorBox error={save.error} />
        </div>
      ) : (
        <div className="stack" style={{ gap: 8 }}>
          {v.resolve_all && (
            <span className="small">
              <Icon name="check" size={12} />{" "}
              {t("Automatically resolve all PR issues is on: every conflict with the base (except agent instruction files) is resolved without the file-kind or union-only limits below.")}
            </span>
          )}
          <span className="small">
            {r.enabled ? (
              <>
                <Icon name="check" size={12} /> {t("On its turn, a scheduled PR that conflicts with the base gets an agent's resolution when every conflicted file is of a kind below; it is pushed as the maintainer who scheduled it. Any other conflict goes to the failure lane for a person.")}
              </>
            ) : (
              <span className="muted">{t("Off: a scheduled PR that conflicts with the base goes to the failure lane for a person.")}</span>
            )}
          </span>
          {r.enabled && <span className="small muted">{r.union_only ? t("Only resolutions that combine both sides are pushed.") : t("The agent's judgment of the kind decides alone.")}</span>}
          <ul className="merge-rules">
            {r.kinds.map((k) => (
              <li key={k.name} className="small" style={{ opacity: k.enabled ? 1 : 0.55 }}>
                <strong>{k.name}</strong>
                {!k.enabled && <span className="muted"> ({t("off")})</span>}: <span className="mono">{k.paths.join(", ")}</span>
                {k.description && <div className="muted">{k.description}</div>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </Section>
  );
}

function FlakyCard({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const f = v.flaky;
  const [editing, setEditing] = useState(false);
  const [diagnose, setDiagnose] = useState(f.diagnose);
  const [maxReruns, setMaxReruns] = useState(String(f.max_reruns));
  const [backoff, setBackoff] = useState(String(f.backoff_seconds));
  const [unknown, setUnknown] = useState(String(f.rerun_unknown));
  const [rootCause, setRootCause] = useState(f.root_cause);
  const [adding, setAdding] = useState(false);
  const [pid, setPid] = useState("");
  const [pattern, setPattern] = useState("");
  const [category, setCategory] = useState<"flaky" | "infra">("flaky");
  const [description, setDescription] = useState("");
  const done = (out: Saved) => toast({ title: out.applied ? t("Saved") : t("Proposed to the maintainers"), icon: out.applied ? "check" : "inbox" });
  const save = useAct(
    () =>
      api.put<Saved>(`/api/merge-schedule/${v.repo}/flaky`, {
        diagnose,
        max_reruns: Math.min(10, Number(maxReruns) || 0),
        backoff_seconds: Math.max(0, Number(backoff) || 0),
        rerun_unknown: Math.min(5, Number(unknown) || 0),
        root_cause: rootCause,
      }),
    [["merge-schedule"]],
  );
  const own = f.patterns.filter((p) => p.own);
  const dismiss = useAct((sid: string) => api.del(`/api/merge-schedule/${v.repo}/suggestions/${encodeURIComponent(sid)}`), [["merge-schedule"]]);
  const patterns = useAct((next: Pattern[]) => api.put<Saved>(`/api/merge-schedule/${v.repo}/flake-patterns`, { patterns: next.map(({ id, pattern, category, description }) => ({ id, pattern, category, description })) }), [["merge-schedule"]]);
  return (
    <Section
      title={t("Flaky tests and reruns")}
      hint={t("How a failed job of a scheduled PR, or one someone asks about, is judged and run again")}
      aside={
        v.can_configure &&
        !editing && (
          <button className="sm ghost" onClick={() => setEditing(true)}>
            {t("Edit")}
          </button>
        )
      }
    >
      {editing ? (
        <div className="stack" style={{ gap: 8 }}>
          <label className="stack small" style={{ gap: 2 }}>
            {t("A flake is judged by")}
            <select value={diagnose} onChange={(e) => setDiagnose(e.target.value as "agent" | "patterns")}>
              <option value="agent">{t("flake patterns, then an agent's look")}</option>
              <option value="patterns">{t("flake patterns only")}</option>
            </select>
          </label>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <label className="stack small" style={{ gap: 2, flex: "1 1 140px" }}>
              {t("Reruns of a flake per commit")}
              <input value={maxReruns} inputMode="numeric" onChange={(e) => setMaxReruns(e.target.value.replace(/\D/g, ""))} />
            </label>
            <label className="stack small" style={{ gap: 2, flex: "1 1 140px" }}>
              {t("Seconds between reruns")}
              <input value={backoff} inputMode="numeric" onChange={(e) => setBackoff(e.target.value.replace(/\D/g, ""))} />
            </label>
            <label className="stack small" style={{ gap: 2, flex: "1 1 140px" }}>
              {t("Reruns of any other failure first")}
              <input value={unknown} inputMode="numeric" onChange={(e) => setUnknown(e.target.value.replace(/\D/g, ""))} />
            </label>
          </div>
          <label className="row small" style={{ gap: 8 }}>
            <input type="checkbox" checked={rootCause} onChange={(e) => setRootCause(e.target.checked)} />
            {t("Look for the root cause of a real failure (an agent reads the PR's code)")}
          </label>
          <div className="row" style={{ gap: 8 }}>
            <button className="sm ghost right" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
            <button className="sm primary" disabled={save.isPending} onClick={() => save.mutate(undefined, { onSuccess: (out) => (done(out), setEditing(false)) })}>
              {t("Save")}
            </button>
          </div>
          <ErrorBox error={save.error} />
        </div>
      ) : (
        <ul className="merge-rules">
          <li className="small">
            {t("A flake is judged by")}: <strong>{f.diagnose === "agent" ? t("flake patterns, then an agent's look") : t("flake patterns only")}</strong>
          </li>
          <li className="small">
            {t("Reruns of a flake per commit")}: <strong>{f.max_reruns}</strong>, {f.backoff_seconds} {t("seconds apart")}
          </li>
          <li className="small">
            {t("Reruns of any other failure first")}: <strong>{f.rerun_unknown}</strong>
          </li>
          <li className="small">
            {t("Look for the root cause")}: <strong>{f.root_cause ? t("yes") : t("no")}</strong>
          </li>
        </ul>
      )}
      <div className="stack" style={{ gap: 6, marginTop: 12 }}>
        <div className="row" style={{ gap: 8 }}>
          <strong className="small">{t("Flake patterns")}</strong>
          <span className="small muted">({f.patterns.length})</span>
          {v.can_configure && !adding && (
            <button className="sm ghost right" onClick={() => setAdding(true)}>
              <Icon name="plus" size={13} />
              {t("Add")}
            </button>
          )}
        </div>
        {adding && (
          <div className="stack merge-draft" style={{ gap: 6 }}>
            <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
              <input style={{ flex: "1 1 120px" }} value={pid} placeholder={t("id, such as hub-timeout")} onChange={(e) => setPid(e.target.value)} />
              <select value={category} onChange={(e) => setCategory(e.target.value as "flaky" | "infra")}>
                <option value="flaky">{t("flaky")}</option>
                <option value="infra">{t("the runner's")}</option>
              </select>
            </div>
            <input className="mono" value={pattern} placeholder="ReadTimeoutError: HTTPSConnectionPool\(host='huggingface.co'" onChange={(e) => setPattern(e.target.value)} />
            <input value={description} placeholder={t("What it is")} onChange={(e) => setDescription(e.target.value)} />
            <div className="row" style={{ gap: 8 }}>
              <button className="sm ghost right" onClick={() => setAdding(false)}>
                {t("Cancel")}
              </button>
              <button
                className="sm primary"
                disabled={patterns.isPending || !pid.trim() || !pattern.trim()}
                onClick={() =>
                  patterns.mutate([...own, { id: pid.trim(), pattern, category, description }], {
                    onSuccess: (out) => {
                      done(out);
                      setAdding(false);
                      setPid("");
                      setPattern("");
                      setDescription("");
                    },
                  })
                }
              >
                {t("Save")}
              </button>
            </div>
          </div>
        )}
        {f.suggestions.length > 0 && (
          <div className="stack merge-draft" style={{ gap: 6 }}>
            <span className="small">
              <Icon name="sparkles" size={12} /> {t("Learned from failures marked flaky")}
            </span>
            {f.suggestions.map((g) => (
              <div key={g.id} className="list-row merge-row">
                <div className="stack merge-main">
                  <span className="small">
                    <strong>{g.id}</strong> <span className="muted">· {g.from} · {t("marked by")} {g.by}</span>
                  </span>
                  <code className="small mono" style={{ overflowWrap: "anywhere" }}>
                    {g.pattern}
                  </code>
                  {g.description && <span className="small muted">{g.description}</span>}
                </div>
                {v.can_arrange && (
                  <div className="row merge-actions">
                    <button
                      className="sm primary"
                      disabled={patterns.isPending}
                      onClick={() =>
                        patterns.mutate([...own, { id: g.id, pattern: g.pattern, category: g.category, description: g.description }], {
                          onSuccess: (out) => {
                            done(out);
                            dismiss.mutate(g.id);
                          },
                        })
                      }
                    >
                      {t("Add")}
                    </button>
                    <button className="sm ghost" disabled={dismiss.isPending} onClick={() => dismiss.mutate(g.id)}>
                      {t("Dismiss")}
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
        {f.patterns.length === 0 ? (
          <span className="small muted">{t("No flake patterns yet.")}</span>
        ) : (
          <div className="list">
            {f.patterns.map((p) => (
              <div key={p.id} className="list-row merge-row">
                <div className="stack merge-main">
                  <span className="small">
                    <strong>{p.id}</strong> <span className="muted">· {p.category === "infra" ? t("the runner's") : t("flaky")}</span>
                    {!p.own && <span className="muted"> · {t("from a pack")}</span>}
                  </span>
                  <code className="small mono" style={{ overflowWrap: "anywhere" }}>
                    {p.pattern}
                  </code>
                  {p.description && <span className="small muted">{p.description}</span>}
                </div>
                {v.can_configure && p.own && (
                  <button className="sm ghost" disabled={patterns.isPending} onClick={() => patterns.mutate(own.filter((x) => x.id !== p.id), { onSuccess: done })}>
                    {t("Remove")}
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
        <ErrorBox error={patterns.error} />
      </div>
    </Section>
  );
}

/** A merge blocked on a scope the service's GitHub sign-in lacks: its owner approves
 * the scope on GitHub with a one-time code, as the service's account, and the blocked
 * PRs merge. */
function ScopeBanner({ v }: { v: MergeView }) {
  const t = useT();
  const toast = useToast();
  const ask = useAct(() => api.post(`/api/merge-schedule/${v.repo}/scope`), [["merge-schedule"]]);
  // Only the service's own sign-in: a person's lacking it signs in to the dashboard again.
  const blocked = v.scheduled.some((s) => s.phase === "blocked" && s.blocked_on === "workflow_scope");
  const r = v.scope_request;
  if (r?.state === "pending" && r.code && r.url) {
    return (
      <section className="card merge-controls" style={{ borderColor: "var(--warn)" }}>
        <span className="stack" style={{ gap: 6 }}>
          <strong className="small">{t("Give the service's GitHub sign-in the workflow scope")}</strong>
          <span className="small">
            {t("Open")}{" "}
            <a href={r.url} target="_blank" rel="noreferrer">
              {r.url}
            </a>{" "}
            {t("signed in to GitHub as")} <strong>{r.login}</strong>, {t("enter this code, and approve:")}{" "}
            <code className="mono" style={{ fontSize: 16 }}>
              {r.code}
            </code>
          </span>
          <span className="small muted">{t("The PRs it blocks merge once you approve; the service reads its sign-in again by itself.")}</span>
        </span>
      </section>
    );
  }
  if (r?.state === "pending") {
    return <span className="small merge-finding">{t("The service's GitHub sign-in waits for its owner to approve the workflow scope.")}</span>;
  }
  if (!blocked) return r?.state === "done" ? <span className="small muted">{t("The service's GitHub sign-in has the workflow scope now.")}</span> : null;
  return (
    <section className="card merge-controls" style={{ borderColor: "var(--warn)" }}>
      <span className="stack" style={{ gap: 6, flex: 1 }}>
        <strong className="small">{t("A merge waits for the workflow scope")}</strong>
        <span className="small muted">
          {r?.state === "failed" ? `${t("The last request was not approved in time.")} ` : ""}
          {t("GitHub merges a PR that changes a workflow file only for a sign-in with the workflow scope.")}
        </span>
      </span>
      {r?.owner !== false && (
        <button
          className="sm primary"
          disabled={ask.isPending}
          onClick={() => ask.mutate(undefined, { onError: (e) => toast({ title: t("Not started"), body: String((e as Error).message), icon: "x" }) })}
        >
          {t("Ask for the workflow scope")}
        </button>
      )}
    </section>
  );
}
