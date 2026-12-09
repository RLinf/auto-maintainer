// Task mainlines & Feishu integration UI: data hooks, MainlineBadge, HomeMainlinesBar,
// PrMainlineCard (sidebar override), and FeishuSettingsCard (Settings -> System tab).

import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  api,
  type AlignmentKind,
  type DeliverableStage,
  type FeishuSettingsView,
  type FeishuTestResult,
  type PrMainlineInfo,
  type RepoMainlinesView,
} from "./api";
import { ErrorBox, Section, useAct, When } from "./components";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { ACTIVE, currentBatch, useRepoWork } from "./jobs";
import { openJob } from "./openJob";
import { Skeleton, useToast } from "./ui";

// ---- Data hooks --------------------------------------------------------------------------------

export function useRepoMainlines(repo: string) {
  return useQuery({
    queryKey: ["mainlines", repo],
    queryFn: () => api.get<RepoMainlinesView>(`/api/repos/${repo}/mainlines`),
    enabled: !!repo,
    refetchInterval: (q) => (q.state.data?.active_job ? 8_000 : false),
  });
}

export function useFeishuSettings() {
  return useQuery({
    queryKey: ["settings", "feishu"],
    queryFn: () => api.get<FeishuSettingsView>("/api/settings/feishu"),
  });
}

export function useTriggerMainlineSync(repo: string) {
  return useAct(
    (payload: { mode: "sync" | "align"; agent?: string | null }) =>
      api.post<{ run: string; event: string; agent: string | null }>(`/api/repos/${repo}/mainlines/sync`, payload),
    [["mainlines", repo], ["prs"], ["work"]],
  );
}

// ---- Labels & Badges ---------------------------------------------------------------------------

export const STAGE_LABEL: Record<DeliverableStage, string> = {
  gap: "Gap",
  planned: "Planned",
  in_progress: "In progress",
  in_review: "In review",
  blocked: "Blocked",
  done: "Done",
};

export const ALIGNMENT_LABEL: Record<AlignmentKind, string> = {
  critical_path: "Critical path",
  on_track: "On track",
  off_track: "Off track",
};

export function StagePill({ stage }: { stage: DeliverableStage }) {
  const t = useT();
  return <span className={`ml-stage stage-${stage}`}>{t(STAGE_LABEL[stage])}</span>;
}

export function AlignmentPill({ alignment }: { alignment: AlignmentKind }) {
  const t = useT();
  return <span className={`ml-align align-${alignment}`}>{t(ALIGNMENT_LABEL[alignment])}</span>;
}

