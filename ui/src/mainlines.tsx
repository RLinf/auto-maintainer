// Task mainlines & Feishu integration UI: data hooks, MainlineBadge, HomeMainlinesBar,
// PrMainlineCard (sidebar override), and FeishuSettingsCard (Settings -> System tab).

import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  api,
  type AlignmentKind,
  type DeliverableStage,
  type FeishuFeedbackResult,
  type FeishuSettingsView,
  type FeishuSourceKind,
  type FeishuTestResult,
  type PrMainlineInfo,
  type PrRow,
  type RepoMainlinesView,
} from "./api";
import { ErrorBox, Section, useAct, When } from "./components";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { ACTIVE, currentBatch, useRepoWork } from "./jobs";
import { openJob } from "./openJob";
import { useRememberedCollapse, useRepoTaxonomy } from "./taxonomy";
import { startTour } from "./tour";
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

export function usePushFeishuFeedback(repo: string) {
  return useAct(
    (payload: {
      write_docs?: boolean;
      notify_users?: boolean;
      notify_group?: boolean;
      source_ids?: string[] | null;
      logins?: string[] | null;
    }) => api.post<FeishuFeedbackResult>(`/api/repos/${repo}/mainlines/feishu-feedback`, payload),
    [["mainlines", repo], ["dispatch", repo]],
  );
}

