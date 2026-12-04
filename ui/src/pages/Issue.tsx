// One issue: body & comments, priority & category with manual override, one-click
// verification against the codebase, and editable reply drafts ready to post.

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api, type IssueCategory, type IssueDetail, type Me } from "../api";
import { AgentPicker, useAgentChoice } from "../agentPicker";
import { Person } from "../avatar";
import { Empty, ErrorBox, Labels, PageHead, Section, Status, Tier, useAct, When } from "../components";
import { forgeOf } from "../forges";
import { useLang, useT } from "../i18n";
import { Icon } from "../icons";
import { ACTIVE, usePrWork, WorkRow } from "../jobs";
import { Markdown } from "../markdown";
import { openJob } from "../openJob";
import { ProposalCard } from "../proposal";
import { Skeleton, useToast } from "../ui";
import { CATEGORY_LABELS, CategoryPill, VerdictPill } from "./Issues";
import { IssueTracker } from "./IssueTracker";

const DIMENSIONS: { key: string; label: string }[] = [
  { key: "severity", label: "Severity" },
  { key: "impact", label: "Impact" },
  { key: "strategic", label: "Strategic" },
  { key: "clarity", label: "Clarity" },
];

export default function IssuePage({ me }: { me: Me }) {
  const t = useT();
  const { lang } = useLang();
  const toast = useToast();
  const rest = useParams()["*"] ?? "";
  const split = rest.lastIndexOf("/");
  const full = split > 0 ? rest.slice(0, split) : "";
  const number = split > 0 ? rest.slice(split + 1) : "";
  const num = Number(number);
  const base = `/api/issues/${full}/${number}`;

  const detail = useQuery({
    queryKey: ["issue", full, number],
    queryFn: () => api.get<IssueDetail>(base),
    enabled: !!full && !!number && !Number.isNaN(num),
  });
  const work = usePrWork(full, num);

  const [agent, setAgent] = useAgentChoice("issue_diagnose");
  const [showInstructions, setShowInstructions] = useState(false);
  const [instructions, setInstructions] = useState("");
  const [writingDraft, setWritingDraft] = useState(false);
  const [manualDraft, setManualDraft] = useState("");

  const keys = [["issue", full, number], ["issues"], ["proposals"], ["work"]];
  const diagnose = useAct(
    () =>
      api.post<{ run: string; event: string }>(`${base}/diagnose`, {
        agent: agent || null,
        instructions: instructions.trim(),
      }),
    keys,
  );
  const evaluate = useAct(
    () => api.post<{ run: string; event: string }>(`${base}/evaluate`, { agent: agent || null }),
    keys,
  );
  const refresh = useAct(() => api.post(`${base}/refresh`, {}), keys);
  const createDraft = useAct(
    (body: string) => api.post<{ proposal_id: string | null }>(`${base}/draft`, { body }),
    keys,
  );

  if (detail.isLoading) {
    return (
      <div className="card">
        <Skeleton rows={8} />
      </div>
    );
  }
  if (detail.error || !detail.data) return <ErrorBox error={detail.error} />;

  const d = detail.data;
  const issue = d.issue;
  const ev = d.evaluation;
  const diag = d.diagnosis;
  const forgeName = forgeOf(full).terms.forge_name;
  const openOnForge =
    forgeName === "GitHub" || forgeName === "GitLab"
      ? t(`Open on ${forgeName}`)
      : lang === "zh"
        ? `在 ${forgeName} 打开`
        : `Open on ${forgeName}`;

  const issueJobs = (work.data ?? []).filter(
    (j) =>
      j.playbook === "issue_diagnose" ||
      j.playbook === "issue_evaluate" ||
      j.playbook === "issue_comment_triage",
  );
  const activeJob = issueJobs.find((j) => ACTIVE.has(j.status));
  const triaging = issueJobs.some((j) => j.playbook === "issue_comment_triage" && ACTIVE.has(j.status));
  const mutationError = diagnose.error || evaluate.error || refresh.error || createDraft.error;

  const startDiagnose = () => {
    diagnose.mutate(undefined, {
      onSuccess: (res) => {
        setShowInstructions(false);
        setInstructions("");
        toast({
          title: res.run === "joined" ? t("Verification already running") : t("Issue verification started"),
          body: t("Watch the agent inspect the codebase; an editable reply draft will appear here."),
          icon: "issue",
          action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
        });
      },
    });
  };

  return (
    <div className="stack" style={{ gap: 16 }}>
      <PageHead
        crumbs={[{ label: t("Issues"), to: "/issues" }]}
        title={issue.title}
        sub={
          <span className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <Tier tier={ev.tier} />
            <CategoryPill category={ev.effective_category} base={ev.base_category} />
            {diag && <VerdictPill verdict={diag.verdict} confidence={diag.confidence} />}
            <span className="small muted">
              #{issue.number} · <Person login={issue.author} /> · {t("opened")} <When at={issue.created_at} />
            </span>
            {issue.labels.length > 0 && <Labels labels={issue.labels} />}
          </span>
        }
        actions={
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <AgentPicker task="issue_diagnose" value={agent} onChange={setAgent} compact />
            <button className="primary sm" disabled={diagnose.isPending} onClick={startDiagnose}>
              <Icon name="sparkles" size={14} />
              {diagnose.isPending ? t("Starting…") : t("Verify & draft reply")}
            </button>
            <button
              className="sm"
              disabled={evaluate.isPending}
              onClick={() =>
                evaluate.mutate(undefined, {
                  onSuccess: (res) =>
                    toast({
                      title: t("Issue priority evaluation started"),
                      icon: "sort",
                      action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
                    }),
                })
              }
            >
              <Icon name="sort" size={14} />
              {t("Score again")}
            </button>
            <button
              className="ghost sm"
              title={t("Add extra verification instructions")}
              onClick={() => setShowInstructions((v) => !v)}
            >
              <Icon name="pencil" size={14} />
            </button>
            <button
              className="ghost sm"
              disabled={refresh.isPending}
              title={t("Refresh from forge")}
              onClick={() => refresh.mutate(undefined)}
            >
              <Icon name="refresh" size={14} />
            </button>
            {issue.url && (
              <a href={issue.url} target="_blank" rel="noreferrer" className="btn ghost sm">
                {openOnForge} <Icon name="external" size={13} />
              </a>
            )}
          </div>
        }
      />

      {showInstructions && (
        <div className="card stack" style={{ gap: 8 }}>
          <label className="small" htmlFor="issue-verify-instructions">
            {t("Extra verification instructions (optional)")}
          </label>
          <textarea
            id="issue-verify-instructions"
            rows={2}
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
            placeholder={t("e.g., Check if PR #1234 already fixed this, or focus on the FSDP worker config.")}
          />
          <div className="row" style={{ gap: 8 }}>
            <button className="primary sm" disabled={diagnose.isPending} onClick={startDiagnose}>
              <Icon name="sparkles" size={14} />
              {t("Run verification with instructions")}
            </button>
            <button className="ghost sm" onClick={() => setShowInstructions(false)}>
              {t("Cancel")}
            </button>
          </div>
        </div>
      )}

      {mutationError && <ErrorBox error={mutationError} />}

      <div className="split">
        <div className="stack" style={{ gap: 16, minWidth: 0 }}>
          {issueJobs.length > 0 && (
            <Section
              title={t("Agent work on this issue")}
              aside={
                activeJob && (
                  <span className="pill status-info">
                    <span className="pulse" /> {t("Working")}
                  </span>
                )
              }
            >
              <div className="list">
                {issueJobs.slice(0, 5).map((j) => (
                  <WorkRow key={j.id} job={j} me={me.login} />
                ))}
              </div>
            </Section>
          )}

          <Section
            title={d.tracking ? t("Editable drafts & body edits") : t("Editable reply drafts")}
            aside={
              <button className="ghost sm" onClick={() => setWritingDraft((v) => !v)}>
                <Icon name="pencil" size={13} />
                {writingDraft ? t("Close") : t("Write reply draft")}
              </button>
            }
          >
            <div className="stack" style={{ gap: 12 }}>
              {writingDraft && (
                <div className="stack" style={{ gap: 8, paddingBottom: 8, borderBottom: "1px solid var(--border)" }}>
                  <textarea
                    rows={5}
                    value={manualDraft}
                    onChange={(e) => setManualDraft(e.target.value)}
                    placeholder={t("Write a reply draft in Markdown; you can edit and post it as yourself or as the service.")}
                  />
                  <div className="row" style={{ gap: 8 }}>
                    <button
                      className="primary sm"
                      disabled={createDraft.isPending || !manualDraft.trim()}
                      onClick={() =>
                        createDraft.mutate(manualDraft.trim(), {
                          onSuccess: () => {
                            setManualDraft("");
                            setWritingDraft(false);
                            toast({ title: t("Reply draft created"), icon: "check" });
                          },
                        })
                      }
                    >
                      {t("Create draft")}
                    </button>
                    <button className="ghost sm" onClick={() => setWritingDraft(false)}>
                      {t("Cancel")}
                    </button>
                  </div>
                </div>
              )}
              {d.proposals.length > 0 ? (
                d.proposals.map((prop) => <ProposalCard key={prop.id} proposal={prop} />)
              ) : (
                <div className="small muted">
                  {d.tracking
                    ? t("No pending drafts or body edits yet. Stage updates from the task board or click \"AI draft reply\" on any comment below.")
                    : t("No pending reply drafts yet. Click \"Verify & draft reply\" to inspect the codebase and generate one, or write a draft manually.")}
                </div>
              )}
            </div>
          </Section>

          {d.tracking && d.tracking.tasks.length > 0 ? (
            <IssueTracker
              board={d.tracking}
              issueBody={issue.body}
              issueComments={issue.comments}
              base={base}
              agent={agent}
              keys={keys}
              triaging={triaging}
            />
          ) : (
            <>
              <Section
                title={t("Verification & diagnosis")}
                aside={
                  diag && (
                    <span className="row" style={{ gap: 6 }}>
                      <VerdictPill verdict={diag.verdict} confidence={diag.confidence} />
                      <span className="small muted">
                        <When at={diag.diagnosed_at} />
                      </span>
                    </span>
                  )
                }
              >
                {diag ? (
                  <div className="stack" style={{ gap: 10 }}>
                    <div style={{ fontWeight: 500 }}>{diag.summary}</div>
                    {diag.evidence.length > 0 && (
                      <div className="stack" style={{ gap: 4 }}>
                        <div className="small muted" style={{ fontWeight: 600 }}>
                          {t("Evidence from codebase")}
                        </div>
                        <ul style={{ margin: 0, paddingLeft: 18 }}>
                          {diag.evidence.map((item, i) => (
                            <li key={i} className="small" style={{ marginBottom: 4 }}>
                              <Markdown text={item} />
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                    {diag.suggested_labels.length > 0 && (
                      <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                        <span className="small muted">{t("Suggested labels")}:</span>
                        <Labels labels={diag.suggested_labels} />
                      </div>
                    )}
                    <div className="small muted">
                      {t("Confidence")}: {t(diag.confidence)} · {diag.diagnosed_by}
                    </div>
                  </div>
                ) : (
                  <Empty icon="issue">
                    {t("Not verified yet. Click \"Verify & draft reply\" to check whether this issue is real or reasonable against the current codebase.")}
                  </Empty>
                )}
              </Section>

              <Section title={t("Description")}>
                {issue.body ? <Markdown text={issue.body} /> : <span className="small muted">{t("No description provided.")}</span>}
              </Section>

              <Section title={`${t("Comments")} (${issue.comments.length})`}>
                {issue.comments.length === 0 ? (
                  <span className="small muted">{t("No comments yet.")}</span>
                ) : (
                  <div className="stack" style={{ gap: 12 }}>
                    {issue.comments.map((c) => (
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
            </>
          )}
        </div>

        <aside className="side">
          <IssuePriorityCard base={base} d={d} />
          {d.actions.length > 0 && (
            <Section title={t("Reply & label history")}>
              <div className="list">
                {d.actions.slice(0, 10).map((a) => (
                  <div key={a.action.id} className="list-row">
                    <span className="main">
                      <span className="t small">
                        {a.action.kind === "issue.comment"
                          ? t("Comment on an issue")
                          : a.action.kind === "issue.edit"
                            ? t("Edit the issue")
                            : t("Label an issue")}
                      </span>
                      <span className="meta">
                        <When at={a.updated_at} />
                        {a.approver ? ` · ${a.approver}` : ""}
                      </span>
                    </span>
                    <Status value={a.status} />
                  </div>
                ))}
              </div>
            </Section>
          )}
          <div className="small muted" style={{ padding: "0 4px" }}>
            <Link to="/issues">← {t("Back to Issues")}</Link>
          </div>
        </aside>
      </div>
    </div>
  );
}

function IssuePriorityCard({ base, d }: { base: string; d: IssueDetail }) {
  const t = useT();
  const toast = useToast();
  const ev = d.evaluation;
  const [editing, setEditing] = useState(false);
  const [tier, setTier] = useState(ev.tier_override ?? "");
  const [category, setCategory] = useState<IssueCategory>(ev.effective_category);
  const [reason, setReason] = useState(ev.override_reason ?? "");

  const save = useAct(
    () =>
      api.post(`${base}/override`, {
        tier,
        category,
        reason,
      }),
    [["issue", ev.repo, String(ev.number)], ["issues"]],
  );

  return (
    <Section
      title={t("Priority & classification")}
      aside={
        <button
          className="ghost sm"
          onClick={() => {
            setTier(ev.tier_override ?? "");
            setCategory(ev.effective_category);
            setReason(ev.override_reason ?? "");
            setEditing((v) => !v);
          }}
        >
          {editing ? t("Cancel") : t("Override")}
        </button>
      }
    >
      <div className="stack" style={{ gap: 10 }}>
        <div className="row" style={{ gap: 10, alignItems: "center" }}>
          <Tier tier={ev.tier} />
          <strong className="num" style={{ fontSize: 18 }}>
            {ev.total.toFixed(1)}
          </strong>
          <CategoryPill category={ev.effective_category} base={ev.base_category} />
        </div>

        <div className="small muted">
          {t("Base priority")}: <strong>{ev.base_category.toFixed(0)}</strong>
          {ev.dimension_score > 0 ? ` · ${t("Dimension score")}: ${ev.dimension_score.toFixed(1)}` : ""}
          {ev.boost > 0 ? ` · ${t("Goal boost")}: +${ev.boost.toFixed(1)}` : ""}
          {" · "}
          {ev.evaluated_by === "agent" ? t("Scored by agent") : t("Base heuristic")}
        </div>

        {ev.summary && <div className="small">{ev.summary}</div>}
        {ev.rationale && <div className="small muted">{ev.rationale}</div>}

        {Object.keys(ev.scores).length > 0 && (
          <dl className="props" style={{ margin: 0 }}>
            {DIMENSIONS.filter((dim) => ev.scores[dim.key] != null).map((dim) => (
              <div key={dim.key} style={{ display: "contents" }}>
                <dt className="small muted">{t(dim.label)}</dt>
                <dd className="small num">{ev.scores[dim.key].toFixed(1)} / 10</dd>
              </div>
            ))}
          </dl>
        )}

        {ev.override_by && (
          <div className="small muted">
            {t("Overridden by")} {ev.override_by}
            {ev.override_reason ? `: ${ev.override_reason}` : ""}
          </div>
        )}

        {editing && (
          <div className="stack" style={{ gap: 8, paddingTop: 8, borderTop: "1px solid var(--border)" }}>
            <label className="small">
              {t("Issue type")}
              <select
                value={category}
                onChange={(e) => setCategory(e.target.value as IssueCategory)}
                style={{ width: "100%", marginTop: 4 }}
              >
                {d.categories.map((cat) => (
                  <option key={cat} value={cat}>
                    {t(CATEGORY_LABELS[cat])} ({t("Base priority")} {d.base_category_scores[cat]})
                  </option>
                ))}
              </select>
            </label>
            <label className="small">
              {t("Priority tier override")}
              <select value={tier} onChange={(e) => setTier(e.target.value)} style={{ width: "100%", marginTop: 4 }}>
                <option value="">{t("Automatic (from score)")}</option>
                {d.tiers.map((x) => (
                  <option key={x} value={x}>
                    {x}
                  </option>
                ))}
              </select>
            </label>
            <label className="small">
              {t("Reason (optional)")}
              <input
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder={t("Why adjust this priority or category?")}
                style={{ width: "100%", marginTop: 4 }}
              />
            </label>
            {save.error && <ErrorBox error={save.error} />}
            <button
              className="primary sm"
              disabled={save.isPending}
              onClick={() =>
                save.mutate(undefined, {
                  onSuccess: () => {
                    setEditing(false);
                    toast({ title: t("Issue priority updated"), icon: "check" });
                  },
                })
              }
            >
              {t("Save")}
            </button>
          </div>
        )}
      </div>
    </Section>
  );
}