export function MainlineBadge({
  m,
  onClick,
  compact = false,
}: {
  m: Pick<
    PrMainlineInfo,
    "mainline_id" | "mainline_title" | "mainline_priority" | "mainline_color" | "alignment" | "deliverable_title" | "rationale" | "overridden"
  >;
  onClick?: () => void;
  compact?: boolean;
}) {
  const t = useT();
  const isCritical = m.alignment === "critical_path";
  const tipParts = [
    `${m.mainline_priority} · ${m.mainline_title}`,
    m.deliverable_title ? `${t("Deliverable")}: ${m.deliverable_title}` : undefined,
    t(ALIGNMENT_LABEL[m.alignment]),
    m.rationale || undefined,
  ].filter(Boolean);
  const cls = `ml-badge cat-${m.mainline_color ?? "blue"}${isCritical ? " critical" : ""}${compact ? " compact" : ""}${onClick ? " clickable" : ""}`;
  const inner = (
    <>
      <Icon name="compass" size={compact ? 10 : 11} />
      <span className="truncate ml-badge-label">{m.mainline_title}</span>
      {isCritical && <span className="ml-badge-prio">{m.mainline_priority}</span>}
    </>
  );
  if (onClick) {
    return (
      <button
        type="button"
        className={cls}
        title={tipParts.join(" · ")}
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
    <span className={cls} title={tipParts.join(" · ")}>
      {inner}
    </span>
  );
}

// ---- Live sync progress banner -----------------------------------------------------------------

export function MainlineSyncProgress({ repo }: { repo: string }) {
  const t = useT();
  const work = useRepoWork(repo, "mainline_sync");
  const qc = useQueryClient();
  const batch = currentBatch(work.data ?? []);
  const active = batch.some((j) => ACTIVE.has(j.status));
  useEffect(() => {
    if (!active && batch.length > 0) {
      qc.invalidateQueries({ queryKey: ["mainlines", repo] });
      qc.invalidateQueries({ queryKey: ["prs"] });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);
  if (!batch.length) return null;
  const latest = batch[0];
  const lastStep = latest.steps?.[latest.steps.length - 1];
  return (
    <section className="card classify-progress" aria-label={t("Mainline & Feishu sync")}>
      <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
        <span className={`work-icon ${active ? "live" : ""}`}>
          <Icon name="compass" size={15} />
        </span>
        <strong>{active ? t("Syncing mainlines & Feishu docs") : t("Mainline sync finished")}</strong>
        {lastStep?.text && <span className="small muted">{lastStep.text}</span>}
        <span className="spacer" />
        <button type="button" className="ghost sm" onClick={() => openJob(latest.id)}>
          {t("Watch")}
        </button>
      </div>
    </section>
  );
}

// ---- Home page Mainlines Bar -------------------------------------------------------------------

export function HomeMainlinesBar({
  repo,
  activeMainline,
  onPickMainline,
}: {
  repo: string;
  activeMainline: string | null;
  onPickMainline: (id: string | null) => void;
}) {
  const t = useT();
  const q = useRepoMainlines(repo);
  if (!repo || q.isLoading) return null;
  const data = q.data;
  if (!data) return null;

  const activeSummaries = data.summaries.filter((s) => s.status === "active");
  const hasDraft = !!data.draft;
  if (activeSummaries.length === 0 && !hasDraft) return null;

  const fr = data.focus_ratio;
  const totalOpen = Math.max(fr.total_open, 1);
  const alignedPct = Math.round(((fr.critical_path + fr.on_track) / totalOpen) * 100);
  const gapCount = data.gaps.length;
  const driftCount = data.drifts.length;

  return (
    <section className="card home-mainlines">
      <div className="home-cat-head">
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Icon name="compass" size={16} />
          <strong style={{ fontSize: 15 }}>{t("Task mainlines")}</strong>
          {fr.total_open > 0 && (
            <span className="small muted" title={t("Share of open PRs aligned to active mainlines")}>
              {alignedPct}% {t("aligned")} · {fr.critical_path} {t("critical")} · {fr.off_track} {t("off-track")}
            </span>
          )}
          {gapCount > 0 && (
            <Link to={`/roadmap?repo=${encodeURIComponent(repo)}&tab=gaps`} className="ml-alert-chip warn">
              {gapCount} {t("gaps")}
            </Link>
          )}
          {driftCount > 0 && (
            <Link to={`/roadmap?repo=${encodeURIComponent(repo)}&tab=gaps`} className="ml-alert-chip bad">
              {driftCount} {t("drifts")}
            </Link>
          )}
          {hasDraft && (
            <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="ml-alert-chip info">
              {t("Draft ready")}
            </Link>
          )}
        </div>
        <div className="row" style={{ gap: 6 }}>
          {activeMainline && (
            <button type="button" className="ghost sm" onClick={() => onPickMainline(null)}>
              {t("Clear filter")}
            </button>
          )}
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="btn ghost sm">
            {t("Open roadmap")} →
          </Link>
        </div>
      </div>

      {activeSummaries.length > 0 && (
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          {activeSummaries.map((s) => {
            const on = activeMainline === s.id;
            const pct = s.progress_pct ?? (s.total_deliverables > 0 ? Math.round((s.done_deliverables / s.total_deliverables) * 100) : 0);
            return (
              <button
                key={s.id}
                type="button"
                className={`cat-chip cat-${s.color}${on ? " on" : ""}`}
                onClick={() => onPickMainline(on ? null : s.id)}
                title={`${s.priority} · ${s.title}${s.milestone ? ` · ${s.milestone}` : ""}`}
              >
                <span className={`cat-dot cat-dot-${s.color}`} />
                <span className="ml-chip-prio">{s.priority}</span>
                <span>{s.title}</span>
                <span className="n">{s.open_pr_count}</span>
                {s.total_deliverables > 0 && (
                  <span className="sub-n">
                    {s.done_deliverables}/{s.total_deliverables} ({pct}%)
                  </span>
                )}
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

// ---- PR Detail sidebar Mainline card -----------------------------------------------------------

export function PrMainlineCard({
  repo,
  number,
  mainline,
}: {
  repo: string;
  number: number;
  mainline?: PrMainlineInfo | null;
}) {
  const t = useT();
  const toast = useToast();
  const road = useRepoMainlines(repo);
  const [editing, setEditing] = useState(false);
  const [mlId, setMlId] = useState(mainline?.mainline_id ?? "");
  const [delivId, setDelivId] = useState(mainline?.deliverable_id ?? "");
  const [alignment, setAlignment] = useState<AlignmentKind>(mainline?.alignment ?? "on_track");

  const mainlines = road.data?.roadmap?.mainlines ?? [];
  const activeMainlines = mainlines.filter((m) => m.status === "active");
  const selectedMl = mainlines.find((m) => m.id === mlId);

  const save = useAct(
    (payload: { mainline_id?: string | null; deliverable_id?: string | null; alignment?: AlignmentKind; reset?: boolean }) =>
      api.put<{ mainline: PrMainlineInfo | null }>(`/api/prs/${repo}/${number}/mainline`, payload),
    [["pr"], ["prs"], ["mainlines", repo]],
  );

  // Don't clutter PR sidebar if the repo hasn't configured mainlines at all
  if (!road.isLoading && mainlines.length === 0 && !mainline) return null;

  const openEdit = () => {
    setMlId(mainline?.mainline_id ?? "");
    setDelivId(mainline?.deliverable_id ?? "");
    setAlignment(mainline?.alignment ?? (mainline?.mainline_id ? "on_track" : "off_track"));
    setEditing(true);
  };

  const apply = () => {
    save.mutate(
      {
        mainline_id: mlId || null,
        deliverable_id: mlId && delivId ? delivId : null,
        alignment: mlId ? alignment : "off_track",
      },
      {
        onSuccess: () => {
          setEditing(false);
          toast({ title: t("Mainline alignment updated"), icon: "check" });
        },
      },
    );
  };

  return (
    <Section
      title={t("Task mainline")}
      aside={
        !editing && (
          <button type="button" className="ghost sm" onClick={openEdit}>
            {mainline ? t("Change") : t("Assign")}
          </button>
        )
      }
    >
      {editing ? (
        <div className="stack" style={{ gap: 8 }}>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Mainline")}</span>
            <select
              value={mlId}
              onChange={(e) => {
                const next = e.target.value;
                setMlId(next);
                setDelivId("");
                setAlignment(next ? "on_track" : "off_track");
              }}
            >
              <option value="">{t("Off-track / No mainline")}</option>
              {activeMainlines.map((m) => (
                <option key={m.id} value={m.id}>
                  [{m.priority}] {m.title}
                </option>
              ))}
            </select>
          </label>
          {selectedMl && selectedMl.deliverables.length > 0 && (
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">{t("Deliverable")}</span>
              <select value={delivId} onChange={(e) => setDelivId(e.target.value)}>
                <option value="">{t("General / no specific deliverable")}</option>
                {selectedMl.deliverables.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.title}
                  </option>
                ))}
              </select>
            </label>
          )}
          {mlId && (
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">{t("Alignment")}</span>
              <select value={alignment} onChange={(e) => setAlignment(e.target.value as AlignmentKind)}>
                <option value="critical_path">{t("Critical path")}</option>
                <option value="on_track">{t("On track")}</option>
                <option value="off_track">{t("Off track")}</option>
              </select>
            </label>
          )}
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            <button type="button" className="primary sm" disabled={save.isPending} onClick={apply}>
              {save.isPending ? t("Saving…") : t("Save")}
            </button>
            {mainline?.overridden && (
              <button
                type="button"
                className="ghost sm"
                disabled={save.isPending}
                onClick={() =>
                  save.mutate(
                    { reset: true },
                    {
                      onSuccess: () => {
                        setEditing(false);
                        toast({ title: t("Reset to automatic alignment"), icon: "check" });
                      },
                    },
                  )
                }
              >
                {t("Reset")}
              </button>
            )}
            <button type="button" className="ghost sm" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
          </div>
          <ErrorBox error={save.error} />
        </div>
      ) : mainline ? (
        <div className="stack" style={{ gap: 8 }}>
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            <MainlineBadge m={mainline} />
            <AlignmentPill alignment={mainline.alignment} />
          </div>
          {mainline.deliverable_title && (
            <div className="small">
              <span className="muted">{t("Deliverable")}: </span>
              <strong>{mainline.deliverable_title}</strong>
            </div>
          )}
          {mainline.rationale && <div className="small muted">{mainline.rationale}</div>}
          <div className="row" style={{ gap: 8 }}>
            <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="small">
              {t("View roadmap")} →
            </Link>
          </div>
        </div>
      ) : (
        <div className="stack" style={{ gap: 6 }}>
          <div className="row" style={{ gap: 6 }}>
            <AlignmentPill alignment="off_track" />
            <span className="small muted">{t("Not linked to an active mainline.")}</span>
          </div>
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="small">
            {t("View roadmap")} →
          </Link>
        </div>
      )}
    </Section>
  );
}

// ---- Settings -> System: Feishu Integration Card -----------------------------------------------

const FEISHU_SECRET_META: Record<string, { label: string; hint: string; placeholder: string }> = {
  FEISHU_APP_ID: {
    label: "Feishu App ID",
    hint: "Self-built app ID from Feishu Open Platform (cli_...)",
    placeholder: "cli_a1b2c3d4...",
  },
  FEISHU_APP_SECRET: {
    label: "Feishu App Secret",
    hint: "Self-built app secret; stored encrypted in the host SecretStore only",
    placeholder: "••••••••",
  },
  FEISHU_WEBHOOK_URL: {
    label: "Feishu Bot Webhook URL (optional)",
    hint: "Custom group bot webhook for sending test cards and digests",
    placeholder: "https://open.feishu.cn/open-apis/bot/v2/hook/...",
  },
};

export function FeishuSettingsCard() {
  const t = useT();
  const toast = useToast();
  const q = useFeishuSettings();
  const [editing, setEditing] = useState<string | null>(null);
  const [draftValue, setDraftValue] = useState("");
  const [testResult, setTestResult] = useState<FeishuTestResult | null>(null);

  const saveSecret = useAct(
    ({ name, value }: { name: string; value: string }) => api.put(`/api/settings/secrets/${name}`, { value }),
    [["settings", "feishu"], ["settings"], ["mainlines"]],
  );
  const delSecret = useAct(
    (name: string) => api.del(`/api/settings/secrets/${name}`),
    [["settings", "feishu"], ["settings"], ["mainlines"]],
  );
  const runTest = useAct(
    (payload: { send_test_card: boolean }) => api.post<FeishuTestResult>("/api/settings/feishu/test", payload),
    [["settings", "feishu"]],
  );

  const data = q.data;

  return (
    <Section
      title={t("Feishu integration")}
      aside={
        data && (
          <span className={`pill ${data.app_configured ? "status-ok" : "status-idle"}`}>
            {data.app_configured ? t("Connected") : t("Not configured")}
          </span>
        )
      }
    >
      <p className="small muted" style={{ marginTop: 0 }}>
        {t("Connect a Feishu internal app so auto-maintainer can read Docx, Wiki, and Bitable planning docs directly and send interactive alerts. Credentials never enter the memory repository.")}
      </p>
      {q.isLoading ? (
        <Skeleton rows={3} />
      ) : q.error ? (
        <ErrorBox error={q.error} />
      ) : data ? (
        <div className="stack" style={{ gap: 10 }}>
          <div className="list">
            {data.secrets.map((sec) => {
              const meta = FEISHU_SECRET_META[sec.name] ?? { label: sec.name, hint: "", placeholder: "" };
              const isEdit = editing === sec.name;
              return (
                <div key={sec.name} className="list-row feishu-secret-row">
                  <div className="stack tax-grow" style={{ gap: 2 }}>
                    <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                      <strong>{t(meta.label)}</strong>
                      <code className="small muted">{sec.name}</code>
                      <span className={`pill ${sec.configured ? "status-ok" : "status-idle"}`}>
                        {sec.configured ? (sec.source === "host" ? t("From host env") : t("Saved")) : t("Missing")}
                      </span>
                    </div>
                    <span className="small muted">{t(meta.hint)}</span>
                    {sec.updated_at && (
                      <span className="small muted">
                        {t("Updated")} <When at={sec.updated_at} />
                        {sec.updated_by ? ` · @${sec.updated_by}` : ""}
                      </span>
                    )}
                    {isEdit && (
                      <div className="row" style={{ gap: 6, marginTop: 6, flexWrap: "wrap" }}>
                        <input
                          type={sec.name === "FEISHU_APP_SECRET" ? "password" : "text"}
                          value={draftValue}
                          onChange={(e) => setDraftValue(e.target.value)}
                          placeholder={meta.placeholder}
                          className="tax-grow"
                          autoFocus
                        />
                        <button
                          type="button"
                          className="primary sm"
                          disabled={!draftValue.trim() || saveSecret.isPending}
                          onClick={() =>
                            saveSecret.mutate(
                              { name: sec.name, value: draftValue.trim() },
                              {
                                onSuccess: () => {
                                  setEditing(null);
                                  setDraftValue("");
                                  toast({ title: `${sec.name} ${t("saved")}`, icon: "check" });
                                },
                              },
                            )
                          }
                        >
                          {t("Save")}
                        </button>
                        <button
                          type="button"
                          className="ghost sm"
                          onClick={() => {
                            setEditing(null);
                            setDraftValue("");
                          }}
                        >
                          {t("Cancel")}
                        </button>
                      </div>
                    )}
                  </div>
                  {data.can_configure && !isEdit && (
                    <div className="row" style={{ gap: 6 }}>
                      <button
                        type="button"
                        className="sm"
                        onClick={() => {
                          setEditing(sec.name);
                          setDraftValue("");
                        }}
                      >
                        {sec.configured ? t("Update") : t("Set")}
                      </button>
                      {sec.configured && sec.source === "dashboard" && (
                        <button
                          type="button"
                          className="ghost sm"
                          disabled={delSecret.isPending}
                          onClick={() =>
                            delSecret.mutate(sec.name, {
                              onSuccess: () => toast({ title: `${sec.name} ${t("removed")}`, icon: "check" }),
                            })
                          }
                        >
                          {t("Remove")}
                        </button>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          {!data.can_configure && data.reason && <div className="small muted">{data.reason}</div>}

          {data.can_configure && (
            <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
              <button
                type="button"
                className="sm"
                disabled={(!data.app_configured && !data.webhook_configured) || runTest.isPending}
                onClick={() =>
                  runTest.mutate(
                    { send_test_card: false },
                    { onSuccess: (res) => setTestResult(res) },
                  )
                }
              >
                <Icon name="refresh" size={14} />
                {runTest.isPending ? t("Testing…") : t("Test connection")}
              </button>
              {data.webhook_configured && (
                <button
                  type="button"
                  className="ghost sm"
                  disabled={runTest.isPending}
                  onClick={() =>
                    runTest.mutate(
                      { send_test_card: true },
                      {
                        onSuccess: (res) => {
                          setTestResult(res);
                          if (res.card_sent) toast({ title: t("Test card sent to Feishu"), icon: "check" });
                        },
                      },
                    )
                  }
                >
                  <Icon name="send" size={14} />
                  {t("Send test card")}
                </button>
              )}
              <Link to="/roadmap" className="btn ghost sm right">
                {t("Manage Feishu docs")} →
              </Link>
            </div>
          )}

          {testResult && (
            <div className={`feishu-test-banner ${testResult.ok ? "ok" : "bad"}`}>
              <Icon name={testResult.ok ? "check" : "alert"} size={14} />
              <span>
                {testResult.ok ? t("Feishu connection verified.") : `${t("Connection failed")}: ${testResult.detail || t("unknown error")}`}
                {testResult.card_sent === true && ` · ${t("Test card sent.")}`}
                {testResult.card_error && ` · ${t("Card error")}: ${testResult.card_error}`}
              </span>
            </div>
          )}

          <ErrorBox error={saveSecret.error || delSecret.error || runTest.error} />
        </div>
      ) : null}
    </Section>
  );
}
