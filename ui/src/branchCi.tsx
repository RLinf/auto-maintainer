// Default-branch (e.g. main) CI health, diagnosis, rerun, and agent-fix controls.
// Lets maintainers monitor post-merge failures on the default branch and resolve them
// directly: rerun failed runs, diagnose root causes, or have an agent draft a fix PR
// pushed strictly from the approving person's personal fork.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { AgentPicker, useAgentChoice } from "./agentPicker";
import { api, type CiObservation } from "./api";
import { ErrorBox, prPath, Section, Status, useAct, When } from "./components";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { useRepoMachines } from "./machines";
import { openJob } from "./openJob";
import { Popover, Skeleton, useToast } from "./ui";

export interface BranchCheck {
  id: number;
  name: string;
  workflow: string | null;
  status: string;
  conclusion: string | null;
  run_id: number | null;
  run_attempt: number | null;
  details_url: string | null;
  summary: string | null;
}

export interface BranchCiRow {
  repo: string;
  branch: string;
  sha: string;
  state: "none" | "running" | "failed" | "passed";
  passed: number;
  running: number;
  failed: BranchCheck[];
  cancelled: BranchCheck[];
  checks: BranchCheck[];
  recent_merged_prs: {
    number: number;
    title: string;
    author: string;
    url: string;
    merged_at: string | null;
  }[];
  checked_at: string;
  commit_url: string;
  rerunnable_runs: { run_id: number; attempt: number | null; workflow: string | null }[];
  observations: CiObservation[];
  can_fix: boolean;
  can_push: boolean;
  active_jobs: { id: string; playbook: string; status: string; created_at: string }[];
  pending_proposals: { id: string; title: string; base_sha: string; created_at: string }[];
}

export function useBranchCi(repo?: string | null) {
  const qs = repo ? `?repo=${encodeURIComponent(repo)}` : "";
  return useQuery({
    queryKey: ["branch-ci", repo ?? "all"],
    queryFn: () => api.get<{ branches: BranchCiRow[] }>(`/api/branch-ci${qs}`),
    refetchInterval: 30_000,
  });
}

