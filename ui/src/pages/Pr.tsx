// One PR: what it is, what the service did and plans to do, its internal priority (with
// an override), and whether it can merge. The agent opened here talks about this PR.

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { api, type CiObservation, type Evaluation, type Me, type PrDetail, type QuickQuality, type ReviewQuality, type ReviewStart, type RootCause, type RunCiPlan } from "../api";
import { agentName, useAgentChoice, useAgentOptions } from "../agentPicker";
import {
  Empty,
  ErrorBox,
  Labels,
  PageHead,
  Pre,
  prPath,
  Quality,
  QUALITY_BANDS,
  QualityChecks,
  qualityLabel,
  plainText,
  qualityStale,
  reasonIn,
  showsQuick,
  Section,
  Status,
  Tier,
  timeOf,
  useAct,
  When,
} from "../components";
import { evaluationToast, qualityToast, REVIEW_STATES, usePrs, useReevaluate, useScoreQuality } from "../data";
import { useLang, useT } from "../i18n";
import { Icon } from "../icons";
import { Markdown } from "../markdown";
import { CommentOnDiff, parseDiff, usePrDiff } from "../diffview";
import { DataTable, ListToolbar, useList, type Column } from "../list";
import { ApproveButton, FixForm, MergeBaseButton, MergeBaseForm, MergeNowButton, type InlineComment, type MergeOptions } from "../proposal";
import { ReproduceForm } from "../reproduce";
import { DescriptionSection, EditableTitle } from "../prEdit";
import { ExplainCiButton, failedChecks, FixCiButton, FixCiForm } from "../fixCi";
import { PrPeopleCards } from "../assignees";
import { CodeOwnersCard } from "../codeOwners";
import { PrClassificationCard, RelatedPrsCard } from "../taxonomy";
import { PrMainlineCard } from "../mainlines";
import { ReviewProgressPanel } from "../progress";
import { ACTIVE, PrWork, usePrWork } from "../jobs";
import { openJob } from "../openJob";
import { activePrActionPanel, describeRunCi, docsCheckLink, prMenuItems, resolvePrReviewButton, type ActiveReviewJob, type PrActionPanel } from "../prActions";
import { MenuItem, Popover, Skeleton, Tabs, useTab, useToast } from "../ui";
import { TranslationBar, TranslationPlaceholder, useAutoTranslateAction } from "../translate";
import { forgeOf } from "../forges";
import { prBreadcrumbs } from "../viewState";

const TIERS = ["P0", "P1", "P2", "P3"];
type TimelineRow = PrDetail["actions"][number];