/** Unified single badge per PR: merges Track/Category + Deliverable/Topic into one crisp pill. */
export function ProjectBadge({
  pr,
  onClick,
  compact = false,
}: {
  pr: Pick<PrRow, "mainline" | "classification">;
  onClick?: () => void;
  compact?: boolean;
}) {
  const ml = pr.mainline;
  const cls = pr.classification;
  if (!ml && !cls) return null;

  const color = ml?.mainline_color ?? cls?.category_color ?? "slate";
  const isCritical = ml?.alignment === "critical_path";
  const primary = ml ? ml.mainline_title : cls!.category_label;
  const secondary = ml ? (ml.deliverable_title || cls?.topic_title || null) : (cls?.topic_title || null);
  const label = compact ? primary : (secondary && secondary !== primary ? `${primary} · ${secondary}` : primary);
  const tip = [
    secondary && secondary !== primary ? `${primary} · ${secondary}` : primary,
    ml?.rationale,
    cls?.rationale,
    cls?.topic_overlap ? `⚠ ${cls.topic_overlap}` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  const inner = (
    <>
      <span className="cat-dot" aria-hidden="true" />
      <span className="ml-badge-label">{label}</span>
    </>
  );

  const className = `project-badge cat-${color}${isCritical ? " critical" : ""}${compact ? " compact" : ""}${onClick ? " clickable" : ""}`;
  if (onClick) {
    return (
      <button
        type="button"
        className={className}
        title={tip || label}
        onClick={(e) => {
          e.preventDefault();
          e.stopPropagation();
          onClick();
        }}
      >
        {inner}
      </button>
    );
  }
  return (
    <span className={className} title={tip || label}>
      {inner}
    </span>
  );
}

/** Single compact project pulse bar on Home replacing the 4 stacked overview cards. */
export function HomeProjectPulse({
  repo,
  activeCategory,
  onPickCategory,
}: {
  repo: string;
  activeCategory: string | null;
  onPickCategory: (id: string | null) => void;
}) {
  const t = useT();
  const mq = useRepoMainlines(repo);
  const tq = useRepoTaxonomy(repo);
  const dq = useQuery({
    queryKey: ["dispatch", repo],
    queryFn: () => api.get<{ unstaffed_prs: unknown[]; sla_alerts: unknown[]; my_desk: { blocking_others: unknown[]; my_prs_need_action: unknown[] } }>(`/api/repos/${repo}/dispatch`),
    enabled: !!repo,
    staleTime: 30_000,
  });

  const mdata = mq.data;
  const stats = (tq.data?.stats ?? []).filter((s) => s.total > 0);
  const summaries = (mdata?.summaries ?? []).filter((s) => s.status !== "paused");
  const totalDeliv = summaries.reduce((acc, s) => acc + s.total_deliverables, 0);
  const doneDeliv = summaries.reduce((acc, s) => acc + s.done_deliverables, 0);
  const emergentCount = mdata?.emergent_tasks?.length ?? 0;
  const issueCount = (mdata?.drifts.length ?? 0) + (mdata?.blockers.length ?? 0);
  const unstaffedCount = dq.data?.unstaffed_prs.length ?? 0;
  const myBlocking = dq.data?.my_desk?.blocking_others?.length ?? 0;
  const myAction = dq.data?.my_desk?.my_prs_need_action?.length ?? 0;

  if (!mdata && stats.length === 0 && !dq.data) return null;

  return (
    <section className="card home-pulse-card">
      <div className="row" style={{ gap: 10, flexWrap: "wrap", alignItems: "center" }}>
        <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="row" style={{ gap: 6, fontWeight: 600, color: "var(--text)" }}>
          <Icon name="compass" size={15} />
          <span>{t("Project hub")}</span>
        </Link>

        {totalDeliv > 0 ? (
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="pill status-ok">
            {doneDeliv}/{totalDeliv} {t("tasks done")}
          </Link>
        ) : emergentCount > 0 ? (
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="pill">
            {emergentCount} {t("active task tracks")}
          </Link>
        ) : null}

        {unstaffedCount > 0 && (
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}&tab=dispatch`} className="ml-alert-chip warn">
            {unstaffedCount} {t("PRs unassigned")}
          </Link>
        )}

        {issueCount > 0 && (
          <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="ml-alert-chip bad">
            {issueCount} {t("drifts / blockers")}
          </Link>
        )}

        {(myBlocking > 0 || myAction > 0) && (
          <span className="small muted">
            {t("Mine")}: {myBlocking > 0 ? `${myBlocking} ${t("to review")}` : ""}
            {myBlocking > 0 && myAction > 0 ? " · " : ""}
            {myAction > 0 ? `${myAction} ${t("need action")}` : ""}
          </span>
        )}

        <Link to={`/roadmap?repo=${encodeURIComponent(repo)}`} className="small right">
          {t("Open project hub")} →
        </Link>
      </div>

      {stats.length > 0 && (
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <span className="small muted">{t("Modules")}:</span>
          {stats.map((s) => {
            const on = activeCategory === s.id;
            return (
              <button
                key={s.id}
                type="button"
                className={`cat-pill compact cat-${s.color} clickable${on ? " active" : ""}`}
                onClick={() => onPickCategory(on ? null : s.id)}
              >
                <span className="cat-dot" aria-hidden="true" />
                <span>{s.label}</span>
                <span className="muted">{s.total}</span>
              </button>
            );
          })}
          {activeCategory && (
            <button type="button" className="ghost sm" onClick={() => onPickCategory(null)}>
              {t("Clear")}
            </button>
          )}
        </div>
      )}
    </section>
  );
}

// ---- Labels & Badges ---------------------------------------------------------------------------

export const STAGE_LABEL: Record<DeliverableStage, string> = {
  gap: "Gap",
  planned: "Planned",
  in_progress: "In progress",
  in_review: "In review",
  blocked: "CI blocked",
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
    `${t(`Track ${m.mainline_priority}`)} · ${m.mainline_title}`,
    m.deliverable_title ? `${t("Deliverable")}: ${m.deliverable_title}` : undefined,
    t(ALIGNMENT_LABEL[m.alignment]),
    m.rationale || undefined,
  ].filter(Boolean);
  const cls = `ml-badge cat-${m.mainline_color ?? "blue"}${isCritical ? " critical" : ""}${compact ? " compact" : ""}${onClick ? " clickable" : ""}`;
  const inner = (
    <>
      <Icon name="compass" size={compact ? 10 : 11} />
      <span className="ml-badge-label">{m.mainline_title}</span>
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
                <span className="ml-chip-prio">{t(`Track ${s.priority}`)}</span>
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

// ---- Feishu Onboarding Helpers & Shared Credential Rows ----------------------------------------

export type FeishuGuideMode = "app" | "webhook" | "paste";

export const FEISHU_OPEN_PLATFORM_URL = "https://open.feishu.cn/app";

export const FEISHU_SCOPES_JSON = JSON.stringify(
  {
    scopes: {
      tenant: [
        "docx:document",
        "wiki:wiki:readonly",
        "bitable:app",
        "sheets:spreadsheet",
        "im:message:send_as_bot",
        "im:message:readonly",
        "im:message.p2p_msg:readonly",
        "im:message.group_at_msg:readonly",
        "im:chat.members:read",
        "contact:user.email:readonly",
      ],
      user: [],
    },
  },
  null,
  2,
);

const FEISHU_URL_RE =
  /^https?:\/\/[^/\s]*(?:feishu\.cn|larksuite\.com|larkoffice\.com)\/(docx|docs|wiki|base|sheets)\/[A-Za-z0-9_-]{8,}/i;

export function detectFeishuUrlKind(rawUrl: string): FeishuSourceKind | "invalid" | null {
  const s = rawUrl.trim();
  if (!s) return null;
  const m = FEISHU_URL_RE.exec(s);
  if (!m) return "invalid";
  const raw = m[1].toLowerCase();
  if (raw === "wiki") return "wiki";
  if (raw === "base") return "bitable";
  if (raw === "sheets") return "sheet";
  return "docx";
}

export function feishuProbeDiagnosis(
  t: (s: string) => string,
  hintCode?: string,
): { title: string; fix: string } {
  switch (hintCode) {
    case "doc_collaborator":
      return {
        title: t("The Feishu app does not have read access to this document yet"),
        fix: t("Open this document in Feishu, click top-right ··· → Add Document App (or add the app to Wiki space members), grant Can view, then try again."),
      };
    case "app_scope":
      return {
        title: t("Your Feishu app is missing required API scopes or has not been published"),
        fix: t("In Feishu Open Platform, open Permissions & Scopes → Batch Import/Export Scopes, import the permissions JSON from Step 2, and publish a new app version."),
      };
    case "auth":
      return {
        title: t("Feishu app credentials are missing or invalid"),
        fix: t("Fill in FEISHU_APP_ID and FEISHU_APP_SECRET in Step 3 above and click Test connection first."),
      };
    case "not_found":
      return {
        title: t("Document not found or inaccessible"),
        fix: t("Check that the URL is complete and confirm the document has been shared with your Feishu app (··· → Add Document App)."),
      };
    case "invalid_url":
      return {
        title: t("Unrecognized Feishu link format"),
        fix: t("Paste a Feishu or Lark link containing /docx/, /wiki/, or /base/."),
      };
    default:
      return {
        title: t("Failed to read Feishu document"),
        fix: t("Verify your app credentials, published permissions, and document read access, then retry."),
      };
  }
}

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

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
  FEISHU_VERIFICATION_TOKEN: {
    label: "Feishu Event Verification Token (for bot chat)",
    hint: "From Feishu Open Platform → Events & Callbacks → Encrypt Strategy → Verification Token",
    placeholder: "v_...",
  },
};

function FeishuSecretRows({
  data,
  filterNames,
  showTestCard = true,
  showManageLink = false,
}: {
  data: FeishuSettingsView;
  filterNames?: string[];
  showTestCard?: boolean;
  showManageLink?: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const [editing, setEditing] = useState<string | null>(null);
  const [draftValue, setDraftValue] = useState("");
  const [testResult, setTestResult] = useState<FeishuTestResult | null>(null);

  const saveSecret = useAct(
    ({ name, value }: { name: string; value: string }) => api.put(`/api/settings/secrets/${name}`, { value }),
    [["settings", "feishu"], ["settings"], ["mainlines"], ["dispatch"]],
  );
  const delSecret = useAct(
    (name: string) => api.del(`/api/settings/secrets/${name}`),
    [["settings", "feishu"], ["settings"], ["mainlines"], ["dispatch"]],
  );
  const runTest = useAct(
    (payload: { send_test_card: boolean }) => api.post<FeishuTestResult>("/api/settings/feishu/test", payload),
    [["settings", "feishu"]],
  );

  const rows = filterNames ? data.secrets.filter((s) => filterNames.includes(s.name)) : data.secrets;

  return (
    <div className="stack" style={{ gap: 10 }}>
      <div className="list">
        {rows.map((sec) => {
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

      {!data.can_configure && (
        <div className="row small muted" style={{ gap: 8, flexWrap: "wrap" }}>
          <span>{data.reason || t("Only the service owner can configure host-level Feishu credentials.")}</span>
          {!showManageLink && (
            <Link to="/settings?tab=feishu">{t("View in Settings")} →</Link>
          )}
        </div>
      )}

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
          {showTestCard && data.webhook_configured && (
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
          {showManageLink && (
            <Link to="/roadmap?tab=feishu" className="btn ghost sm right">
              {t("Manage Feishu docs")} →
            </Link>
          )}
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
  );
}

// ---- Interactive Step-by-Step Feishu Onboarding Guide ------------------------------------------

export function FeishuOnboardingGuide({
  sourcesCount,
  requestedMode,
  onModeHandled,
  onJumpToUrl,
  onJumpToNotes,
}: {
  sourcesCount?: number;
  requestedMode?: FeishuGuideMode | null;
  onModeHandled?: () => void;
  onJumpToUrl?: () => void;
  onJumpToNotes?: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const q = useFeishuSettings();
  const [collapsed, setCollapsed] = useRememberedCollapse("am.collapse.feishu.guide", false);
  const [mode, setMode] = useState<FeishuGuideMode>("app");
  const [showJson, setShowJson] = useState(false);

  useEffect(() => {
    if (requestedMode) {
      setMode(requestedMode);
      setCollapsed(false);
      onModeHandled?.();
    }
  }, [requestedMode, setCollapsed, onModeHandled]);

  const data = q.data;
  const appReady = !!data?.app_configured;
  const webhookReady = !!data?.webhook_configured;
  const hasDocs = (sourcesCount ?? 0) > 0;

  const handleCopyScopes = async () => {
    const ok = await copyText(FEISHU_SCOPES_JSON);
    toast({
      title: ok ? t("Permissions JSON copied") : t("Could not copy automatically"),
      icon: ok ? "check" : "alert",
    });
  };

  return (
    <section className="card feishu-guide-card" data-tour="feishu-guide">
      <div className="feishu-guide-head">
        <button
          type="button"
          className="ghost sm feishu-guide-toggle"
          aria-expanded={!collapsed}
          onClick={() => setCollapsed((v) => !v)}
        >
          <Icon name={collapsed ? "chevronRight" : "chevronDown"} size={15} />
          <strong>{t("Feishu setup guide")}</strong>
        </button>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <span className={`pill ${appReady ? "status-ok" : "status-idle"}`}>
            {appReady ? t("Doc sync ready") : t("App credentials needed")}
          </span>
          <span className={`pill ${webhookReady ? "status-ok" : "status-idle"}`}>
            {webhookReady ? t("Bot push ready") : t("Webhook optional")}
          </span>
          {hasDocs && (
            <span className="pill status-ok">
              {sourcesCount} {t("docs linked")}
            </span>
          )}
        </div>
        <div className="row right" style={{ gap: 6, flexWrap: "wrap" }}>
          <button
            type="button"
            className="ghost sm"
            onClick={() => startTour("feishu")}
          >
            <Icon name="compass" size={14} />
            {t("Interactive tour")}
          </button>
          <button
            type="button"
            className="ghost sm"
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((v) => !v)}
          >
            {collapsed ? t("Expand") : t("Collapse")}
          </button>
        </div>
      </div>

      {!collapsed && (
        <div className="stack" style={{ gap: 14, marginTop: 12 }}>
          <p className="small muted" style={{ margin: 0 }}>
            {t("Choose the Feishu workflow your team needs. You can combine document sync and group notifications, or start immediately by pasting notes.")}
          </p>

          {/* 3-way mode selector */}
          <div className="feishu-mode-grid" role="tablist" aria-label={t("Feishu integration modes")}>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "app"}
              className={`feishu-mode-card${mode === "app" ? " active" : ""}`}
              onClick={() => setMode("app")}
            >
              <div className="row" style={{ gap: 6, justifyContent: "space-between", width: "100%" }}>
                <span className="row" style={{ gap: 6 }}>
                  <Icon name="file" size={15} />
                  <strong>{t("Auto-sync Docx, Wiki & Bitable")}</strong>
                </span>
                <span className={`pill ${appReady && hasDocs ? "status-ok" : ""}`}>
                  {appReady && hasDocs ? t("Ready") : t("Recommended option")}
                </span>
              </div>
              <span className="small muted">
                {t("Read Feishu planning docs automatically and reconcile with live GitHub PRs.")}
              </span>
            </button>

            <button
              type="button"
              role="tab"
              aria-selected={mode === "webhook"}
              className={`feishu-mode-card${mode === "webhook" ? " active" : ""}`}
              onClick={() => setMode("webhook")}
            >
              <div className="row" style={{ gap: 6, justifyContent: "space-between", width: "100%" }}>
                <span className="row" style={{ gap: 6 }}>
                  <Icon name="send" size={15} />
                  <strong>{t("Group bot digest & SLA alerts")}</strong>
                </span>
                <span className={`pill ${webhookReady ? "status-ok" : ""}`}>
                  {webhookReady ? t("Ready") : t("1-min setup")}
                </span>
              </div>
              <span className="small muted">
                {t("Push daily/weekly mainline digests and SLA breach cards to a Feishu group.")}
              </span>
            </button>

            <button
              type="button"
              role="tab"
              aria-selected={mode === "paste"}
              className={`feishu-mode-card${mode === "paste" ? " active" : ""}`}
              onClick={() => setMode("paste")}
            >
              <div className="row" style={{ gap: 6, justifyContent: "space-between", width: "100%" }}>
                <span className="row" style={{ gap: 6 }}>
                  <Icon name="sparkles" size={15} />
                  <strong>{t("Zero-config paste notes")}</strong>
                </span>
                <span className="pill">{t("Instant")}</span>
              </div>
              <span className="small muted">
                {t("No credentials needed — paste copied Feishu docs or meeting notes for AI extraction.")}
              </span>
            </button>
          </div>

          {/* Mode 1: Enterprise Self-Built App (4 Steps) */}
          {mode === "app" && (
            <div className="feishu-steps">
              <div className="feishu-step">
                <span className={`feishu-step-num${appReady ? " done" : ""}`}>
                  {appReady ? <Icon name="check" size={13} /> : "1"}
                </span>
                <div className="stack tax-grow" style={{ gap: 6 }}>
                  <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                    <strong>{t("Create a custom app on Feishu Open Platform")}</strong>
                    <a
                      href={FEISHU_OPEN_PLATFORM_URL}
                      target="_blank"
                      rel="noreferrer"
                      className="btn sm"
                    >
                      <Icon name="external" size={13} />
                      {t("Open Feishu Open Platform")}
                    </a>
                  </div>
                  <span className="small muted">
                    {t("Click Create Custom App, then open Credentials & Basic Info to copy App ID (cli_...) and App Secret. Enable Bot capability too if you plan to push cards by chat_id.")}
                  </span>
                </div>
              </div>

              <div className="feishu-step">
                <span className={`feishu-step-num${appReady ? " done" : ""}`}>
                  {appReady ? <Icon name="check" size={13} /> : "2"}
                </span>
                <div className="stack tax-grow" style={{ gap: 6 }}>
                  <strong>{t("Batch-import read-only permissions & publish a version")}</strong>
                  <span className="small muted">
                    {t("Open Permissions & Scopes → Batch Import/Export Scopes, paste the JSON below, then create and publish a version under Version Management & Release so permissions take effect.")}
                  </span>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <button type="button" className="sm" onClick={handleCopyScopes}>
                      <Icon name="copy" size={13} />
                      {t("Copy permissions JSON")}
                    </button>
                    <button
                      type="button"
                      className="ghost sm"
                      onClick={() => setShowJson((v) => !v)}
                    >
                      {showJson ? t("Hide JSON") : t("View JSON")}
                    </button>
                  </div>
                  {showJson && <pre className="feishu-code">{FEISHU_SCOPES_JSON}</pre>}
                </div>
              </div>

              <div className="feishu-step">
                <span className={`feishu-step-num${appReady ? " done" : ""}`}>
                  {appReady ? <Icon name="check" size={13} /> : "3"}
                </span>
                <div className="stack tax-grow" style={{ gap: 8 }}>
                  <strong>{t("Save credentials & verify connection")}</strong>
                  {q.isLoading ? (
                    <Skeleton rows={2} />
                  ) : q.error ? (
                    <ErrorBox error={q.error} />
                  ) : data ? (
                    <FeishuSecretRows
                      data={data}
                      filterNames={["FEISHU_APP_ID", "FEISHU_APP_SECRET"]}
                      showTestCard={false}
                    />
                  ) : null}
                </div>
              </div>

              <div className="feishu-step">
                <span className={`feishu-step-num${hasDocs ? " done" : ""}`}>
                  {hasDocs ? <Icon name="check" size={13} /> : "4"}
                </span>
                <div className="stack tax-grow" style={{ gap: 8 }}>
                  <strong>{t("Grant the app read access on each target Feishu document")}</strong>
                  <div className="feishu-gotcha-box">
                    <div className="row" style={{ gap: 6 }}>
                      <Icon name="alert" size={14} />
                      <strong className="small">{t("Important: share the document with your Feishu app")}</strong>
                    </div>
                    <div className="stack small muted" style={{ gap: 4 }}>
                      <span>
                        <strong>{t("Docx / Bitable / Sheets")}:</strong>{" "}
                        {t("Open the document in Feishu → top-right ··· → Add Document App → grant Can view (for read-only sync) or Can edit (to let auto-maintainer write live progress back safely).")}
                      </span>
                      <span>
                        <strong>{t("Wiki")}:</strong>{" "}
                        {t("Open the Wiki page → top-right ··· → Add Document App, or add the app bot to the Wiki space members.")}
                      </span>
                    </div>
                  </div>
                  {onJumpToUrl && (
                    <div className="row">
                      <button type="button" className="primary sm" onClick={onJumpToUrl}>
                        <Icon name="plus" size={13} />
                        {t("Paste Feishu link below")}
                      </button>
                    </div>
                  )}
                </div>
              </div>

              <div className="feishu-step">
                <span className="feishu-step-num">5</span>
                <div className="stack tax-grow" style={{ gap: 8 }}>
                  <strong>{t("Optional: enable two-way Feishu bot chat (1-on-1 DM or @bot in group)")}</strong>
                  <span className="small muted">
                    {t("In Feishu Open Platform → Events & Callbacks → Request URL, set the callback below (disable Encrypt Key), subscribe to im.message.receive_v1. First-time users get a 1-click GitHub binding link right in Feishu, and admins can manage or sync Feishu identities in People & permissions:")}
                  </span>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <code className="feishu-code" style={{ padding: "4px 8px" }}>
                      {`${typeof window !== "undefined" ? window.location.origin : ""}/webhooks/feishu`}
                    </code>
                    <button
                      type="button"
                      className="sm"
                      onClick={async () => {
                        try {
                          await navigator.clipboard.writeText(`${window.location.origin}/webhooks/feishu`);
                          toast({ title: t("Webhook callback URL copied"), icon: "check" });
                        } catch {
                          toast({ title: t("Copy failed"), icon: "alert" });
                        }
                      }}
                    >
                      <Icon name="copy" size={13} />
                      {t("Copy URL")}
                    </button>
                  </div>
                  {data && (
                    <FeishuSecretRows
                      data={data}
                      filterNames={["FEISHU_VERIFICATION_TOKEN"]}
                      showTestCard={false}
                    />
                  )}
                </div>
              </div>
            </div>
          )}

          {/* Mode 2: Group Custom Bot Webhook (3 Steps) */}
          {mode === "webhook" && (
            <div className="feishu-steps">
              <div className="feishu-step">
                <span className={`feishu-step-num${webhookReady ? " done" : ""}`}>
                  {webhookReady ? <Icon name="check" size={13} /> : "1"}
                </span>
                <div className="stack tax-grow" style={{ gap: 4 }}>
                  <strong>{t("Add a Custom Bot in your Feishu group")}</strong>
                  <span className="small muted">
                    {t("Open the target Feishu group → ··· → Settings → Bots → Add Bot → Custom Bot.")}
                  </span>
                </div>
              </div>

              <div className="feishu-step">
                <span className={`feishu-step-num${webhookReady ? " done" : ""}`}>
                  {webhookReady ? <Icon name="check" size={13} /> : "2"}
                </span>
                <div className="stack tax-grow" style={{ gap: 4 }}>
                  <strong>{t("Copy the Webhook URL")}</strong>
                  <span className="small muted">
                    {t("Copy the generated https://open.feishu.cn/open-apis/bot/v2/hook/... link (keep signature verification turned off).")}
                  </span>
                </div>
              </div>

              <div className="feishu-step">
                <span className={`feishu-step-num${webhookReady ? " done" : ""}`}>
                  {webhookReady ? <Icon name="check" size={13} /> : "3"}
                </span>
                <div className="stack tax-grow" style={{ gap: 8 }}>
                  <strong>{t("Save Webhook & send a test card")}</strong>
                  {q.isLoading ? (
                    <Skeleton rows={1} />
                  ) : q.error ? (
                    <ErrorBox error={q.error} />
                  ) : data ? (
                    <FeishuSecretRows
                      data={data}
                      filterNames={["FEISHU_WEBHOOK_URL"]}
                      showTestCard={true}
                    />
                  ) : null}
                </div>
              </div>
            </div>
          )}

          {/* Mode 3: Zero-Config Paste Notes */}
          {mode === "paste" && (
            <div className="feishu-gotcha-box">
              <div className="stack" style={{ gap: 8 }}>
                <strong className="small">{t("Start in 10 seconds without any Feishu app credentials")}</strong>
                <span className="small muted">
                  {t("Open any Feishu doc or meeting notes, select all and copy (Ctrl/Cmd+A, Ctrl/Cmd+C), paste into the planning notes box below, and click Generate mainlines with AI.")}
                </span>
                {onJumpToNotes && (
                  <div className="row">
                    <button type="button" className="primary sm" onClick={onJumpToNotes}>
                      <Icon name="sparkles" size={13} />
                      {t("Jump to notes input")}
                    </button>
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

// ---- Settings -> System: Feishu Integration Card -----------------------------------------------

export function FeishuSettingsCard() {
  const t = useT();
  const toast = useToast();
  const q = useFeishuSettings();
  const [showSteps, setShowSteps] = useState(false);

  const data = q.data;

  const handleCopyScopes = async () => {
    const ok = await copyText(FEISHU_SCOPES_JSON);
    toast({
      title: ok ? t("Permissions JSON copied") : t("Could not copy automatically"),
      icon: ok ? "check" : "alert",
    });
  };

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

      <div className="row" style={{ gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
        <button
          type="button"
          className="ghost sm"
          aria-expanded={showSteps}
          onClick={() => setShowSteps((v) => !v)}
        >
          <Icon name={showSteps ? "chevronDown" : "chevronRight"} size={14} />
          {showSteps ? t("Hide setup steps") : t("Show Feishu setup steps & permissions JSON")}
        </button>
        <a
          href={FEISHU_OPEN_PLATFORM_URL}
          target="_blank"
          rel="noreferrer"
          className="btn ghost sm"
        >
          <Icon name="external" size={13} />
          {t("Open Feishu Open Platform")}
        </a>
      </div>

      {showSteps && (
        <div className="feishu-gotcha-box" style={{ marginBottom: 12 }}>
          <div className="stack" style={{ gap: 8 }}>
            <div className="small">
              <strong>1.</strong> {t("Create a custom app on Feishu Open Platform")} →{" "}
              {t("Copy App ID & App Secret from Credentials & Basic Info.")}
            </div>
            <div className="small">
              <strong>2.</strong> {t("Batch-import read-only permissions & publish a version")}
            </div>
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              <button type="button" className="sm" onClick={handleCopyScopes}>
                <Icon name="copy" size={13} />
                {t("Copy permissions JSON")}
              </button>
            </div>
            <pre className="feishu-code">{FEISHU_SCOPES_JSON}</pre>
            <div className="small">
              <strong>3.</strong> {t("Save FEISHU_APP_ID and FEISHU_APP_SECRET below and press Test connection.")}
            </div>
            <div className="small">
              <strong>4.</strong>{" "}
              {t("Open the document in Feishu → top-right ··· → Add Document App (or Share) → search your app and grant Can view.")}
            </div>
          </div>
        </div>
      )}

      {q.isLoading ? (
        <Skeleton rows={3} />
      ) : q.error ? (
        <ErrorBox error={q.error} />
      ) : data ? (
        <FeishuSecretRows data={data} showTestCard={true} showManageLink={true} />
      ) : null}
    </Section>
  );
}

// ---- Settings -> Feishu: Personal Feishu Association & Proactive Notification Prefs ------------

interface FeishuUserPrefsView {
  enabled: boolean;
  language: "auto" | "zh" | "en";
  reply_mode: "auto" | "quick" | "deep";
  notify_review_done: boolean;
  notify_self_improve: boolean;
  notify_agent_question: boolean;
  notify_ci_alerts: boolean;
  notify_assign: boolean;
  notify_daily_reminder: boolean;
  notify_system_alerts: boolean;
  quiet_when_ooo: boolean;
}

interface MyFeishuSettingsView {
  login: string;
  feishu_open_id: string;
  app_configured: boolean;
  webhook_configured: boolean;
  prefs: FeishuUserPrefsView;
}

const DEFAULT_FEISHU_PREFS: FeishuUserPrefsView = {
  enabled: true,
  language: "auto",
  reply_mode: "auto",
  notify_review_done: true,
  notify_self_improve: true,
  notify_agent_question: true,
  notify_ci_alerts: true,
  notify_assign: true,
  notify_daily_reminder: true,
  notify_system_alerts: true,
  quiet_when_ooo: true,
};

export function MyFeishuSettingsCard() {
  const t = useT();
  const toast = useToast();
  const q = useQuery({
    queryKey: ["settings", "feishu", "me"],
    queryFn: () => api.get<MyFeishuSettingsView>("/api/settings/feishu/me"),
  });

  const [feishuId, setFeishuId] = useState("");
  const [prefs, setPrefs] = useState<FeishuUserPrefsView>(DEFAULT_FEISHU_PREFS);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    if (q.data && !loaded) {
      setFeishuId(q.data.feishu_open_id ?? "");
      setPrefs({ ...DEFAULT_FEISHU_PREFS, ...(q.data.prefs ?? {}) });
      setLoaded(true);
    }
  }, [q.data, loaded]);

  const saveAct = useAct(
    (payload: { feishu_open_id: string; prefs: FeishuUserPrefsView }) =>
      api.put<MyFeishuSettingsView>("/api/settings/feishu/me", payload),
    [["settings", "feishu", "me"], ["access"], ["dispatch"]],
  );

  const testDmAct = useAct(
    () => api.post<{ ok: boolean; target?: string; error?: string }>("/api/settings/feishu/me/test", {}),
    [],
  );

  const toggle = (key: keyof FeishuUserPrefsView) => (val: boolean) =>
    setPrefs((cur) => ({ ...cur, [key]: val }));

  const bound = Boolean((q.data?.feishu_open_id || feishuId).trim());

  return (
    <Section
      title={t("My Feishu identity & notifications")}
      aside={
        q.data && (
          <span className={`pill ${bound ? "status-ok" : "status-idle"}`} title={q.data.feishu_open_id || undefined}>
            {bound ? t("Feishu linked") : t("Feishu not linked")}
          </span>
        )
      }
    >
      <p className="small muted" style={{ marginTop: 0 }}>
        {t("Link your Feishu account (company email or open_id) and customize every proactive Feishu DM notification and bot chat behavior for yourself.")}
      </p>

      {q.isLoading ? (
        <Skeleton rows={4} />
      ) : q.error ? (
        <ErrorBox error={q.error} />
      ) : q.data ? (
        <div className="stack" style={{ gap: 14 }}>
          {/* 1. Personal Feishu identity link */}
          <div className="row" style={{ gap: 10, flexWrap: "wrap", alignItems: "flex-end" }}>
            <label className="stack small" style={{ gap: 4, flex: "1 1 260px" }}>
              <span className="muted">{t("My Feishu ID (company email or open_id)")}</span>
              <input
                value={feishuId}
                placeholder="name@company.com / ou_..."
                onChange={(e) => setFeishuId(e.target.value)}
              />
            </label>
            <label className="stack small" style={{ gap: 4, flex: "1 1 160px", minWidth: 0 }}>
              <span className="muted">{t("Notification & reply language")}</span>
              <select
                value={prefs.language}
                onChange={(e) => setPrefs({ ...prefs, language: e.target.value as "auto" | "zh" | "en" })}
              >
                <option value="auto">{t("Auto (follow repo / message)")}</option>
                <option value="zh">中文 (Chinese)</option>
                <option value="en">English</option>
              </select>
            </label>
            <label className="stack small" style={{ gap: 4, flex: "1 1 200px", minWidth: 0 }}>
              <span className="muted">{t("Feishu bot reasoning mode")}</span>
              <select
                value={prefs.reply_mode}
                onChange={(e) => setPrefs({ ...prefs, reply_mode: e.target.value as "auto" | "quick" | "deep" })}
              >
                <option value="auto">{t("Smart auto (quick first, escalate when complex)")}</option>
                <option value="quick">{t("Always quick / lightweight")}</option>
                <option value="deep">{t("Always deep reasoning")}</option>
              </select>
            </label>
          </div>

          <span className="small muted">
            {t("Tip: You can also DM the Feishu app bot directly and click the 1-click verification link to bind your open_id automatically.")}
          </span>

          {/* 2. Proactive notification switches */}
          <div className="stack" style={{ gap: 8 }}>
            <label
              className="row small"
              style={{ gap: 8, fontWeight: 550, flexWrap: "nowrap", alignItems: "flex-start" }}
            >
              <input
                type="checkbox"
                style={{ marginTop: 2, flexShrink: 0 }}
                checked={prefs.enabled}
                onChange={(e) => toggle("enabled")(e.target.checked)}
              />
              <span>{t("Enable proactive Feishu DM notifications")}</span>
            </label>

            <div
              className="stack"
              style={{
                gap: 6,
                paddingLeft: 20,
                opacity: prefs.enabled ? 1 : 0.55,
              }}
            >
              {(
                [
                  [
                    "notify_review_done",
                    "PR review, follow-up, fix, conflict merge, or lab reproduction finished / failed",
                  ],
                  [
                    "notify_self_improve",
                    "Self-improvement completed (PR opened) or failed",
                  ],
                  [
                    "notify_agent_question",
                    "Running agent asked a question waiting for my answer",
                  ],
                  [
                    "notify_ci_alerts",
                    "Proactive CI actionable & CI failure DM alerts",
                  ],
                  [
                    "notify_assign",
                    "Assigned as PR / Issue owner or reviewer",
                  ],
                  [
                    "notify_daily_reminder",
                    "Daily personal review reminders & suggestions",
                  ],
                  [
                    "notify_system_alerts",
                    "System notices (scheduled PR merged, action failed, missing GitHub scopes)",
                  ],
                  [
                    "quiet_when_ooo",
                    "Pause proactive Feishu DMs while I am marked OOO",
                  ],
                ] as const
              ).map(([key, label]) => (
                <label
                  key={key}
                  className="row small"
                  style={{ gap: 8, flexWrap: "nowrap", alignItems: "flex-start" }}
                >
                  <input
                    type="checkbox"
                    style={{ marginTop: 2, flexShrink: 0 }}
                    checked={prefs[key]}
                    disabled={!prefs.enabled}
                    onChange={(e) => toggle(key)(e.target.checked)}
                  />
                  <span>{t(label)}</span>
                </label>
              ))}
            </div>
          </div>

          <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <button
              type="button"
              className="primary sm"
              disabled={saveAct.isPending}
              onClick={() =>
                saveAct.mutate(
                  { feishu_open_id: feishuId.trim(), prefs },
                  {
                    onSuccess: () =>
                      toast({ title: t("My Feishu settings saved"), icon: "check" }),
                  },
                )
              }
            >
              {saveAct.isPending ? t("Saving…") : t("Save my Feishu settings")}
            </button>
            {q.data.app_configured && (
              <button
                type="button"
                className="ghost sm"
                disabled={testDmAct.isPending || !feishuId.trim()}
                onClick={() =>
                  testDmAct.mutate(undefined, {
                    onSuccess: (res) =>
                      toast({
                        title: res.ok ? t("Test DM sent to your Feishu") : t("Failed to send test DM"),
                        body: res.error,
                        icon: res.ok ? "check" : "alert",
                      }),
                  })
                }
              >
                <Icon name="send" size={13} />
                {testDmAct.isPending ? t("Sending…") : t("Send test DM to me")}
              </button>
            )}
            <Link to="/access" className="btn ghost sm right">
              {t("People & permissions")} →
            </Link>
          </div>
          <ErrorBox error={saveAct.error || testDmAct.error} />
        </div>
      ) : null}
    </Section>
  );
}