function BranchFixForm({
  row,
  onClose,
}: {
  row: BranchCiRow;
  onClose: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const view = useRepoMachines(row.repo, true);
  const used = (view.data?.machines ?? []).filter((m) => m.used);
  const [lab, setLab] = useState<string | null>(null);
  const [gpu, setGpu] = useState(false);
  const [draft, setDraft] = useState(false);
  const [note, setNote] = useState("");
  const [agent, setAgent] = useAgentChoice("fix");
  const chosen = lab === null ? (used[0]?.name ?? "") : lab;
  const failedNames = row.failed.map((c) => c.name);
  const start = useAct(
    () =>
      api.post<{ event: string; session: { status: string; reason: string | null } | null }>(
        `/api/repos/${row.repo}/branch-ci/fix`,
        {
          jobs: failedNames,
          agent: agent || null,
          lab: chosen || null,
          gpu,
          draft,
          note,
        },
      ),
    [["work"], ["branch-ci"], ["proposals"]],
  );
  return (
    <div className="stack" style={{ gap: 8, padding: 6, width: "min(370px, calc(100vw - 24px))", maxWidth: "100%" }}>
      <span className="small muted">
        {t("An agent inspects recent commits and fixes these failed checks on")} <code>{row.branch}</code>:{" "}
        <strong>{failedNames.join(", ")}</strong>.{" "}
        {t("The fix comes back as a PR proposal pushed from your personal fork (never creating a branch on the target repository).")}
      </span>
      {view.isLoading ? (
        <Skeleton rows={2} />
      ) : (
        <div className="stack" style={{ gap: 4 }} role="radiogroup" aria-label={t("Test machine")}>
          {used.map((m) => (
            <label key={m.name} className={`machine-choice ${chosen === m.name ? "on" : ""}`}>
              <input type="radio" name="branch-fix-machine" checked={chosen === m.name} onChange={() => setLab(m.name)} />
              <span className="stack" style={{ gap: 0 }}>
                <strong className="small">
                  {m.name}
                  {m.mine && <span className="muted"> · {t("your own")}</span>}
                </strong>
                {(m.suited_for || m.description) && <span className="small muted clamp2">{m.suited_for || m.description}</span>}
              </span>
            </label>
          ))}
          <label className={`machine-choice ${chosen === "" ? "on" : ""}`}>
            <input type="radio" name="branch-fix-machine" checked={chosen === ""} onChange={() => setLab("")} />
            <span className="stack" style={{ gap: 0 }}>
              <strong className="small">{t("No test machine")}</strong>
              <span className="small muted">{t("The agent fixes the code without running it.")}</span>
            </span>
          </label>
        </div>
      )}
      {chosen && (
        <label className="small row" style={{ gap: 6 }}>
          <input type="checkbox" checked={gpu} onChange={(e) => setGpu(e.target.checked)} />
          {t("The tests need a GPU")}
        </label>
      )}
      <label className="small row" style={{ gap: 6 }}>
        <input type="checkbox" checked={draft} onChange={(e) => setDraft(e.target.checked)} />
        {t("Open as draft PR")}
      </label>
      <textarea
        className="prose"
        rows={2}
        style={{ minHeight: 0, padding: "6px 10px" }}
        placeholder={t("Anything the agent should know? (optional)")}
        value={note}
        onChange={(e) => setNote(e.target.value)}
      />
      <div className="row">
        <AgentPicker value={agent} onChange={setAgent} task="fix" />
        <button
          className="primary right"
          style={{ flexShrink: 0 }}
          disabled={start.isPending}
          onClick={() =>
            start.mutate(undefined, {
              onSuccess: (out) => {
                onClose();
                setNote("");
                toast({
                  title: t("Fixing default-branch CI"),
                  body: t("The fix will appear under Approvals to open a PR from your fork."),
                  icon: "activity",
                  action: { label: t("Watch"), onClick: () => openJob(out.event) },
                });
              },
            })
          }
        >
          {start.isPending ? t("Starting…") : t("Start fixing")}
        </button>
      </div>
      {!row.can_push && (
        <span className="small muted">{t("Sign in with GitHub to open the fix PR as yourself when it is ready.")}</span>
      )}
      <ErrorBox error={start.error || view.error} />
    </div>
  );
}

export function BranchCiActions({ row, size }: { row: BranchCiRow; size?: "sm" }) {
  const t = useT();
  const toast = useToast();
  const rerun = useAct(() => api.post<{ actions: { id: string; status: string }[] }>(`/api/repos/${row.repo}/branch-ci/rerun`), [
    ["branch-ci"],
    ["audit"],
  ]);
  const diagnose = useAct(() => api.post<{ event: string }>(`/api/repos/${row.repo}/branch-ci/diagnose`), [
    ["work"],
    ["branch-ci"],
    ["ci"],
  ]);

  if (!row.can_fix || !row.failed.length) return null;
  const cls = size ?? "";
  return (
    <span className="row" style={{ gap: 6, flexWrap: "wrap" }}>
      {row.rerunnable_runs.length > 0 && (
        <button
          className={cls}
          disabled={rerun.isPending}
          onClick={() =>
            rerun.mutate(undefined, {
              onSuccess: (out) =>
                toast({
                  title: t("Rerunning failed CI"),
                  body: `${row.repo} (${row.branch}) · ${out.actions.length}`,
                  icon: "refresh",
                }),
              onError: (e) => toast({ title: t("Rerun failed"), body: String((e as Error).message), icon: "x" }),
            })
          }
        >
          <Icon name="refresh" size={14} />
          {rerun.isPending ? t("Rerunning…") : t("Rerun failed CI")}
        </button>
      )}
      <button
        className={cls}
        disabled={diagnose.isPending}
        onClick={() =>
          diagnose.mutate(undefined, {
            onSuccess: (out) =>
              toast({
                title: t("Diagnosing default-branch CI"),
                body: t("The diagnosis will appear under CI health and in Feishu once done."),
                icon: "activity",
                action: { label: t("Watch"), onClick: () => openJob(out.event) },
              }),
            onError: (e) => toast({ title: t("Not started"), body: String((e as Error).message), icon: "x" }),
          })
        }
      >
        <Icon name="search" size={14} />
        {t("Diagnose CI")}
      </button>
      <Popover
        align="right"
        label={t("Fix & open PR")}
        trigger={(isOpen, toggle) => (
          <button
            className={[cls, "primary", isOpen ? "on" : ""].filter(Boolean).join(" ")}
            aria-expanded={isOpen}
            onClick={toggle}
          >
            <Icon name="activity" size={14} />
            {t("Fix & open PR")}
          </button>
        )}
      >
        {(close) => <BranchFixForm row={row} onClose={close} />}
      </Popover>
    </span>
  );
}

export function BranchCiAlertBanner({ repo }: { repo: string | null }) {
  const t = useT();
  const q = useBranchCi(repo);
  const row = (q.data?.branches ?? []).find((b) => (!repo || b.repo === repo) && b.failed.length > 0);
  if (!row) return null;
  return (
    <div
      className="card stack"
      style={{ gap: 8, borderColor: "var(--bad)", background: "color-mix(in srgb, var(--bad) 5%, var(--panel))" }}
    >
      <div className="row" style={{ gap: 8, flexWrap: "wrap", justifyContent: "space-between", alignItems: "center" }}>
        <span className="row small" style={{ gap: 8, color: "var(--bad)", flexWrap: "wrap" }}>
          <Icon name="alert" size={15} />
          <strong>
            {t("Default branch CI failed")}: {row.repo} ({row.branch})
          </strong>
          {row.commit_url ? (
            <a className="mono" href={row.commit_url} target="_blank" rel="noreferrer" style={{ color: "inherit" }}>
              {row.sha.slice(0, 8)}
            </a>
          ) : (
            <code className="mono">{row.sha.slice(0, 8)}</code>
          )}
          <span>·</span>
          <span>{row.failed.map((c) => c.name).slice(0, 4).join(", ")}{row.failed.length > 4 ? ` +${row.failed.length - 4}` : ""}</span>
          <span>·</span>
          <Link to="/ci" style={{ color: "inherit", textDecoration: "underline" }}>
            {t("CI health")}
          </Link>
        </span>
        <BranchCiActions row={row} size="sm" />
      </div>
    </div>
  );
}

export function BranchCiPanel() {
  const t = useT();
  const toast = useToast();
  const client = useQueryClient();
  const q = useBranchCi();
  const refresh = useMutation({
    mutationFn: () => api.get<{ branches: BranchCiRow[] }>("/api/branch-ci?refresh=true"),
    onSuccess: (fresh) => {
      client.setQueryData(["branch-ci", "all"], fresh);
      toast({ title: t("Default-branch CI refreshed"), icon: "refresh" });
    },
    onError: (e) => toast({ title: t("Could not refresh default-branch CI"), body: String((e as Error).message), icon: "x" }),
  });

  const branches = q.data?.branches ?? [];
  const failingCount = branches.filter((b) => b.failed.length > 0).length;

  return (
    <Section
      title={t("Default branch CI")}
      aside={
        <span className="row" style={{ gap: 8 }}>
          {failingCount > 0 && <Status value="failed" label={`${failingCount} ${t("failing")}`} />}
          <button className="sm" disabled={refresh.isPending} onClick={() => refresh.mutate()}>
            <Icon name="refresh" size={13} />
            {refresh.isPending ? t("Refreshing…") : t("Refresh")}
          </button>
        </span>
      }
    >
      <ErrorBox error={q.error} />
      {q.isLoading ? (
        <Skeleton rows={3} />
      ) : branches.length === 0 ? (
        <span className="small muted">{t("No default-branch CI status recorded yet.")}</span>
      ) : (
        <div className="stack" style={{ gap: 12 }}>
          {branches.map((row) => {
            const obsByName = new Map(row.observations.map((o) => [o.check_name, o]));
            const hasFailure = row.failed.length > 0;
            const pillValue = hasFailure ? "failed" : row.state;
            const pillLabel = hasFailure
              ? `${t("Failed")} (${row.failed.length})`
              : row.state === "running"
                ? `${t("Running")} (${row.running})`
                : row.state === "passed"
                  ? `${t("Passed")} (${row.passed})`
                  : t("No checks");
            return (
              <div
                key={row.repo}
                className="card stack"
                style={{
                  gap: 10,
                  borderColor: hasFailure ? "var(--bad)" : undefined,
                }}
              >
                <div className="row" style={{ gap: 8, flexWrap: "wrap", justifyContent: "space-between", alignItems: "center" }}>
                  <span className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                    <strong>{row.repo}</strong>
                    <code className="small">{row.branch}</code>
                    {row.commit_url ? (
                      <a className="mono small" href={row.commit_url} target="_blank" rel="noreferrer">
                        {row.sha.slice(0, 8)}
                      </a>
                    ) : (
                      <code className="small">{row.sha.slice(0, 8)}</code>
                    )}
                    <Status value={pillValue} label={pillLabel} />
                    <span className="small muted">
                      {t("Passed")}: {row.passed}
                      {row.running > 0 ? ` · ${t("Running")}: ${row.running}` : ""}
                      {" · "}
                      <When at={row.checked_at} />
                    </span>
                  </span>
                  <BranchCiActions row={row} size="sm" />
                </div>

                {row.recent_merged_prs.length > 0 && hasFailure && (
                  <div className="small muted row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <span>{t("Recently merged PRs")}:</span>
                    {row.recent_merged_prs.slice(0, 3).map((mp, idx) => (
                      <span key={mp.number}>
                        {idx > 0 && " · "}
                        <Link to={prPath(row.repo, mp.number)}>
                          #{mp.number} {mp.title.slice(0, 48)}
                        </Link>
                        {mp.author ? ` (@${mp.author})` : ""}
                      </span>
                    ))}
                  </div>
                )}

                {hasFailure && (
                  <div className="list">
                    {row.failed.map((chk) => {
                      const obs = obsByName.get(chk.name);
                      const diagText = obs?.root_cause
                        ? `[${obs.root_cause.origin}] ${obs.root_cause.failing}: ${obs.root_cause.cause}`
                        : obs?.explanation || chk.summary || "";
                      return (
                        <div key={chk.id} className="list-row">
                          <Status value="failed" label={chk.conclusion ?? "failed"} />
                          <span className="main">
                            {chk.details_url ? (
                              <a className="t" href={chk.details_url} target="_blank" rel="noreferrer">
                                {chk.workflow ? `${chk.workflow} / ${chk.name}` : chk.name}
                              </a>
                            ) : (
                              <span className="t">{chk.workflow ? `${chk.workflow} / ${chk.name}` : chk.name}</span>
                            )}
                            {diagText && <span className="meta">{diagText}</span>}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}

                {(row.active_jobs.length > 0 || row.pending_proposals.length > 0) && (
                  <div className="row small" style={{ gap: 10, flexWrap: "wrap" }}>
                    {row.active_jobs.map((j) => (
                      <button key={j.id} className="sm" onClick={() => openJob(j.id)}>
                        <Icon name="activity" size={12} />
                        {j.playbook} ({j.status})
                      </button>
                    ))}
                    {row.pending_proposals.map((p) => (
                      <Link key={p.id} to="/inbox" className="button sm">
                        <Icon name="inbox" size={12} />
                        {t("Approve fix PR")}: {p.title.slice(0, 42) || p.id}
                      </Link>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </Section>
  );
}