export default function PrPage({ me }: { me: Me }) {
  const t = useT();
  const { lang } = useLang();
  const toast = useToast();
  const location = useLocation();
  // The repository's name may hold more slashes (forge:group/subgroup/project); the
  // PR's number is the last part.
  const rest = useParams()["*"] ?? "";
  const split = rest.lastIndexOf("/");
  const full = rest.slice(0, split);
  const number = rest.slice(split + 1);
  const fromState = (location.state as { from?: unknown } | null)?.from;
  const originRef = useRef<{ key: string; from: unknown }>({ key: rest, from: fromState });
  if (originRef.current.key !== rest) {
    originRef.current = { key: rest, from: fromState };
  } else if (fromState !== undefined) {
    originRef.current.from = fromState;
  }
  const crumbs = prBreadcrumbs(full, originRef.current.from, { home: t("Home"), prs: t("Pull requests") });
  const base = `/api/prs/${full}/${number}`;
  const detail = useQuery({ queryKey: ["pr", full, number], queryFn: () => api.get<PrDetail>(base) });
  const prNum = Number(number);
  const prWork = usePrWork(full, prNum);
  const rows = usePrs();
  const row = rows.data?.find((p) => p.repo === full && String(p.number) === number);
  const keys = [["pr"], ["prs"]];
  const [reviewer, setReviewer] = useAgentChoice("review");
  const [autoReproduceOnce, setAutoReproduceOnce] = useState(false);
  const agentOpts = useAgentOptions(reviewer, "review");
  const review = useAct(
    (opts: { full?: boolean; reproduce?: boolean; fresh?: boolean } = {}) =>
      api.post<ReviewStart>(`${base}/review`, {
        agent: agentOpts.current || null,
        full: !!opts.full,
        reproduce: !!opts.reproduce,
        fresh: !!opts.fresh,
      }),
    [...keys, ["proposals"], ["work"]],
  );
  const arm = useAct(() => api.post(`${base}/merge`), keys);
  const disarm = useAct(() => api.del(`${base}/merge`), keys);
  const d = detail.data;
  const mergeNow = useQuery({
    queryKey: ["pr", full, number, "merge-now"],
    queryFn: () => api.get<MergeOptions>(`${base}/merge-now`),
    enabled: d?.pr.state === "OPEN",
  });

  const tabs = [
    { id: "overview", label: t("Overview") },
    { id: "progress", label: t("Review progress") },
    { id: "files", label: t("Files"), count: d?.pr.files.length },
    { id: "timeline", label: t("Timeline"), count: d?.actions.length },
    { id: "reviews", label: t("Reviews"), count: d?.reviews.length },
    { id: "ci", label: t("CI"), count: d?.ci_status?.failed.length || undefined },
  ];
  const [tab, setTab] = useTab(tabs);

  if (detail.isLoading) {
    return (
      <div className="card">
        <Skeleton rows={8} />
      </div>
    );
  }
  if (detail.error || !d) return <ErrorBox error={detail.error} />;
  const pr = d.pr;
  const canPush = !!me.can_post_as_me;
  const failed = d.ci_failed ?? failedChecks(pr.checks);
  const forgeName = forgeOf(full).terms.forge_name;
  const openOnForge =
    forgeName === "GitHub" || forgeName === "GitLab"
      ? t(`Open on ${forgeName}`)
      : lang === "zh"
        ? `在 ${forgeName} 打开`
        : `Open on ${forgeName}`;
  // The PR's compiled docs (preferring a built preview over a build status/log page).
  const docsLink = docsCheckLink(pr.checks, lang);
  const mutationError = review.error || arm.error || disarm.error;
  // Reviewed before: the button follows up on what changed; its menu also offers a
  // full review of the whole PR again.
  const followsUp = !!d.review_state.reviewed_sha && !d.own_review;
  const startReview = (full: boolean, reproduce: boolean = autoReproduceOnce, fresh = false) =>
    review.mutate(
      { full, reproduce, fresh },
      {
        onSuccess: (o) => {
          setAutoReproduceOnce(false);
          toast(
            o.run === "review" || o.run === "followup"
              ? {
                  title: full ? t("Full review requested") : t("Review requested"),
                  body: reproduce
                    ? t("Automatic reproduction is enabled for this run; watch the agent work.")
                    : t("Watch the agent work; the draft comes back to you to edit and post."),
                  icon: "pr",
                  action: o.event ? { label: t("Watch"), onClick: () => openJob(o.event as string) } : undefined,
                }
              : o.run === "skip"
                ? { title: t("Nothing to review"), body: o.reason, icon: "check" }
                : o.run === "joined" && o.by?.toLowerCase() === me.login.toLowerCase()
                  ? {
                      title: t("Already being reviewed"),
                      body: `${t("you")} · ${agentName(o.agent) || t("Default agent")}`,
                      icon: "pr",
                      action: o.event ? { label: t("Watch"), onClick: () => openJob(o.event as string) } : undefined,
                    }
                  : {
                      title: o.run === "joined" ? t("Already being reviewed") : t("Already drafted"),
                      body: `${o.by ?? "—"} · ${agentName(o.agent) || t("Default agent")}`,
                      icon: "pr",
                      action: {
                        label: t("Run anyway"),
                        onClick: () => startReview(full, reproduce, true),
                      },
                    },
          );
        },
      },
    );
  const activeReviewJobs: ActiveReviewJob[] =
    prWork.data !== undefined ? prWork.data : row?.review_activity.job ? [row.review_activity.job] : [];
  const selectedAgent = agentOpts.current || agentOpts.primary || "";
  const reviewBtn = resolvePrReviewButton(activeReviewJobs, me.login, selectedAgent);
  const myRunningJob = reviewBtn.myJob;
  const otherRunningJob = reviewBtn.otherJob;
  const reviewingMine = reviewBtn.mode === "watch" && !!myRunningJob;
  const hasPendingDraft = !!row?.review_activity.draft && pr.head_sha.startsWith(row.review_activity.draft.sha);
  const otherIsMe = !!otherRunningJob?.by && otherRunningJob.by.toLowerCase() === me.login.toLowerCase();
  const otherRunningBy = otherRunningJob?.by ? (otherIsMe ? t("you") : otherRunningJob.by) : null;
  const otherRunningAgent = agentName(otherRunningJob?.agent) || t("Default agent");
  const selectedAgentLabel = agentName(selectedAgent) || t("Default agent");
  const reviewButtonTitle = reviewingMine
    ? `${t("reviewing…")} ${agentName(myRunningJob.agent) || t("Default agent")} · ${t("you")}`
    : otherRunningJob
      ? reviewBtn.freshOnStart
        ? (otherRunningBy && !otherIsMe
            ? t("{who} is reviewing with {agent}; click to start your own review").replace("{who}", otherRunningBy)
            : t("A review is running with {agent}; click to start your own review")
          ).replace("{agent}", otherRunningAgent)
        : (otherIsMe
            ? t("You are reviewing with {agent}; click to review with {next}")
            : otherRunningBy
              ? t("{who} is reviewing with {agent}; click to review with {next}").replace("{who}", otherRunningBy)
              : t("A review is running with {agent}; click to review with {next}")
          )
            .replace("{agent}", otherRunningAgent)
            .replace("{next}", selectedAgentLabel)
      : d.own_review
        ? t("A review of your own, as one of this PR's owners or reviewers; the reviews others asked for stay as they are")
        : agentOpts.current
          ? `${t("Which agent does it")}: ${agentOpts.label(agentOpts.current)}`
          : agentOpts.primary
            ? `${t("Which agent does it")}: ${agentOpts.defaultLabel}`
            : undefined;
  // The fix endpoint works from the newest review action, drafted or posted, a full
  // review or a follow-up, when it leaves findings to fix.
  const reviews = d.actions.filter((a) => a.action.kind === "review.post" && typeof a.action.payload.fixable === "number");
  const newestReview = reviews.length
    ? reviews.reduce((a, b) => ((timeOf(a.action.created_at) ?? 0) >= (timeOf(b.action.created_at) ?? 0) ? a : b))
    : null;
  const latestReview = newestReview && Number(newestReview.action.payload.fixable) > 0 ? newestReview.action.id : null;
  const adds = pr.files.reduce((n, f) => n + f.additions, 0);
  const dels = pr.files.reduce((n, f) => n + f.deletions, 0);
  const ciControls =
    describeRunCi(d.run_ci.state, canPush).inline !== "none" || (pr.state === "OPEN" && failed.length > 0) ? (
      <span className="row" style={{ gap: 6 }}>
        <RunCiButton repo={full} number={pr.number} plan={d.run_ci} canPush={canPush} size="sm" />
        {pr.state === "OPEN" && <ExplainCiButton repo={full} number={pr.number} failed={failed} size="sm" />}
        {pr.state === "OPEN" && <FixCiButton repo={full} number={pr.number} failed={failed} canPush={canPush} size="sm" />}
      </span>
    ) : null;

  return (
    <>
      <PageHead
        crumbs={crumbs}
        title={
          <EditableTitle
            repo={full}
            number={pr.number}
            title={pr.title}
            body={pr.body}
            editable={pr.state === "OPEN"}
            canPush={canPush}
            after={
              <a className="pr-number" href={pr.url} target="_blank" rel="noreferrer" title={openOnForge}>
                #{pr.number}
                <Icon name="external" size={15} />
              </a>
            }
          />
        }
        sub={
          <span className="stack" style={{ gap: 6 }}>
            <span className="row" style={{ gap: 8 }}>
              <Status value={pr.state.toLowerCase()} />
              {pr.is_draft && <Status value="draft" label={t("draft")} />}
              {pr.mergeable === "CONFLICTING" && <Status value="failed" label={`${t("conflicts with")} ${pr.base_ref}`} />}
              {(d.quality || d.quick_quality) && <Quality quality={d.quality} quick={d.quick_quality} head={pr.head_sha} />}
              <span>
                {pr.author} {t("wants to merge into")} <code>{pr.base_ref}</code> {t("from")} <code>{pr.head_sha.slice(0, 7)}</code>
              </span>
            </span>
            {pr.labels.length > 0 && <Labels labels={pr.labels} max={8} />}
          </span>
        }
        actions={
          <>
            <div className="split-button" data-tour="pr-review">
              <button
                className="primary"
                disabled={review.isPending}
                title={reviewButtonTitle}
                onClick={() =>
                  reviewingMine && myRunningJob
                    ? openJob(myRunningJob.id)
                    : startReview(false, autoReproduceOnce, reviewBtn.freshOnStart)
                }
              >
                <Icon name="pr" size={15} />
                {reviewingMine ? t("Reviewing…") : followsUp ? t("Follow up") : t("Review")}
                {agentOpts.current && <span className="agent-hint">· {agentName(agentOpts.current)}</span>}
              </button>
              <Popover
                align="right"
                label={t("Which agent does it")}
                trigger={(open, toggle) => (
                  <button
                    type="button"
                    className={`primary caret${open ? " on" : ""}`}
                    aria-label={t("Which agent does it")}
                    title={t("Which agent does it")}
                    aria-expanded={open}
                    onClick={toggle}
                  >
                    <Icon name="chevronDown" size={14} />
                  </button>
                )}
              >
                {(close) => (
                  <>
                    {otherRunningJob && (
                      <MenuItem
                        icon="activity"
                        title={`${otherRunningAgent}${otherRunningBy ? ` · ${otherRunningBy}` : ""}`}
                        onClick={() => {
                          close();
                          openJob(otherRunningJob.id);
                        }}
                      >
                        {otherIsMe
                          ? t("Watch your running review")
                          : otherRunningJob.by
                            ? t("Watch {who}'s review").replace("{who}", otherRunningJob.by)
                            : t("Watch the running review")}
                        {otherRunningJob.agent ? ` · ${agentName(otherRunningJob.agent)}` : ""}
                      </MenuItem>
                    )}
                    {followsUp && (
                      <>
                        <MenuItem
                          icon="pr"
                          disabled={review.isPending}
                          title={t("The whole PR again, not only what changed since its last review")}
                          onClick={() => {
                            close();
                            startReview(true, autoReproduceOnce, Boolean(otherRunningJob || hasPendingDraft));
                          }}
                        >
                          {t("Full review")}
                        </MenuItem>
                      </>
                    )}
                    {!followsUp && !reviewingMine && hasPendingDraft && (
                      <MenuItem
                        icon="pr"
                        disabled={review.isPending}
                        title={t("Start a fresh review even though a draft already exists for this commit")}
                        onClick={() => {
                          close();
                          startReview(false, autoReproduceOnce, true);
                        }}
                      >
                        {t("Run a fresh review")}
                      </MenuItem>
                    )}
                    <MenuItem
                      icon="server"
                      checked={autoReproduceOnce}
                      disabled={review.isPending}
                      title={t("Allow the reviewing agent to start a background end-to-end reproduction automatically on this single run")}
                      onClick={() => {
                        setAutoReproduceOnce(!autoReproduceOnce);
                      }}
                    >
                      {t("Allow automatic reproduction (this run)")}
                    </MenuItem>
                    <MenuItem
                      icon="server"
                      disabled={review.isPending}
                      title={t("Start review now with automatic background reproduction allowed for this run")}
                      onClick={() => {
                        close();
                        startReview(false, true, reviewBtn.freshOnStart);
                      }}
                    >
                      {followsUp ? t("Follow up + allow auto-reproduce") : t("Review + allow auto-reproduce")}
                    </MenuItem>
                    <div className="menu-sep" />
                    <div className="menu-label">{t("Which agent does it")}</div>
                    <MenuItem
                      checked={!agentOpts.current}
                      onClick={() => {
                        setReviewer("");
                        close();
                      }}
                    >
                      {agentOpts.defaultLabel}
                    </MenuItem>
                    {agentOpts.others.map((a) => (
                      <MenuItem
                        key={a.name}
                        checked={agentOpts.current === a.name}
                        onClick={() => {
                          setReviewer(a.name);
                          close();
                        }}
                      >
                        {agentOpts.label(a.name)}
                      </MenuItem>
                    ))}
                  </>
                )}
              </Popover>
            </div>
            {pr.state === "OPEN" && (
              <ApproveButton
                repo={full}
                number={pr.number}
                head={pr.head_sha}
                approved={myApproval(pr.reviews ?? [], me.login, pr.head_sha)}
                own={pr.author.toLowerCase() === me.login.toLowerCase()}
                canPost={canPush}
              />
            )}
            <a className="button" href={pr.url} target="_blank" rel="noreferrer" title={openOnForge}>
              <Icon name="external" size={14} />
              <span className="hide-narrow">{openOnForge}</span>
            </a>
            {docsLink && (
              <a
                className={`button${docsLink.kind === "build" && docsLink.state === "failed" ? " ghost" : ""}`}
                href={docsLink.url}
                target="_blank"
                rel="noreferrer"
                title={
                  docsLink.kind === "preview"
                    ? t("Open the docs built for this PR")
                    : docsLink.state === "running"
                      ? t("Docs are still building — open the build page")
                      : docsLink.state === "failed"
                        ? t("Docs build failed — open the build log")
                        : t("Open the docs build page")
                }
              >
                <Icon name="book" size={14} />
                <span>
                  {docsLink.kind === "preview"
                    ? t("Docs")
                    : docsLink.state === "running"
                      ? t("Docs (building)")
                      : docsLink.state === "failed"
                        ? t("Docs build failed")
                        : t("Docs build")}
                </span>
              </a>
            )}
            <PrActionsButton
              repo={full}
              pr={pr}
              plan={d.run_ci}
              latestReview={latestReview}
              failed={failed}
              canPush={canPush}
            />
            <RefreshButton base={base} />
          </>
        }
      />
      <ErrorBox error={mutationError} />

      <div className="split">
        <div className="stack" style={{ gap: 16, minWidth: 0 }}>
          <PrWork repo={full} number={pr.number} me={me.login} />
          <Tabs tabs={tabs} active={tab} onChange={setTab} tour="pr-tabs" />
          {tab === "overview" && <Overview d={d} ciActions={ciControls} repo={full} canPush={canPush} />}
          {tab === "progress" && <ReviewProgressPanel repo={full} number={pr.number} me={me.login} />}
          {tab === "files" && <Files d={d} />}
          {tab === "timeline" && <Timeline d={d} />}
          {tab === "reviews" && <ReviewsTab d={d} repo={full} number={pr.number} me={me.login} signedIn={canPush} />}
          {tab === "ci" && (
            <CiTab
              d={d}
              repo={full}
              canPush={canPush}
              actions={describeRunCi(d.run_ci.state, canPush).inline !== "none" ? <RunCiButton repo={full} number={pr.number} plan={d.run_ci} canPush={canPush} size="sm" /> : null}
            />
          )}
        </div>

        <aside key={rest} className="side">
          <PrPeopleCards repo={full} number={pr.number} author={pr.author} assignees={d.assignees ?? []} me={me.login} />
          <PrClassificationCard repo={full} number={pr.number} classification={d.classification} />
          {me.can_see_feishu !== false && <PrMainlineCard repo={full} number={pr.number} mainline={d.mainline} />}
          <RelatedPrsCard repo={full} number={pr.number} related={d.related_prs} />
          <CodeOwnersCard repo={full} number={pr.number} head={pr.head_sha} />
          <QualityCard
            repo={full}
            number={pr.number}
            quality={d.quality}
            quick={d.quick_quality}
            head={pr.head_sha}
            reviewed={d.actions.some((a) => a.action.kind === "review.post")}
          />
          <EvaluationCard base={base} repo={full} number={pr.number} evaluation={d.evaluation} />
          <Section
            title={t("Merge")}
            aside={
              <span className="row" style={{ gap: 6 }}>
                {/* Merging the base is offered only into a branch that lacks some of it. */}
                {pr.state === "OPEN" && (pr.mergeable === "CONFLICTING" || (mergeNow.data && mergeNow.data.behind !== 0)) && (
                  <MergeBaseButton
                    repo={full}
                    number={pr.number}
                    base={pr.base_ref}
                    conflicting={pr.mergeable === "CONFLICTING"}
                    canPush={canPush}
                    size="sm"
                    quiet={pr.mergeable !== "CONFLICTING"}
                  />
                )}
                {pr.state === "OPEN" && !pr.is_draft && (
                  <MergeNowButton
                    repo={full}
                    number={pr.number}
                    head={pr.head_sha}
                    base={pr.base_ref}
                    conflicting={pr.mergeable === "CONFLICTING"}
                    options={mergeNow.data}
                    canPush={canPush}
                  />
                )}
                {d.arm ? (
                  <button className="danger sm" onClick={() => disarm.mutate(undefined)}>
                    {t("Unschedule")}
                  </button>
                ) : (
                  <button className="sm" onClick={() => arm.mutate(undefined)} title={t("Merge automatically once every check passes")}>
                    <Icon name="merge" size={14} />
                    {t("Schedule merge")}
                  </button>
                )}
              </span>
            }
          >
            {d.gate ? (
              <div className="stack">
                <span className="small">
                  {t("Outcome")}: <strong>{d.gate.outcome.replace(/_/g, " ")}</strong>
                  {d.arm && (
                    <span className="muted">
                      {" "}
                      · {t("armed by")} {d.arm.armed_by}
                    </span>
                  )}
                </span>
                {d.merge_queue && d.merge_queue.order.length > 1 && <MergeQueueLine q={d.merge_queue} number={pr.number} repo={full} />}
                <ul className="checklist small">
                  {d.gate.items.map((i) => (
                    <li key={i.name}>
                      <span className={i.ok ? "check-ok" : i.pending ? "check-wait" : "check-bad"}>
                        <Icon name={i.ok ? "check" : i.pending ? "clock" : "x"} size={14} />
                      </span>
                      <span>
                        {i.name.replace(/_/g, " ")}
                        {i.detail && <span className="muted">: {i.detail}</span>}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            ) : (
              <span className="small muted">{t("Schedule it to merge to see what it waits for: the service runs its CI on its turn and merges once every item passes.")}</span>
            )}
          </Section>
          <Section title={t("Details")}>
            <dl className="props">
              <dt>{t("Review state")}</dt>
              <dd>{t(REVIEW_STATES[d.review_state.state] ?? d.review_state.state)}</dd>
              <dt>{t("Last reviewed")}</dt>
              <dd>{d.review_state.reviewed_sha ? <code>{d.review_state.reviewed_sha.slice(0, 7)}</code> : "—"}</dd>
              <dt>{t("Changes")}</dt>
              <dd>
                {pr.files.length} {t("files")} · <span style={{ color: "var(--ok)" }}>+{adds}</span> <span style={{ color: "var(--bad)" }}>−{dels}</span>
              </dd>
              <dt>{t("Hygiene")}</dt>
              <dd>
                {d.hygiene?.results?.length ? (
                  <ul className="checklist small">
                    {d.hygiene.results
                      .filter((r) => !r.skipped)
                      .map((r) => (
                        <li key={r.id} title={r.details.join(", ")}>
                          <span className={r.passed ? "check-ok" : r.blocking ? "check-bad" : "check-wait"}>
                            <Icon name={r.passed ? "check" : "x"} size={13} />
                          </span>
                          <span>{r.summary}</span>
                        </li>
                      ))}
                  </ul>
                ) : (
                  <span className="muted">{t("not checked yet")}</span>
                )}
              </dd>
            </dl>
          </Section>
        </aside>
      </div>
    </>
  );
}

/** Whether ``login``'s newest review on GitHub approves ``head``. */
function myApproval(reviews: NonNullable<PrDetail["pr"]["reviews"]>, login: string, head: string): boolean {
  const mine = reviews.filter((r) => r.author.toLowerCase() === login.toLowerCase() && r.state !== "COMMENTED");
  const last = mine[mine.length - 1];
  return !!last && last.state === "APPROVED" && !!last.commit_sha && (last.commit_sha.startsWith(head) || head.startsWith(last.commit_sha));
}

/** A review body as stored: an older renderer doubled a skill's own heading marks. */
function reviewBody(body: string): string {
  return body.replace(/^(#{1,6})\s+#{1,6}\s+/gm, "$1 ");
}

type PrThread = NonNullable<PrDetail["pr"]["threads"]>[number];

function _normCommentText(s: string): string {
  return s.replace(/<!--[\s\S]*?-->/g, "").replace(/\s+/g, " ").trim().slice(0, 120);
}

/** Match each inline comment of a posted review to its live forge thread so the
 *  Reviews tab can show resolved state and offer an inline Resolve button. */
function matchReviewThreads(comments: InlineComment[], threads: PrThread[]): (PrThread | null)[] {
  const used = new Set<string>();
  return comments.map((c) => {
    const needle = _normCommentText(c.body);
    const samePath = threads.filter((t) => !used.has(t.id) && (t.path ?? "") === c.path);
    const byBody = needle
      ? samePath.find((t) => {
          const first = _normCommentText(t.comments?.[0]?.body ?? "");
          return first && (first.includes(needle.slice(0, 48)) || needle.includes(first.slice(0, 48)));
        })
      : undefined;
    const hit = byBody ?? samePath.find((t) => t.line === c.line) ?? null;
    if (hit) used.add(hit.id);
    return hit;
  });
}

function InlineThreadResolve({
  repo,
  number,
  thread,
  signedIn,
}: {
  repo: string;
  number: number;
  thread: PrThread;
  signedIn: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const [resolvedHere, setResolvedHere] = useState(false);
  const resolve = useAct(
    () => api.post<{ status: string; error: string | null; reason: string | null }>(`/api/prs/${repo}/${number}/threads/${encodeURIComponent(thread.id)}/resolve`),
    [["pr"], ["pr", repo, String(number), "progress"]],
  );
  if (thread.is_resolved || resolvedHere) {
    return (
      <span className="small check-ok" style={{ fontFamily: "var(--font-sans, sans-serif)" }}>
        ✓ {t("resolved on GitHub")}
      </span>
    );
  }
  return (
    <button
      className="sm"
      style={{ fontFamily: "var(--font-sans, sans-serif)" }}
      disabled={!signedIn || resolve.isPending}
      title={signedIn ? t("Resolve this comment on GitHub, as you") : t("Sign in with GitHub to resolve comments as yourself")}
      onClick={(e) => {
        e.stopPropagation();
        resolve.mutate(undefined, {
          onSuccess: (r) => {
            if (["queued", "intent", "executed"].includes(r.status)) {
              setResolvedHere(true);
              toast({ title: t("Comment resolved"), icon: "check" });
            } else {
              toast({ title: t("Not resolved"), body: r.error || r.reason || r.status, icon: "x" });
            }
          },
          onError: (err) => toast({ title: t("Not resolved"), body: String((err as Error).message), icon: "x" }),
        });
      }}
    >
      {resolve.isPending ? t("Resolving…") : t("Resolve")}
    </button>
  );
}

/** One posted review item, auto-displayed in the user's dashboard language when opened. */
function PostedReviewItem({
  review: r,
  comments,
  matchedThreads,
  repo,
  number,
  me,
  canResolveAny,
  signedIn,
  files,
  diffLoading,
  isOpen,
  onToggle,
}: {
  review: PrDetail["reviews"][number];
  comments: InlineComment[];
  matchedThreads: (PrThread | null)[];
  repo: string;
  number: number;
  me: string;
  canResolveAny: boolean;
  signedIn: boolean;
  files: ReturnType<typeof parseDiff> | null;
  diffLoading: boolean;
  isOpen: boolean;
  onToggle: (open: boolean) => void;
}) {
  const t = useT();
  const hasBody = typeof r.result.body === "string";
  const rawBody = hasBody ? reviewBody(r.result.body as string) : "";
  const tr = useAutoTranslateAction({
    actionId: r.action_id,
    body: rawBody,
    comments: comments.map((c) => c.body),
    enabled: isOpen && hasBody,
  });
  const shownBody = tr.showingTranslation && tr.translatedBody !== null ? tr.translatedBody : rawBody;
  const shownComments =
    tr.showingTranslation && tr.translatedComments
      ? comments.map((c, i) => ({ ...c, body: tr.translatedComments?.[i] ?? c.body }))
      : comments;
  return (
    <details open={isOpen} onToggle={(e) => onToggle(e.currentTarget.open)}>
      <summary className="small">
        {t(r.kind === "followup" ? "Follow-up review" : "Review")} {t("at")} <code>{r.sha.slice(0, 7)}</code> · <When at={r.created_at} />
        {comments.length > 0 && ` · ${comments.length} ${t("inline comments")}`}
      </summary>
      <div className="stack" style={{ marginTop: 10, gap: 12 }}>
        {hasBody && <TranslationBar tr={tr} />}
        {hasBody && tr.awaitingTranslation ? (
          <TranslationPlaceholder tr={tr} />
        ) : (
          <>
            {hasBody ? (
              <Markdown text={shownBody} className="posted" />
            ) : (
              <Pre text={JSON.stringify(r.result, null, 2)} />
            )}
            {shownComments.map((c, j) => {
              const thread = matchedThreads[j] ?? null;
              const opener = thread?.comments?.[0]?.author ?? "";
              const mayResolve = !!thread && (canResolveAny || opener.toLowerCase() === me.toLowerCase());
              return (
                <CommentOnDiff
                  key={`${c.path}:${c.line}:${j}`}
                  files={files}
                  loading={diffLoading}
                  path={c.path}
                  line={c.line}
                  start={c.start_line}
                  side={c.side}
                  aside={
                    thread && (thread.is_resolved || mayResolve) ? (
                      <InlineThreadResolve repo={repo} number={number} thread={thread} signedIn={signedIn} />
                    ) : undefined
                  }
                  outdated={t("This line is no longer in the PR's diff.")}
                >
                  <Markdown text={c.body} className="posted" />
                </CommentOnDiff>
              );
            })}
          </>
        )}
      </div>
    </details>
  );
}

/** The reviews the service posted on the PR, newest first: the main comment as GitHub
 *  renders it, then each inline comment on the code it is about. */
function ReviewsTab({
  d,
  repo,
  number,
  me,
  signedIn,
}: {
  d: PrDetail;
  repo: string;
  number: number;
  me: string;
  signedIn: boolean;
}) {
  const t = useT();
  const [open, setOpen] = useState<number>(0);
  const commentsOf = (actionId: string): InlineComment[] => {
    const comments = d.reviews.find((r) => r.action_id === actionId)?.comments;
    return Array.isArray(comments) ? (comments as InlineComment[]) : [];
  };
  const anyComments = d.reviews.some((r) => commentsOf(r.action_id).length > 0);
  const diff = usePrDiff(repo, number, anyComments);
  const files = useMemo(() => (diff.data ? parseDiff(diff.data.diff) : null), [diff.data]);
  const threads = d.pr.threads ?? [];
  const isOwner = d.assignees.some((a) => a.role === "owner" && a.login.toLowerCase() === me.toLowerCase());
  const canResolveAny = Boolean(d.can_resolve) || isOwner;
  if (!d.reviews.length) {
    return (
      <Section title={t("Reviews by the service")}>
        <Empty icon="pr">{t("The service has not posted a review on this PR.")}</Empty>
      </Section>
    );
  }
  return (
    <Section title={t("Reviews by the service")}>
      <div className="stack" style={{ gap: 12 }}>
        {d.reviews.map((r, i) => {
          const comments = commentsOf(r.action_id);
          return (
            <PostedReviewItem
              key={r.action_id || i}
              review={r}
              comments={comments}
              matchedThreads={matchReviewThreads(comments, threads)}
              repo={repo}
              number={number}
              me={me}
              canResolveAny={canResolveAny}
              signedIn={signedIn}
              files={files}
              diffLoading={diff.isLoading}
              isOpen={open === i}
              onToggle={(next) => (next ? setOpen(i) : open === i && setOpen(-1))}
            />
          );
        })}
      </div>
    </Section>
  );
}

function Overview({ d, ciActions, repo, canPush }: { d: PrDetail; ciActions?: ReactNode; repo: string; canPush: boolean }) {
  const t = useT();
  const ev = d.evaluation;
  return (
    <>
      {ev?.summary && (
        <Section title={t("Summary")} hint={t("internal")}>
          <div className="stack small">
            <span style={{ fontSize: 14 }}>{ev.summary}</span>
            {ev.rationale && <span className="muted">{ev.rationale}</span>}
          </div>
        </Section>
      )}
      <DescriptionSection
        repo={repo}
        number={d.pr.number}
        title={d.pr.title}
        body={d.pr.body ?? ""}
        editable={d.pr.state === "OPEN"}
        canPush={canPush}
      />
      <Section title={t("Checks")} aside={ciActions}>
        <ChecksList d={d} />
      </Section>
    </>
  );
}

const CI_PASSED = new Set(["success", "neutral", "skipped"]);
const CI_FAILED = new Set(["failure", "timed_out", "startup_failure", "cancelled"]);

function took(c: { started_at?: string | null; completed_at?: string | null }): string {
  if (!c.started_at) return "";
  const end = c.completed_at ? Date.parse(c.completed_at) : Date.now();
  const s = Math.max(0, Math.round((end - Date.parse(c.started_at)) / 1000));
  if (Number.isNaN(s)) return "";
  return s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m` : s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
}

/** The PR's CI as it runs: the newest run of each workflow, job by job, with what
 * failed selectable to diagnose or fix, each failure's latest diagnosis under it, and
 * the earlier diagnoses folded below. */
function CiTab({ d, repo, canPush, actions }: { d: PrDetail; repo: string; canPush: boolean; actions: ReactNode }) {
  const t = useT();
  const toast = useToast();
  const [picked, setPicked] = useState<string[]>([]);
  const [fixing, setFixing] = useState(false);
  const [older, setOlder] = useState(false);
  const ci = d.ci_status;
  const open = d.pr.state === "OPEN";
  const latest = new Set(ci?.latest ?? d.pr.checks.map((c) => c.id));
  const current = d.pr.checks.filter((c) => latest.has(c.id));
  const replaced = d.pr.checks.filter((c) => !latest.has(c.id));
  const failedNames = new Set(ci?.failed ?? []);
  const chosen = picked.filter((n) => failedNames.has(n));
  const groups = new Map<string, typeof current>();
  for (const c of current) {
    const key = c.workflow ?? "";
    groups.set(key, [...(groups.get(key) ?? []), c]);
  }
  // The latest diagnosis of each job at this head.
  const atHead = d.ci.filter((o) => o.sha === d.pr.head_sha);
  const diagnosis = new Map<string, CiObservation>();
  for (const o of atHead) diagnosis.set(o.check_name, o);
  const earlier = d.ci.filter((o) => o.sha !== d.pr.head_sha || diagnosis.get(o.check_name) !== o);
  const diagnose = useAct(
    (jobs: string[]) => api.post<{ event: string }>(`/api/prs/${repo}/${d.pr.number}/ci-diagnose`, { jobs }),
    [["pr"], ["work"]],
  );
  const toggle = (name: string) => setPicked(picked.includes(name) ? picked.filter((x) => x !== name) : [...picked, name]);
  const summary = !ci
    ? null
    : ci.state === "gated"
      ? `${t("CI not started: the label is missing")} (${ci.label})`
      : ci.state === "stopped"
        ? t("CI stopped at its gate before the label came; a push or the label starts it again")
        : ci.state === "approval"
          ? t("CI waits for a maintainer's approval")
          : ci.state === "running"
            ? `${ci.running} ${t("running")}, ${ci.passed} ${t("passed")}${ci.failed.length ? ` · ${t("Failed")}: ${ci.failed.length}` : ""}`
            : ci.state === "failed"
              ? `${t("Failed")}: ${ci.failed.length || t("cancelled")}`
              : ci.state === "passed"
                ? t("CI passed")
                : t("No CI yet");
  const row = (c: (typeof current)[number]) => {
    const failedHere = failedNames.has(c.name);
    const o = diagnosis.get(c.name);
    const value = c.conclusion ?? c.status;
    return (
      <div key={c.id} className="list-row ci-row">
        <span className="ci-pick">
          {failedHere && open && <input type="checkbox" aria-label={c.name} checked={picked.includes(c.name)} onChange={() => toggle(c.name)} />}
        </span>
        <div className="stack ci-main">
          <span className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <Status value={value} label={c.conclusion === "action_required" ? (c.workflow ? t("awaiting approval") : t("action required")) : undefined} />
            {c.details_url ? (
              <a href={c.details_url} target="_blank" rel="noreferrer" className="t">
                {c.name}
              </a>
            ) : (
              <span className="t">{c.name}</span>
            )}
            {took(c) && <span className="small muted">{took(c)}</span>}
          </span>
          {failedHere && o && (
            <div className="stack ci-diagnosis">
              <span className="row small" style={{ gap: 8, flexWrap: "wrap" }}>
                <Status value={o.category} />
                <span style={{ whiteSpace: "normal" }}>{o.explanation}</span>
              </span>
              {o.root_cause && <RootCauseView cause={o.root_cause} prUrl={d.pr.url} sha={o.sha} />}
              <span className="row small muted" style={{ gap: 8 }}>
                <When at={o.created_at} />
                {o.id && <VerdictButtons repo={repo} obs={o} />}
              </span>
            </div>
          )}
        </div>
      </div>
    );
  };
  const order = (cs: typeof current) =>
    [...cs].sort((a, b) => {
      const rank = (c: (typeof current)[number]) => (failedNames.has(c.name) ? 0 : !c.conclusion ? 1 : CI_FAILED.has(c.conclusion) ? 2 : 3);
      return rank(a) - rank(b) || a.name.localeCompare(b.name);
    });
  return (
    <>
      <Section title={t("CI")} aside={actions}>
        {!d.pr.checks.length ? (
          <Empty icon="activity">{t("No checks reported.")}</Empty>
        ) : (
          <div className="stack" style={{ gap: 12 }}>
            {summary && (
              <span className="small" style={{ color: ci?.state === "failed" ? "var(--bad)" : ci?.state === "passed" ? "var(--ok)" : "var(--text-2)" }}>
                {summary}
              </span>
            )}
            {open && failedNames.size > 0 && (
              <div className="row ci-bar">
                <label className="row small" style={{ gap: 6 }}>
                  <input
                    type="checkbox"
                    checked={chosen.length === failedNames.size}
                    onChange={(e) => setPicked(e.target.checked ? [...failedNames] : [])}
                  />
                  {chosen.length ? `${chosen.length} ${t("selected")}` : t("Select the failed jobs")}
                </label>
                <button
                  className="sm right"
                  disabled={!chosen.length || diagnose.isPending}
                  onClick={() =>
                    diagnose.mutate(chosen, {
                      onSuccess: (out) =>
                        toast({ title: t("Diagnosing the selected failures"), icon: "activity", action: { label: t("Watch"), onClick: () => openJob(out.event) } }),
                      onError: (e) => toast({ title: t("Not started"), body: String((e as Error).message), icon: "x" }),
                    })
                  }
                >
                  <Icon name="search" size={13} />
                  {t("Diagnose")}
                </button>
                <button className={`sm ${fixing ? "on" : ""}`} disabled={!chosen.length} onClick={() => setFixing(!fixing)}>
                  <Icon name="activity" size={13} />
                  {t("Fix")}
                </button>
              </div>
            )}
            {fixing && chosen.length > 0 && (
              <div className="ci-fix">
                <FixCiForm repo={repo} number={d.pr.number} failed={chosen} canPush={canPush} onClose={() => setFixing(false)} />
              </div>
            )}
            {[...groups.entries()]
              .sort(([a, ga], [b, gb]) => {
                const bad = (g: typeof current) => g.some((c) => failedNames.has(c.name));
                return Number(bad(gb)) - Number(bad(ga)) || a.localeCompare(b);
              })
              .map(([workflow, cs]) => {
                const passed = cs.filter((c) => c.conclusion && CI_PASSED.has(c.conclusion)).length;
                const running = cs.filter((c) => !c.conclusion).length;
                const bad = cs.filter((c) => failedNames.has(c.name)).length;
                return (
                  <details key={workflow || "-"} className="ci-group" open={bad > 0 || running > 0 || groups.size <= 2}>
                    <summary>
                      <strong className="small">{workflow || t("Other checks")}</strong>
                      <span className="small muted">
                        {" "}
                        {passed} {t("passed")}
                        {running ? `, ${running} ${t("running")}` : ""}
                        {bad ? `, ${bad} ${t("failed")}` : ""}
                      </span>
                    </summary>
                    <div className="list">{order(cs).map(row)}</div>
                  </details>
                );
              })}
            {replaced.length > 0 && (
              <button className="link-button small" style={{ alignSelf: "flex-start" }} onClick={() => setOlder(!older)}>
                {older ? t("Hide older runs") : `${t("Show older runs")} (${replaced.length})`}
              </button>
            )}
            {older && <div className="list" style={{ opacity: 0.6 }}>{replaced.map(row)}</div>}
            <ErrorBox error={diagnose.error} />
          </div>
        )}
      </Section>
      {earlier.length > 0 && (
        <details className="card merge-details">
          <summary>
            <strong>{t("Earlier diagnoses")}</strong> <span className="muted small">({earlier.length})</span>
          </summary>
          <div className="list">
            {earlier.map((o, i) => (
              <div key={o.id ?? i} className="list-row diagnosis-row">
                <Status value={o.category} />
                <span className="main">
                  <span className="t">{o.workflow ? `${o.workflow} / ${o.check_name}` : o.check_name}</span>
                  <span className="small" style={{ whiteSpace: "normal", display: "block" }}>
                    {o.explanation}
                  </span>
                  {o.root_cause && <RootCauseView cause={o.root_cause} prUrl={d.pr.url} sha={o.sha} />}
                  <span className="meta">
                    <code>{o.sha.slice(0, 7)}</code> {o.signature && <code>{o.signature}</code>} {o.rerun ? `· ${t("rerun requested")}` : ""} · <When at={o.created_at} />
                  </span>
                </span>
                {o.id && <VerdictButtons repo={repo} obs={o} />}
              </div>
            ))}
          </div>
        </details>
      )}
    </>
  );
}

/** A person's word on a CI failure: flaky or real. The same failure is taken that way
 * after, the CI doctor's first look learns from it, and a flaky one teaches an agent a
 * flake pattern a maintainer can add. Pressing the chosen one again takes it back. */
function VerdictButtons({ repo, obs }: { repo: string; obs: CiObservation }) {
  const t = useT();
  const toast = useToast();
  const judge = useAct(
    (verdict: "flaky" | "real" | null) => api.put<CiObservation>(`/api/merge-schedule/${repo}/verdicts/${obs.id}`, { verdict }),
    [["pr"], ["ci"], ["merge-schedule"]],
  );
  const press = (verdict: "flaky" | "real") =>
    judge.mutate(obs.verdict === verdict ? null : verdict, {
      onSuccess: () =>
        toast({
          title: obs.verdict === verdict ? t("Verdict taken back") : verdict === "flaky" ? t("Marked flaky") : t("Marked a real failure"),
          body: verdict === "flaky" && obs.verdict !== verdict ? t("The same failure is rerun from now on, and an agent drafts a flake pattern for the Merge scheduling page.") : undefined,
          icon: "check",
        }),
    });
  return (
    <span className="row" style={{ gap: 4, flexShrink: 0 }} title={obs.verdict_by ? `${t("marked by")} ${obs.verdict_by}` : undefined}>
      <button className={`sm ${obs.verdict === "flaky" ? "on" : "ghost"}`} disabled={judge.isPending} onClick={() => press("flaky")}>
        {t("Flaky")}
      </button>
      <button className={`sm ${obs.verdict === "real" ? "on" : "ghost"}`} disabled={judge.isPending} onClick={() => press("real")}>
        {t("Real failure")}
      </button>
    </span>
  );
}

/** The PR's checks as GitHub shows them: the newest run of each workflow, with a summary
 * the merge schedule shares; older and cancelled runs a newer one replaced fold away. */
function ChecksList({ d }: { d: PrDetail }) {
  const t = useT();
  const [older, setOlder] = useState(false);
  const ci = d.ci_status;
  const latest = new Set(ci?.latest ?? d.pr.checks.map((c) => c.id));
  const current = d.pr.checks.filter((c) => latest.has(c.id));
  const replaced = d.pr.checks.filter((c) => !latest.has(c.id));
  if (!d.pr.checks.length) return <span className="muted small">{t("No checks reported.")}</span>;
  const summary = !ci
    ? null
    : ci.state === "gated"
      ? `${t("CI not started: the label is missing")} (${ci.label})`
      : ci.state === "stopped"
        ? t("CI stopped at its gate before the label came; a push or the label starts it again")
        : ci.state === "approval"
          ? t("CI waits for a maintainer's approval")
          : ci.state === "running"
            ? `${ci.running} ${t("running")}, ${ci.passed} ${t("passed")}${ci.failed.length ? ` · ${t("Failed")}: ${ci.failed.join(", ")}` : ""}`
            : ci.state === "failed"
              ? `${t("Failed")}: ${ci.failed.join(", ") || t("cancelled")}`
              : ci.state === "passed"
                ? t("CI passed")
                : t("No CI yet");
  const row = (c: PrDetail["pr"]["checks"][number]) => {
    const body = (
      <>
        <Status
          value={c.conclusion ?? c.status}
          label={c.conclusion === "action_required" ? (c.workflow ? t("awaiting approval") : t("action required")) : undefined}
        />
        <span className="main">
          <span className="t">{c.name}</span>
          {c.workflow && <span className="meta">{c.workflow}</span>}
        </span>
      </>
    );
    // Each check opens its own details page on the forge, when it has one.
    return c.details_url ? (
      <a key={c.id} className="list-row check-row" href={c.details_url} target="_blank" rel="noreferrer" title={t("Open this check's details")}>
        {body}
      </a>
    ) : (
      <div key={c.id} className="list-row check-row">
        {body}
      </div>
    );
  };
  return (
    <div className="stack" style={{ gap: 8 }}>
      {summary && (
        <span className="small" style={{ color: ci?.state === "failed" ? "var(--bad)" : ci?.state === "passed" ? "var(--ok)" : "var(--text-2)" }}>
          {summary}
        </span>
      )}
      <div className="list">{current.map(row)}</div>
      {replaced.length > 0 && (
        <button className="link-button small" style={{ alignSelf: "flex-start" }} onClick={() => setOlder(!older)}>
          {older ? t("Hide older runs") : `${t("Show older runs")} (${replaced.length})`}
        </button>
      )}
      {older && <div className="list" style={{ opacity: 0.6 }}>{replaced.map(row)}</div>}
    </div>
  );
}

function Files({ d }: { d: PrDetail }) {
  const t = useT();
  type F = PrDetail["pr"]["files"][number];
  const list = useList<F>({
    rows: d.pr.files,
    key: (f) => f.path,
    search: (f) => f.path,
    sorts: [
      { id: "path", label: t("Path"), value: (f) => f.path },
      { id: "changes", label: t("Lines changed"), value: (f) => f.additions + f.deletions, descFirst: true },
      { id: "add", label: t("Additions"), value: (f) => f.additions, descFirst: true },
      { id: "del", label: t("Deletions"), value: (f) => f.deletions, descFirst: true },
    ],
    defaultSort: "path",
    groups: [{ id: "dir", label: t("Directory"), value: (f) => f.path.split("/").slice(0, -1).join("/") || "/" }],
    pageSize: 100,
    param: "files",
  });
  const columns: Column<F>[] = [
    { id: "path", primary: true, header: t("Path"), sort: "path", cell: (f) => <span className="mono">{f.path}</span> },
    { id: "add", header: "+", sort: "add", className: "num", cell: (f) => <span style={{ color: "var(--ok)" }}>{f.additions}</span> },
    { id: "del", header: "−", sort: "del", className: "num", cell: (f) => <span style={{ color: "var(--bad)" }}>{f.deletions}</span> },
    {
      id: "bar",
      header: t("Size"),
      sort: "changes",
      cell: (f) => {
        const total = f.additions + f.deletions;
        const max = Math.max(1, ...d.pr.files.map((x) => x.additions + x.deletions));
        return (
          <span title={`${total}`} style={{ display: "inline-flex", width: 100, height: 6, borderRadius: 3, overflow: "hidden", background: "var(--surface-3)", gap: 2 }}>
            <span style={{ width: `${(f.additions / max) * 100}%`, background: "var(--ok)", borderRadius: 3 }} />
            <span style={{ width: `${(f.deletions / max) * 100}%`, background: "var(--bad)", borderRadius: 3 }} />
          </span>
        );
      },
    },
  ];
  return (
    <>
      <ListToolbar list={list} placeholder={t("Filter files")} />
      <DataTable list={list} columns={columns} empty={t("No files.")} />
    </>
  );
}

function Timeline({ d }: { d: PrDetail }) {
  const t = useT();
  const list = useList<TimelineRow>({
    rows: d.actions,
    key: (a) => a.action.id,
    search: (a) => `${a.action.kind} ${a.action.rationale} ${a.error ?? ""} ${a.decision?.rule ?? ""}`,
    facets: [
      { id: "kind", label: t("Action"), values: (a) => a.action.kind },
      { id: "status", label: t("Status"), values: (a) => a.status },
    ],
    sorts: [
      { id: "when", label: t("Time"), value: (a) => timeOf(a.action.created_at), descFirst: true },
      { id: "kind", label: t("Action"), value: (a) => a.action.kind },
      { id: "status", label: t("Status"), value: (a) => a.status },
    ],
    defaultSort: "-when",
    param: "tl",
  });
  const columns: Column<TimelineRow>[] = [
    { id: "when", header: t("When"), sort: "when", cell: (a) => <When at={a.action.created_at} />, width: 100 },
    { id: "kind", primary: true, header: t("Action"), sort: "kind", cell: (a) => <span className="mono">{a.action.kind}</span> },
    { id: "status", header: t("Status"), sort: "status", cell: (a) => <Status value={a.status} /> },
    {
      id: "decision",
      header: t("Decision"),
      className: "hide-narrow small",
      cell: (a) => (a.decision ? `${a.decision.kind} · ${a.decision.rule}` : "—"),
    },
    {
      id: "proposal",
      header: t("Proposal"),
      cell: (a) =>
        a.proposal ? (
          <Link to={a.proposal.state === "failed" && a.action.kind === "pr.fix" ? "/inbox?tab=failed" : "/inbox"}>
            <Status value={a.proposal.state} />
          </Link>
        ) : (
          <span className="muted">—</span>
        ),
    },
    {
      id: "why",
      header: t("Why / error"),
      className: "small",
      cell: (a) => (a.error ? <span style={{ color: "var(--bad)" }}>{a.error}</span> : a.action.rationale),
    },
  ];
  return (
    <>
      <ListToolbar list={list} placeholder={t("Search the timeline")} />
      <DataTable list={list} columns={columns} empty={t("The service has not acted on this PR yet.")} />
    </>
  );
}

const ORIGIN: Record<RootCause["origin"], { label: string; status: string }> = {
  change: { label: "caused by this PR", status: "failed" },
  base: { label: "fails without this PR too", status: "waiting" },
  infra: { label: "CI infrastructure", status: "waiting" },
  flaky: { label: "flaky", status: "cancelled" },
  unclear: { label: "unclear", status: "cancelled" },
};

/** What the root-cause agent found for a failed job: what fails, why, where (linked to
 * the file at that commit), the smallest fix, and the log lines that show it. */
function RootCauseView({ cause, prUrl, sha }: { cause: RootCause; prUrl: string; sha: string }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const base = prUrl.split("/pull/")[0];
  const origin = ORIGIN[cause.origin];
  return (
    <div className="root-cause">
      <div className="row" style={{ gap: 6 }}>
        <strong className="small">{t("Root cause")}</strong>
        <Status value={origin.status} label={t(origin.label)} />
        <code className="small">{cause.failing}</code>
      </div>
      <span className="small" style={{ whiteSpace: "normal" }}>
        {cause.cause}
      </span>
      {cause.culprits.length > 0 && (
        <ul className="small">
          {cause.culprits.map((c) => (
            <li key={`${c.path}:${c.line}`}>
              <a href={`${base}/blob/${sha}/${c.path}${c.line ? `#L${c.line}` : ""}`} target="_blank" rel="noreferrer">
                <code>{c.line ? `${c.path}:${c.line}` : c.path}</code>
              </a>
              {c.why ? ` · ${c.why}` : ""}
            </li>
          ))}
        </ul>
      )}
      {cause.fix && (
        <span className="small" style={{ whiteSpace: "normal" }}>
          <strong>{t("Suggested fix")}:</strong> {cause.fix}
        </span>
      )}
      {cause.evidence.length > 0 && (
        <>
          <button className="ghost sm" style={{ alignSelf: "flex-start" }} onClick={() => setOpen(!open)}>
            <Icon name={open ? "chevronDown" : "chevronRight"} size={12} />
            {t("Log lines")}
          </button>
          {open && <Pre text={cause.evidence.join("\n")} />}
        </>
      )}
    </div>
  );
}

function ScoreBar({ name, value }: { name: string; value: number }) {
  return (
    <div className="score-bar" title={`${name}: ${value}`}>
      <span className="small score-bar-name">{name.replace(/_/g, " ")}</span>
      <span className="score-bar-track">
        <span style={{ width: `${Math.max(0, Math.min(10, value)) * 10}%` }} />
      </span>
      <span className="small score-bar-val">{value}</span>
    </div>
  );
}

/** Read this PR from GitHub now instead of waiting for the next poll. */
function RefreshButton({ base }: { base: string }) {
  const t = useT();
  const toast = useToast();
  const refresh = useAct(() => api.post<{ changes: string[] }>(`${base}/refresh`), [["pr"], ["prs"]]);
  return (
    <button
      className="icon"
      title={t("Read this PR from GitHub now")}
      aria-label={t("Read this PR from GitHub now")}
      disabled={refresh.isPending}
      onClick={() =>
        refresh.mutate(undefined, {
          onSuccess: (r) => toast({ title: r.changes.length ? t("Updated from GitHub") : t("Already up to date"), icon: "refresh" }),
          onError: (e) => toast({ title: t("Could not read it from GitHub"), body: e instanceof Error ? e.message : String(e), icon: "x" }),
        })
      }
    >
      <Icon name="refresh" size={15} />
    </button>
  );
}

/** The PR's quality: the accurate score its review gave, and the quick score from its
 *  diff that reviewers choose by before a review; each with the agent's reason, and a
 *  button that has an agent score it afresh. */
function QualityCard({
  repo,
  number,
  quality,
  quick,
  head,
  reviewed,
}: {
  repo: string;
  number: number;
  quality: ReviewQuality | null;
  quick: QuickQuality | null;
  head: string;
  reviewed: boolean;
}) {
  const t = useT();
  const { lang } = useLang();
  const toast = useToast();
  const score = useScoreQuality();
  const client = useQueryClient();
  const work = usePrWork(repo, number).data ?? [];
  const scoring = work.find((j) => (j.playbook === "quality" || j.playbook === "quick_quality") && ACTIVE.has(j.status));
  const scoringId = scoring?.id;
  const [watched, setWatched] = useState<string | undefined>();
  useEffect(() => {
    // Read the PR again once the agent scoring it finishes, so the new score shows.
    if (scoringId) setWatched(scoringId);
    else if (watched) {
      setWatched(undefined);
      void client.invalidateQueries({ queryKey: ["pr"] });
      void client.invalidateQueries({ queryKey: ["prs"] });
    }
  }, [scoringId, watched, client]);
  const start = (quickly: boolean) =>
    score.mutate({ prs: [{ repo, number }], quick: quickly }, { onSuccess: (out) => toast(qualityToast(out, t)) });
  // The quick score leads before a review, and after new commits the review did not see.
  const isQuick = showsQuick(quality, quick, head);
  const main = isQuick ? quick : (quality ?? quick);
  const other = isQuick ? quality : quick;
  const moved = !!quality && qualityStale(quality, head);
  const bandsTitle = QUALITY_BANDS.map((b) => `${b.floor}+ ${t(b.label)}`).join(" · ");
  return (
    <Section
      title={t("Quality")}
      hint={t("internal")}
      aside={
        main ? (
          <span className={`pill quality q-${main.band}${isQuick ? " quick" : ""}`} title={bandsTitle}>
            {t(qualityLabel(main.band))}
          </span>
        ) : null
      }
    >
      {main ? (
        <div className={`stack small q-${main.band}`} style={{ gap: 8 }}>
          <div className="row" style={{ gap: 6, alignItems: "baseline" }}>
            <span style={{ fontSize: 28, fontWeight: 700, lineHeight: 1, color: "var(--qc)", fontVariantNumeric: "tabular-nums" }}>{main.score}</span>
            <span className="muted">/ 100</span>
            <span className="muted">· {isQuick ? t("at a glance") : t("after review")}</span>
          </div>
          <div className="quality-meter" role="img" aria-label={`${main.score} / 100`} title={`${main.score} / 100 · ${bandsTitle}`}>
            <span style={{ width: `${main.score}%` }} />
          </div>
          <QualityChecks checks={main.checks} />
          {reasonIn(main, lang) && <Markdown text={reasonIn(main, lang)} className="quality-reason" />}
          <span className="muted">
            {!isQuick && quality ? (
              <>
                {t(
                  quality.rescored
                    ? quality.kind === "followup"
                      ? "scored again for the follow-up at"
                      : "scored again for the review at"
                    : quality.kind === "followup"
                      ? "judged in the follow-up at"
                      : "judged in the review at",
                )}{" "}
                <code>{quality.sha.slice(0, 7)}</code>
                {!quality.posted && ` · ${t("not posted")}`}
              </>
            ) : (
              <>
                {t("quick score from the diff at")} <code>{main.sha.slice(0, 7)}</code> ·{" "}
                {moved ? t("new commits since the review; a follow-up gives the accurate score") : t("a review gives the accurate score")}
              </>
            )}
            {qualityStale(main, head) && ` · ${t("new commits since")}`}
          </span>
          {other && (
            <span className="muted">
              {isQuick ? t("After review it scored") : t("At a glance it scored")}{" "}
              <span className={`pill quality q-${other.band}${isQuick ? "" : " quick"}`} title={plainText(reasonIn(other, lang))}>
                {other.score}
              </span>
              {isQuick && quality && (
                <>
                  {" "}
                  {t("at")} <code>{quality.sha.slice(0, 7)}</code>
                </>
              )}
            </span>
          )}
        </div>
      ) : (
        <span className="small muted">{t("An agent gives every open PR a quick score from its diff; its review gives the accurate one.")}</span>
      )}
      <div className="row" style={{ marginTop: 10, gap: 6 }}>
        {scoring ? (
          <button className="ghost sm" onClick={() => openJob(scoring.id)}>
            <span className="pulse" />
            {t("An agent is scoring its quality")}
          </button>
        ) : reviewed && !moved ? (
          <button className="ghost sm" disabled={score.isPending} onClick={() => start(false)} title={t("An agent judges the PR again by the repository's quality guide")}>
            <Icon name="sparkles" size={14} />
            {score.isPending ? t("Starting…") : quality ? t("Score quality again") : t("Score quality")}
          </button>
        ) : moved ? (
          <button className="ghost sm" disabled={score.isPending} onClick={() => start(true)} title={t("An agent scores the commits since the review quickly from the diff")}>
            <Icon name="sparkles" size={14} />
            {score.isPending ? t("Starting…") : t("Score the new commits")}
          </button>
        ) : (
          <button className="ghost sm" disabled={score.isPending} onClick={() => start(true)} title={t("An agent scores the PR quickly from its diff")}>
            <Icon name="sparkles" size={14} />
            {score.isPending ? t("Starting…") : quick ? t("Quick score again") : t("Quick score")}
          </button>
        )}
      </div>
      <ErrorBox error={score.error} />
    </Section>
  );
}

function EvaluationCard({ base, repo, number, evaluation }: { base: string; repo: string; number: number; evaluation: Evaluation | null }) {
  const t = useT();
  const toast = useToast();
  const again = useReevaluate();
  // The agent scoring this PR now, if one is: its line opens what it is doing.
  const scoring = (usePrWork(repo, number).data ?? []).find((j) => j.playbook === "evaluate" && ACTIVE.has(j.status));
  const [open, setOpen] = useState(false);
  const [scores, setScores] = useState<Record<string, string>>({});
  const [boost, setBoost] = useState("");
  const [tier, setTier] = useState("");
  const [reason, setReason] = useState("");
  useEffect(() => {
    setScores(Object.fromEntries(Object.entries(evaluation?.scores ?? {}).map(([k, v]) => [k, String(v)])));
    setBoost(evaluation ? String(evaluation.manual_boost) : "");
    setTier(evaluation?.tier_override ?? "");
  }, [evaluation]);
  const override = useAct(
    () => {
      const body: Record<string, unknown> = { reason };
      const parsed = Object.fromEntries(Object.entries(scores).map(([k, v]) => [k, Number(v)]));
      if (Object.keys(parsed).length) body.scores = parsed;
      if (boost !== "") body.manual_boost = Number(boost);
      body.tier = tier;
      return api.post<Evaluation>(`${base}/override`, body);
    },
    [["pr"], ["prs"]],
  );

  return (
    <Section
      title={t("Priority")}
      hint={t("internal")}
      aside={
        evaluation ? (
          <span className="row" style={{ gap: 6 }}>
            <Tier tier={evaluation.tier} />
            <strong style={{ fontVariantNumeric: "tabular-nums" }}>{evaluation.total.toFixed(1)}</strong>
          </span>
        ) : null
      }
    >
      {evaluation ? (
        <div className="stack small" style={{ gap: 8 }}>
          {Object.entries(evaluation.scores).map(([k, v]) => (
            <ScoreBar key={k} name={k} value={v} />
          ))}
          <span className="muted">
            {t("base")} {evaluation.base.toFixed(1)} + {t("goals")} {evaluation.boost.toFixed(1)} + {t("manual")} {evaluation.manual_boost.toFixed(1)}
            {evaluation.matched_goals.length > 0 && ` · ${evaluation.matched_goals.join(", ")}`}
          </span>
          {evaluation.override_by && (
            <span className="muted">
              {t("Adjusted by")} {evaluation.override_by}: {evaluation.override_reason}
            </span>
          )}
        </div>
      ) : (
        <span className="small muted">{t("Not evaluated yet.")}</span>
      )}
      {scoring && (
        <div className="row small" style={{ marginTop: 10, gap: 6 }}>
          <span className="pulse" />
          <span className="muted">{t("An agent is scoring this PR")}</span>
          <button className="ghost sm" onClick={() => openJob(scoring.id)}>
            {t("Watch")}
          </button>
        </div>
      )}
      {!open ? (
        <div className="row" style={{ marginTop: 10, gap: 6 }}>
          <button className="ghost sm" onClick={() => setOpen(true)}>
            <Icon name="settings" size={14} />
            {t("Adjust priority")}
          </button>
          <button
            className="ghost sm"
            disabled={again.isPending}
            title={t("An agent scores every dimension again, with the repository's lessons as they are now")}
            onClick={() => again.mutate([{ repo, number }], { onSuccess: (out) => toast(evaluationToast(out, t)) })}
          >
            <Icon name="sparkles" size={14} />
            {again.isPending ? t("Starting…") : t("Score again")}
          </button>
        </div>
      ) : (
        <form
          className="stack"
          style={{ marginTop: 12, gap: 8 }}
          onSubmit={(e) => {
            e.preventDefault();
            override.mutate(undefined, {
              onSuccess: () => {
                setOpen(false);
                setReason("");
                toast({ title: t("Priority adjusted"), body: t("The calibration agent will reply in your conversations."), icon: "check" });
              },
            });
          }}
        >
          <div className="filters">
            {Object.keys(scores).map((dim) => (
              <label key={dim} className="field">
                {dim.replace(/_/g, " ")}
                <input type="number" min={0} max={10} step={0.5} value={scores[dim]} onChange={(e) => setScores({ ...scores, [dim]: e.target.value })} style={{ width: 76 }} />
              </label>
            ))}
            <label className="field">
              {t("manual boost")}
              <input type="number" step={0.5} value={boost} onChange={(e) => setBoost(e.target.value)} style={{ width: 76 }} />
            </label>
            <label className="field">
              {t("Tier")}
              <select value={tier} onChange={(e) => setTier(e.target.value)}>
                <option value="">{t("computed")}</option>
                {TIERS.map((x) => (
                  <option key={x}>{x}</option>
                ))}
              </select>
            </label>
          </div>
          <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder={t("Why the priority changes (required)")} />
          <div className="row">
            <button className="primary sm" disabled={!reason.trim() || override.isPending}>
              {t("Save")}
            </button>
            <button type="button" className="ghost sm" onClick={() => setOpen(false)}>
              {t("Cancel")}
            </button>
          </div>
          <ErrorBox error={override.error} />
        </form>
      )}
      <ErrorBox error={again.error} />
    </Section>
  );
}


/** Secondary PR actions in a single popover; actions that need options switch the panel
 *  inline instead of nesting popovers. */
function PrActionsButton({
  repo,
  pr,
  plan,
  latestReview,
  failed,
  canPush,
}: {
  repo: string;
  pr: PrDetail["pr"];
  plan: RunCiPlan;
  latestReview: string | null;
  failed: string[];
  canPush: boolean;
}) {
  const t = useT();
  return (
    <Popover
      align="right"
      label={t("More actions")}
      trigger={(open, toggle) => (
        <button
          type="button"
          className={open ? "on" : ""}
          data-tour="pr-actions"
          aria-label={t("More actions")}
          title={t("More actions")}
          aria-expanded={open}
          onClick={toggle}
        >
          {t("Actions")}
          <Icon name="chevronDown" size={14} />
        </button>
      )}
    >
      {(close) => (
        <PrActionsMenu
          repo={repo}
          pr={pr}
          plan={plan}
          latestReview={latestReview}
          failed={failed}
          canPush={canPush}
          onClose={close}
        />
      )}
    </Popover>
  );
}

function PrActionsMenu({
  repo,
  pr,
  plan,
  latestReview,
  failed,
  canPush,
  onClose,
}: {
  repo: string;
  pr: PrDetail["pr"];
  plan: RunCiPlan;
  latestReview: string | null;
  failed: string[];
  canPush: boolean;
  onClose: () => void;
}) {
  const t = useT();
  const [panel, setPanel] = useState<PrActionPanel>("menu");
  const runCi = useRunCiAction(repo, pr.number, plan, canPush);
  const state = {
    isOpen: pr.state === "OPEN",
    hasReviewFindings: !!latestReview,
    failedCount: failed.length,
    ciState: plan.state,
  };
  const active = activePrActionPanel(panel, state);
  const items = prMenuItems(state);
  const mergeLabel = pr.mergeable === "CONFLICTING" ? `${t("Resolve conflicts with")} ${pr.base_ref}` : `${t("Merge")} ${pr.base_ref}`;

  if (active !== "menu") {
    const titles: Record<Exclude<PrActionPanel, "menu">, string> = {
      fix: t("Fix with agent"),
      change: t("Change with agent"),
      reproduce: t("Reproduce"),
      "fix-ci": t("Fix CI"),
      "merge-base": mergeLabel,
    };
    return (
      <div>
        <div className="pop-back">
          <button type="button" className="ghost sm" aria-label={t("Back")} onClick={() => setPanel("menu")}>
            ← {t("Actions")}
          </button>
          <span className="small muted truncate">{titles[active]}</span>
        </div>
        {active === "fix" && latestReview && <FixForm repo={repo} number={pr.number} review={latestReview} onClose={onClose} />}
        {active === "change" && <FixForm repo={repo} number={pr.number} onClose={onClose} />}
        {active === "reproduce" && <ReproduceForm repo={repo} number={pr.number} onClose={onClose} />}
        {active === "fix-ci" && <FixCiForm repo={repo} number={pr.number} failed={failed} canPush={canPush} onClose={onClose} />}
        {active === "merge-base" && (
          <MergeBaseForm
            repo={repo}
            number={pr.number}
            base={pr.base_ref}
            conflicting={pr.mergeable === "CONFLICTING"}
            canPush={canPush}
            onClose={onClose}
          />
        )}
      </div>
    );
  }

  return (
    <>
      {items.includes("fix") && (
        <MenuItem icon="sparkles" onClick={() => setPanel("fix")}>
          {t("Fix with agent")}
        </MenuItem>
      )}
      {items.includes("change") && (
        <MenuItem icon="sparkles" onClick={() => setPanel("change")}>
          {t("Change with agent")}
        </MenuItem>
      )}
      {items.includes("reproduce") && (
        <MenuItem icon="server" onClick={() => setPanel("reproduce")}>
          {t("Reproduce")}
        </MenuItem>
      )}
      {items.includes("fix-ci") && (
        <MenuItem icon="activity" hint={failed.length} onClick={() => setPanel("fix-ci")}>
          {t("Fix CI")}
        </MenuItem>
      )}
      {items.includes("run-ci") && (
        <MenuItem
          icon={plan.state === "approval" ? "shield" : "play"}
          disabled={runCi.disabled}
          title={runCi.title}
          onClick={() => runCi.trigger(onClose)}
        >
          {runCi.label}
        </MenuItem>
      )}
      {items.includes("merge-base") && (
        <MenuItem icon="merge" onClick={() => setPanel("merge-base")}>
          {mergeLabel}
        </MenuItem>
      )}
    </>
  );
}

function useRunCiAction(repo: string, number: number, plan: RunCiPlan, canPush: boolean) {
  const t = useT();
  const toast = useToast();
  const run = useAct(
    () => api.post<{ actions: { kind: string; status: string; error: string | null }[] }>(`/api/prs/${repo}/${number}/ci`),
    [["pr"], ["prs"], ["audit"]],
  );
  const display = describeRunCi(plan.state, canPush);
  const held = (plan.waiting ?? []).join(", ");
  const what =
    plan.state === "gated"
      ? `${t("Adds the label")} ${plan.label}, ${t("which starts the full CI")}`
      : plan.state === "failed"
        ? `${t("Reruns the failed jobs of")} ${plan.reruns.map((r) => r.workflow || `#${r.run_id}`).join(", ")}`
        : "";
  const title =
    plan.state === "approval"
      ? canPush
        ? `${t("GitHub holds these until a maintainer approves running them:")} ${held}. ${t("Approves them as you; read the PR's changes to its workflows first.")}`
        : t("Sign in with GitHub, so the approval comes from you.")
      : what;
  const label =
    plan.state === "approval"
      ? run.isPending
        ? t("Approving…")
        : t("Approve and run CI")
      : run.isPending
        ? t("Starting…")
        : t("Run CI");
  const trigger = (onDone?: () => void) =>
    run.mutate(undefined, {
      onSuccess: (out) => {
        onDone?.();
        const blocked = out.actions.filter((a) => !["executed", "queued", "intent"].includes(a.status));
        if (plan.state === "approval") {
          toast(
            blocked.length
              ? { title: t("Not approved"), body: blocked.map((a) => a.error || a.status).join("; "), icon: "pause" }
              : { title: t("CI approved"), body: `${t("GitHub runs")} ${held}.`, icon: "play" },
          );
        } else {
          toast(
            blocked.length
              ? { title: t("Not run"), body: blocked.map((a) => a.error || a.status).join("; "), icon: "pause" }
              : { title: plan.state === "gated" ? t("CI started") : t("Rerunning failed CI"), body: what, icon: "play" },
          );
        }
      },
      onError: (e) =>
        toast({
          title: plan.state === "approval" ? t("Not approved") : t("Not run"),
          body: String((e as Error).message),
          icon: "x",
        }),
    });
  return { display, disabled: display.disabled || run.isPending, title, label, trigger };
}

/** Get CI going on the PR's head: add the CI gate label, or rerun what failed. The
 * click is the approval; it runs at once unless the policy holds it. */
function RunCiButton({
  repo,
  number,
  plan,
  canPush,
  size,
}: {
  repo: string;
  number: number;
  plan: RunCiPlan;
  canPush: boolean;
  size?: "sm";
}) {
  const t = useT();
  const ci = useRunCiAction(repo, number, plan, canPush);
  if (ci.display.inline === "none") return null;
  if (ci.display.inline === "pill") {
    return (
      <span className="pill status-ok" title={t("CI passed at this commit; there is nothing to run")}>
        <Icon name="check" size={12} />
        {t("CI passed")}
      </span>
    );
  }
  if (ci.display.inline === "running") {
    return (
      <button className={size} disabled title={t("CI is running at this commit")}>
        <span className="pulse" /> {t("CI running")}
      </button>
    );
  }
  return (
    <button className={size} disabled={ci.disabled} title={ci.title} onClick={() => ci.trigger()}>
      <Icon name={plan.state === "approval" ? "shield" : "play"} size={14} />
      {ci.label}
    </button>
  );
}

/** Where this PR stands among the repository's armed PRs: they take turns so a merge
 * does not make the others run their CI twice. */
function MergeQueueLine({ q, number, repo }: { q: NonNullable<PrDetail["merge_queue"]>; number: number; repo: string }) {
  const t = useT();
  const position = q.order.findIndex((e) => e.number === number);
  return (
    <div className="merge-queue small">
      <div>
      <span className="muted">{t("Merge queue")}:</span>{" "}
      {q.order.map((e, i) => (
        <span key={e.number}>
          {i > 0 && " → "}
          {e.number === number ? (
            <strong>
              #{e.number} {t("(this PR)")}
            </strong>
          ) : (
            <Link to={prPath(repo, e.number)} title={e.title}>
              #{e.number}
            </Link>
          )}
          {e.number === q.head && <span className="pill status-info">{t("its turn")}</span>}
        </span>
      ))}
      </div>
      {position > 0 && q.head !== number && (
        <div className="muted">{t("It merges main and runs its CI when its turn comes, so the PRs before it do not make it run CI twice.")}</div>
      )}
    </div>
  );
}
