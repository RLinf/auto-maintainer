// Roadmap & Task Mainlines: repository mainline command center with Feishu Docx/Wiki/Bitable
// sync, Markdown planning-note parser, live GitHub reconciliation, and Gap/Drift detection.

import { useState } from "react";
import { Link } from "react-router-dom";
import {
  api,
  type CategoryColor,
  type DeliverableProgress,
  type FeishuSourceRole,
  type Mainline,
  type MainlineDeliverable,
  type MainlineGapItem,
  type MainlineRoadmap,
  type RepoMainlinesView,
} from "../api";
import { useAgent } from "../agent";
import { Empty, ErrorBox, issuePath, PageHead, prPath, Section, useAct, When } from "../components";
import { useRepos } from "../data";
import { useT } from "../i18n";
import { Icon } from "../icons";
import {
  MainlineSyncProgress,
  StagePill,
  useRepoMainlines,
  useTriggerMainlineSync,
} from "../mainlines";
import { DispatchTab, RadarDigestTab, useRepoDispatch } from "../dispatch";
import { openJob } from "../openJob";
import { RepoTabs, useRepoScope } from "../repoScope";
import { CATEGORY_COLORS } from "../taxonomy";
import { Skeleton, Tabs, useTab, useToast } from "../ui";
import { Person } from "../avatar";

function slugLocal(text: string, fallback: string): string {
  const s = text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 48);
  return s || `${fallback}_${Math.random().toString(36).slice(2, 7)}`;
}

function emptyDeliverable(): MainlineDeliverable {
  return {
    id: `d_${Math.random().toString(36).slice(2, 8)}`,
    title: "",
    description: "",
    owner: null,
    owner_raw: "",
    doc_status: "",
    due_date: null,
    critical_path: false,
    linked_issues: [],
    linked_prs: [],
    linked_topics: [],
    source_id: null,
    source_anchor: "",
    pinned: true,
  };
}

function emptyMainline(): Mainline {
  return {
    id: `ml_${Math.random().toString(36).slice(2, 8)}`,
    title: "",
    objective: "",
    priority: "P1",
    status: "active",
    color: "blue",
    owner: null,
    milestone: "",
    target_date: null,
    linked_categories: [],
    deliverables: [emptyDeliverable()],
    source_id: null,
    pinned: true,
  };
}

export default function RoadmapPage() {
  const t = useT();
  const repos = useRepos();
  const names = (repos.data ?? []).map((r) => r.repo).sort((a, b) => a.localeCompare(b));
  const [scope, setScope] = useRepoScope(names);
  const q = useRepoMainlines(scope);
  const dq = useRepoDispatch(scope);
  const data = q.data;

  const gapBadge = (data?.gaps.length ?? 0) + (data?.drifts.length ?? 0) + (data?.blockers.length ?? 0);
  const unstaffedBadge = (dq.data?.unstaffed_prs.length ?? 0) + (dq.data?.unowned_issues.length ?? 0);
  const slaBadge = dq.data?.sla_alerts.length ?? 0;
  const tabs = [
    { id: "mainlines", label: t("Mainlines"), count: data?.roadmap?.mainlines.length ?? 0 },
    { id: "dispatch", label: t("Dispatch & Workload"), count: unstaffedBadge },
    { id: "radar", label: t("SLA Radar & Digest"), count: slaBadge },
    { id: "gaps", label: t("Gaps & Drift"), count: gapBadge },
    { id: "feishu", label: t("Feishu & Planning"), count: data?.roadmap?.sources.length ?? 0 },
  ];
  const [tab, setTab] = useTab(tabs, "tab");

  return (
    <div className="stack" style={{ gap: 16 }}>
      <PageHead
        title={t("Task mainlines")}
        sub={t("Connect Feishu planning docs or paste notes, track mainline deliverables against live GitHub PRs, and spot gaps or status drifts.")}
      />
      <RepoTabs names={names} scope={scope} onPick={setScope} />
      {scope && <MainlineSyncProgress repo={scope} />}

      {!scope ? (
        <Empty icon="repo">{t("Add a repository first to configure task mainlines.")}</Empty>
      ) : q.isLoading ? (
        <div className="card">
          <Skeleton rows={6} />
        </div>
      ) : q.error ? (
        <ErrorBox error={q.error} />
      ) : data ? (
        <>
          <Tabs tabs={tabs} active={tab} onChange={setTab} />
          {tab === "mainlines" && <MainlinesTab repo={scope} data={data} onSwitchTab={setTab} />}
          {tab === "dispatch" && <DispatchTab repo={scope} />}
          {tab === "radar" && <RadarDigestTab repo={scope} />}
          {tab === "gaps" && <GapsTab repo={scope} data={data} />}
          {tab === "feishu" && <FeishuSourcesTab repo={scope} data={data} />}
        </>
      ) : null}
    </div>
  );
}

// ---- Tab 1: Mainlines --------------------------------------------------------------------------

function MainlinesTab({
  repo,
  data,
  onSwitchTab,
}: {
  repo: string;
  data: RepoMainlinesView;
  onSwitchTab: (id: string) => void;
}) {
  const t = useT();
  const toast = useToast();
  const sync = useTriggerMainlineSync(repo);
  const [editing, setEditing] = useState<Mainline | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  const saveRoadmap = useAct(
    (payload: { sources: MainlineRoadmap["sources"]; mainlines: Mainline[]; notes: string }) =>
      api.put<{ applied: boolean; reason: string }>(`/api/repos/${repo}/mainlines`, payload),
    [["mainlines", repo], ["prs"], ["memory"]],
  );
  const applyDraft = useAct(
    () => api.post<{ applied: boolean; reason: string }>(`/api/repos/${repo}/mainlines/draft/apply`, {}),
    [["mainlines", repo], ["prs"], ["memory"]],
  );
  const discardDraft = useAct(
    () => api.del(`/api/repos/${repo}/mainlines/draft`),
    [["mainlines", repo]],
  );

  const roadmap = data.roadmap;
  const mainlines = roadmap?.mainlines ?? [];
  const sources = roadmap?.sources ?? [];
  const summaryById = new Map(data.summaries.map((s) => [s.id, s]));
  const busy = !!data.active_job || sync.isPending;

  const trigger = (mode: "sync" | "align") =>
    sync.mutate(
      { mode },
      {
        onSuccess: (res) =>
          toast({
            title: mode === "sync" ? t("Syncing Feishu docs & mainlines") : t("Aligning open PRs to mainlines"),
            body: t("Running in the background; this page updates automatically."),
            icon: "sparkles",
            action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
          }),
      },
    );

  const commitMainlines = (nextList: Mainline[], msg: string) => {
    saveRoadmap.mutate(
      { sources, mainlines: nextList, notes: roadmap?.notes ?? "" },
      {
        onSuccess: (res) => {
          setEditing(null);
          toast({
            title: res.applied ? msg : t("Proposed for maintainer approval"),
            body: res.applied ? undefined : res.reason,
            icon: "check",
          });
        },
      },
    );
  };

  const handleSaveOne = (ml: Mainline) => {
    const clean: Mainline = {
      ...ml,
      id: ml.id.trim() || slugLocal(ml.title, "ml"),
      title: ml.title.trim(),
      objective: ml.objective.trim(),
      milestone: ml.milestone.trim(),
      owner: ml.owner?.trim() || null,
      deliverables: ml.deliverables
        .filter((d) => d.title.trim())
        .map((d) => ({
          ...d,
          id: d.id.trim() || slugLocal(d.title, "d"),
          title: d.title.trim(),
          description: d.description.trim(),
          owner: d.owner?.trim() || null,
        })),
    };
    const exists = mainlines.some((m) => m.id === clean.id);
    const next = exists ? mainlines.map((m) => (m.id === clean.id ? clean : m)) : [...mainlines, clean];
    commitMainlines(next, exists ? t("Mainline updated") : t("Mainline added"));
  };

  const handleDelete = (id: string) => {
    const next = mainlines.filter((m) => m.id !== id);
    commitMainlines(next, t("Mainline removed"));
  };

  const fr = data.focus_ratio;
  const totalOpen = Math.max(fr.total_open, 1);
  const critPct = Math.round((fr.critical_path / totalOpen) * 100);
  const onPct = Math.round((fr.on_track / totalOpen) * 100);
  const offPct = Math.max(0, 100 - critPct - onPct);

  return (
    <div className="stack" style={{ gap: 14 }}>
      {/* Pending AI Draft Banner */}
      {data.draft && (
        <section className="card ml-draft-banner">
          <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
            <Icon name="sparkles" size={16} />
            <div className="stack tax-grow" style={{ gap: 2 }}>
              <strong>{t("New mainline draft ready for review")}</strong>
              <span className="small muted">
                {`${data.draft.roadmap.mainlines.length} ${t("mainlines extracted")}`}
                {data.draft.source_titles?.length ? ` · ${data.draft.source_titles.join(", ")}` : ""}
                {" · "}
                <When at={data.draft.generated_at} />
              </span>
            </div>
            <button
              type="button"
              className="primary sm"
              disabled={applyDraft.isPending}
              onClick={() =>
                applyDraft.mutate(undefined, {
                  onSuccess: (res) =>
                    toast({
                      title: res.applied ? t("Mainline draft applied") : t("Draft proposed for approval"),
                      body: res.applied ? undefined : res.reason,
                      icon: "check",
                    }),
                })
              }
            >
              <Icon name="check" size={14} />
              {applyDraft.isPending ? t("Applying…") : t("Apply draft")}
            </button>
            <button
              type="button"
              className="ghost sm"
              disabled={discardDraft.isPending}
              onClick={() =>
                discardDraft.mutate(undefined, {
                  onSuccess: () => toast({ title: t("Draft discarded"), icon: "check" }),
                })
              }
            >
              {t("Discard")}
            </button>
          </div>
          {(data.draft.change_summary?.length ?? 0) > 0 && (
            <ul className="small muted ml-draft-notes">
              {data.draft.change_summary.slice(0, 5).map((n, i) => (
                <li key={i}>{n}</li>
              ))}
            </ul>
          )}
          <div className="row" style={{ gap: 6, flexWrap: "wrap", marginTop: 8 }}>
            {data.draft.roadmap.mainlines.map((m) => (
              <span key={m.id} className={`cat-pill cat-${m.color}`}>
                <span>{m.priority}</span>
                <span>{m.title}</span>
                <span className="muted">({m.deliverables.length})</span>
              </span>
            ))}
          </div>
          <ErrorBox error={applyDraft.error || discardDraft.error} />
        </section>
      )}

      {/* Focus Ratio & Actions */}
      <section className="card stack" style={{ gap: 12 }}>
        <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
          <div className="stack tax-grow" style={{ gap: 2 }}>
            <strong>{t("PR focus ratio")}</strong>
            <span className="small muted">
              {fr.total_open > 0
                ? `${fr.critical_path} ${t("critical path")} · ${fr.on_track} ${t("on track")} · ${fr.off_track} ${t("off track")} (${fr.total_open} ${t("open PRs")})`
                : t("No open PRs in this repository.")}
            </span>
          </div>
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            {sources.length > 0 && (
              <button type="button" className="primary sm" disabled={busy} onClick={() => trigger("sync")}>
                <Icon name="refresh" size={14} />
                {busy ? t("Syncing…") : t("Sync from Feishu")}
              </button>
            )}
            {mainlines.length > 0 && (
              <button type="button" className="sm" disabled={busy} onClick={() => trigger("align")}>
                <Icon name="sparkles" size={14} />
                {t("Align PRs")}
              </button>
            )}
            <button type="button" className="sm" onClick={() => setEditing(emptyMainline())}>
              <Icon name="plus" size={14} />
              {t("Add mainline")}
            </button>
            <button type="button" className="ghost sm" onClick={() => onSwitchTab("feishu")}>
              <Icon name="file" size={14} />
              {t("Import from Feishu / Notes")}
            </button>
          </div>
        </div>

        {fr.total_open > 0 && (
          <div className="stack" style={{ gap: 6 }}>
            <div className="ml-focus-bar" aria-label={t("PR focus ratio")}>
              {fr.critical_path > 0 && <div className="ml-focus-seg critical" style={{ flexGrow: fr.critical_path }} title={`${t("Critical path")}: ${fr.critical_path}`} />}
              {fr.on_track > 0 && <div className="ml-focus-seg on-track" style={{ flexGrow: fr.on_track }} title={`${t("On track")}: ${fr.on_track}`} />}
              {fr.off_track > 0 && <div className="ml-focus-seg off-track" style={{ flexGrow: fr.off_track }} title={`${t("Off track")}: ${fr.off_track}`} />}
            </div>
            <div className="row small muted" style={{ gap: 14, flexWrap: "wrap" }}>
              <span>
                <span className="ml-legend-dot critical" /> {t("Critical path")}: {fr.critical_path} ({critPct}%)
                {fr.critical_path_needs_review > 0 ? ` · ${fr.critical_path_needs_review} ${t("need review")}` : ""}
              </span>
              <span>
                <span className="ml-legend-dot on-track" /> {t("On track")}: {fr.on_track} ({onPct}%)
              </span>
              <span>
                <span className="ml-legend-dot off-track" /> {t("Off track")}: {fr.off_track} ({offPct}%)
              </span>
              <Link to={`/prs?repo=${encodeURIComponent(repo)}&group=mainline`} className="right">
                {t("View PRs by mainline")} →
              </Link>
            </div>
          </div>
        )}
        <ErrorBox error={sync.error || saveRoadmap.error} />
      </section>

      {/* Inline Editor */}
      {editing && (
        <MainlineEditor
          initial={editing}
          saving={saveRoadmap.isPending}
          onSave={handleSaveOne}
          onCancel={() => setEditing(null)}
        />
      )}

      {/* Mainline Cards */}
      {mainlines.length === 0 && !editing ? (
        <Empty icon="compass">
          <div className="stack" style={{ gap: 8, alignItems: "center" }}>
            <span>{t("No task mainlines configured yet for this repository.")}</span>
            <div className="row" style={{ gap: 8, flexWrap: "wrap", justifyContent: "center" }}>
              <button type="button" className="primary sm" onClick={() => onSwitchTab("feishu")}>
                <Icon name="file" size={14} />
                {t("Connect Feishu doc or paste notes")}
              </button>
              <button type="button" className="sm" onClick={() => setEditing(emptyMainline())}>
                <Icon name="plus" size={14} />
                {t("Create mainline manually")}
              </button>
            </div>
          </div>
        </Empty>
      ) : (
        <div className="stack" style={{ gap: 12 }}>
          {mainlines.map((ml) => {
            const sum = summaryById.get(ml.id);
            const isOpen = expanded[ml.id] ?? true;
            const totalDeliv = ml.deliverables.length;
            const doneDeliv = sum?.done_deliverables ?? 0;
            const pct = totalDeliv > 0 ? Math.round((doneDeliv / totalDeliv) * 100) : 0;

            return (
              <section key={ml.id} className={`card ml-card cat-${ml.color}`}>
                <div className="ml-card-head">
                  <button
                    type="button"
                    className="ghost sm ml-expand-btn"
                    onClick={() => setExpanded((prev) => ({ ...prev, [ml.id]: !isOpen }))}
                    aria-expanded={isOpen}
                  >
                    <Icon name={isOpen ? "chevronDown" : "chevronRight"} size={14} />
                  </button>
                  <span className={`ml-prio-tag prio-${ml.priority.toLowerCase()}`}>{ml.priority}</span>
                  <span className={`cat-dot cat-dot-${ml.color}`} />
                  <div className="stack tax-grow" style={{ gap: 2 }}>
                    <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                      <strong style={{ fontSize: 15 }}>{ml.title}</strong>
                      {ml.status !== "active" && <span className="pill status-idle">{t(ml.status)}</span>}
                      {ml.milestone && <span className="pill">{ml.milestone}</span>}
                      {ml.target_date && <span className="small muted">{ml.target_date}</span>}
                      {ml.pinned && (
                        <span className="small muted" title={t("Pinned: preserved during Feishu sync")}>
                          · {t("pinned")}
                        </span>
                      )}
                    </div>
                    {ml.objective && <span className="small muted">{ml.objective}</span>}
                  </div>
                  <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                    {ml.owner && (
                      <span className="small">
                        <Person login={ml.owner} />
                      </span>
                    )}
                    {sum && (
                      <span className="small muted num">
                        {doneDeliv}/{totalDeliv} ({pct}%) · {sum.open_pr_count} {t("PRs")}
                        {sum.gap_count > 0 ? ` · ${sum.gap_count} ${t("gaps")}` : ""}
                      </span>
                    )}
                    <button type="button" className="ghost sm" onClick={() => setEditing(ml)} title={t("Edit mainline")}>
                      <Icon name="pencil" size={13} />
                    </button>
                    <button type="button" className="ghost sm" onClick={() => handleDelete(ml.id)} title={t("Delete mainline")}>
                      <Icon name="x" size={13} />
                    </button>
                  </div>
                </div>

                {totalDeliv > 0 && (
                  <div className="ml-progress-track">
                    <div className={`ml-progress-fill cat-bg-${ml.color}`} style={{ width: `${pct}%` }} />
                  </div>
                )}

                {isOpen && (
                  <div className="ml-deliverables">
                    {ml.deliverables.length === 0 ? (
                      <div className="small muted" style={{ padding: "6px 0" }}>
                        {t("No deliverables yet.")}
                      </div>
                    ) : (
                      ml.deliverables.map((d) => (
                        <DeliverableRow
                          key={d.id}
                          repo={repo}
                          d={d}
                          prog={data.deliverable_progress[d.id]}
                        />
                      ))
                    )}
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}
    </div>
  );
}

function DeliverableRow({
  repo,
  d,
  prog,
}: {
  repo: string;
  d: MainlineDeliverable;
  prog?: DeliverableProgress;
}) {
  const t = useT();
  const stage = prog?.stage ?? "gap";
  const failing = new Set(prog?.failing_prs ?? []);

  return (
    <div className="ml-deliv-row">
      <StagePill stage={stage} />
      <div className="stack tax-grow" style={{ gap: 3 }}>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <strong className="small">{d.title}</strong>
          {d.critical_path && <span className="ml-alert-chip bad">{t("Critical path")}</span>}
          {d.due_date && <span className="small muted">{d.due_date}</span>}
          {d.owner ? (
            <span className="small muted">
              <Person login={d.owner} />
            </span>
          ) : d.owner_raw ? (
            <span className="small muted">@{d.owner_raw}</span>
          ) : null}
        </div>
        {d.description && <span className="small muted">{d.description}</span>}
        {prog?.drift && (
          <div className="small ml-drift-note">
            <Icon name="alert" size={12} /> {prog.drift}
          </div>
        )}
      </div>
      <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
        {(prog?.open_prs ?? d.linked_prs).map((n) => (
          <Link
            key={`pr-${n}`}
            to={prPath(repo, n)}
            className={`pill ${failing.has(n) ? "status-bad" : ""}`}
            title={failing.has(n) ? t("CI failing") : undefined}
          >
            PR #{n}
          </Link>
        ))}
        {(prog?.merged_prs ?? []).map((n) => (
          <Link key={`mpr-${n}`} to={prPath(repo, n)} className="pill status-ok">
            PR #{n} ✓
          </Link>
        ))}
        {(prog?.open_issues ?? d.linked_issues).map((n) => (
          <Link key={`iss-${n}`} to={issuePath(repo, n)} className="pill">
            #{n}
          </Link>
        ))}
      </div>
    </div>
  );
}

// ---- Mainline Editor ---------------------------------------------------------------------------

function MainlineEditor({
  initial,
  saving,
  onSave,
  onCancel,
}: {
  initial: Mainline;
  saving: boolean;
  onSave: (ml: Mainline) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const [ml, setMl] = useState<Mainline>(() => ({
    ...initial,
    deliverables: initial.deliverables.length ? initial.deliverables.map((d) => ({ ...d })) : [emptyDeliverable()],
  }));

  const updateDeliv = (idx: number, patch: Partial<MainlineDeliverable>) =>
    setMl((prev) => ({
      ...prev,
      deliverables: prev.deliverables.map((d, i) => (i === idx ? { ...d, ...patch } : d)),
    }));

  const removeDeliv = (idx: number) =>
    setMl((prev) => ({ ...prev, deliverables: prev.deliverables.filter((_, i) => i !== idx) }));

  return (
    <Section title={initial.title ? t("Edit mainline") : t("New mainline")}>
      <div className="stack" style={{ gap: 10 }}>
        <div className="ml-editor-grid">
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Title")}</span>
            <input
              value={ml.title}
              onChange={(e) => setMl({ ...ml, title: e.target.value })}
              placeholder={t("e.g. Real-robot support v0.2")}
            />
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Priority")}</span>
            <select value={ml.priority} onChange={(e) => setMl({ ...ml, priority: e.target.value as Mainline["priority"] })}>
              <option value="P0">P0</option>
              <option value="P1">P1</option>
              <option value="P2">P2</option>
            </select>
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Status")}</span>
            <select value={ml.status} onChange={(e) => setMl({ ...ml, status: e.target.value as Mainline["status"] })}>
              <option value="active">{t("Active")}</option>
              <option value="planning">{t("Planning")}</option>
              <option value="paused">{t("Paused")}</option>
              <option value="completed">{t("Completed")}</option>
            </select>
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Color")}</span>
            <select value={ml.color} onChange={(e) => setMl({ ...ml, color: e.target.value as CategoryColor })}>
              {CATEGORY_COLORS.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Owner (GitHub login)")}</span>
            <input
              value={ml.owner ?? ""}
              onChange={(e) => setMl({ ...ml, owner: e.target.value || null })}
              placeholder="alice"
            />
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Target milestone")}</span>
            <input
              value={ml.milestone}
              onChange={(e) => setMl({ ...ml, milestone: e.target.value })}
              placeholder="v0.2 / Q2"
            />
          </label>
        </div>

        <label className="stack" style={{ gap: 4 }}>
          <span className="small muted">{t("Objective")}</span>
          <input
            value={ml.objective}
            onChange={(e) => setMl({ ...ml, objective: e.target.value })}
            placeholder={t("Why this mainline matters and what success looks like")}
          />
        </label>

        <div className="stack" style={{ gap: 8 }}>
          <div className="row">
            <strong className="small">{t("Deliverables")}</strong>
            <button
              type="button"
              className="ghost sm right"
              onClick={() => setMl((prev) => ({ ...prev, deliverables: [...prev.deliverables, emptyDeliverable()] }))}
            >
              <Icon name="plus" size={13} />
              {t("Add deliverable")}
            </button>
          </div>
          {ml.deliverables.map((d, idx) => (
            <div key={d.id} className="tax-cat-editor">
              <div className="ml-editor-grid">
                <input
                  value={d.title}
                  onChange={(e) => updateDeliv(idx, { title: e.target.value })}
                  placeholder={t("Deliverable title")}
                />
                <input
                  value={d.owner ?? ""}
                  onChange={(e) => updateDeliv(idx, { owner: e.target.value || null })}
                  placeholder={t("Owner login")}
                />
                <input
                  value={d.due_date ?? ""}
                  onChange={(e) => updateDeliv(idx, { due_date: e.target.value || null })}
                  placeholder="YYYY-MM-DD"
                />
                <input
                  value={d.linked_prs.join(", ")}
                  onChange={(e) =>
                    updateDeliv(idx, {
                      linked_prs: e.target.value
                        .split(/[,\s]+/)
                        .map((x) => Number(x.replace(/^#/, "")))
                        .filter((n) => Number.isInteger(n) && n > 0),
                    })
                  }
                  placeholder={t("PR numbers, e.g. 123, 145")}
                />
              </div>
              <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
                <input
                  className="tax-grow"
                  value={d.description}
                  onChange={(e) => updateDeliv(idx, { description: e.target.value })}
                  placeholder={t("Short description or acceptance notes")}
                />
                <label className="row small" style={{ gap: 4 }}>
                  <input
                    type="checkbox"
                    checked={d.critical_path}
                    onChange={(e) => updateDeliv(idx, { critical_path: e.target.checked })}
                  />
                  {t("Critical path")}
                </label>
                <label className="row small" style={{ gap: 4 }}>
                  <input
                    type="checkbox"
                    checked={d.pinned}
                    onChange={(e) => updateDeliv(idx, { pinned: e.target.checked })}
                  />
                  {t("Pinned")}
                </label>
                <button type="button" className="ghost sm" onClick={() => removeDeliv(idx)}>
                  <Icon name="x" size={13} />
                </button>
              </div>
            </div>
          ))}
        </div>

        <div className="row" style={{ gap: 8 }}>
          <button
            type="button"
            className="primary sm"
            disabled={!ml.title.trim() || saving}
            onClick={() => onSave(ml)}
          >
            {saving ? t("Saving…") : t("Save mainline")}
          </button>
          <button type="button" className="ghost sm" onClick={onCancel}>
            {t("Cancel")}
          </button>
        </div>
      </div>
    </Section>
  );
}

// ---- Tab 2: Feishu & Planning ------------------------------------------------------------------

function FeishuSourcesTab({ repo, data }: { repo: string; data: RepoMainlinesView }) {
  const t = useT();
  const toast = useToast();
  const sync = useTriggerMainlineSync(repo);

  const [title, setTitle] = useState("");
  const [url, setUrl] = useState("");
  const [role, setRole] = useState<FeishuSourceRole>("roadmap");
  const [syncNow, setSyncNow] = useState(true);

  const [noteTitle, setNoteTitle] = useState("");
  const [markdown, setMarkdown] = useState("");

  const addSource = useAct(
    (payload: { title: string; url: string; role: FeishuSourceRole; sync_now: boolean }) =>
      api.post<{ applied: boolean; reason: string; sync_event: string | null }>(`/api/repos/${repo}/mainlines/sources`, payload),
    [["mainlines", repo], ["memory"]],
  );
  const delSource = useAct(
    (id: string) => api.del<{ applied: boolean; reason: string }>(`/api/repos/${repo}/mainlines/sources/${encodeURIComponent(id)}`),
    [["mainlines", repo], ["memory"]],
  );
  const parseNotes = useAct(
    (payload: { title: string; markdown: string }) =>
      api.post<{ run: string; event: string }>(`/api/repos/${repo}/mainlines/parse`, payload),
    [["mainlines", repo], ["work"]],
  );

  const sources = data.roadmap?.sources ?? [];
  const cached = data.feishu_status.cached_docs;
  const appReady = data.feishu_status.app_configured;
  const busy = !!data.active_job || sync.isPending;

  return (
    <div className="stack" style={{ gap: 16 }}>
      {!appReady && (
        <div className="strip dev" role="status">
          <Icon name="alert" />
          <span>
            {t("Feishu app credentials are not configured yet. Configure FEISHU_APP_ID and FEISHU_APP_SECRET to sync Docx, Wiki, and Bitable links directly — or paste planning notes below.")}
          </span>
          <Link to="/settings?tab=system" className="right">
            {t("Configure Feishu")} →
          </Link>
        </div>
      )}

      <Section
        title={t("Connected Feishu documents")}
        aside={
          sources.length > 0 && (
            <button
              type="button"
              className="primary sm"
              disabled={!appReady || busy}
              onClick={() =>
                sync.mutate(
                  { mode: "sync" },
                  {
                    onSuccess: (res) =>
                      toast({
                        title: t("Syncing Feishu docs & mainlines"),
                        icon: "sparkles",
                        action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
                      }),
                  },
                )
              }
            >
              <Icon name="refresh" size={14} />
              {busy ? t("Syncing…") : t("Sync all now")}
            </button>
          )
        }
      >
        <div className="stack" style={{ gap: 12 }}>
          {sources.length === 0 ? (
            <div className="small muted">{t("No Feishu Docx, Wiki, or Bitable links connected yet.")}</div>
          ) : (
            <div className="list">
              {sources.map((src) => {
                const docInfo = cached[src.id];
                return (
                  <div key={src.id} className="list-row">
                    <div className="stack tax-grow" style={{ gap: 3 }}>
                      <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                        <strong>{src.title}</strong>
                        <span className="pill">{src.kind.toUpperCase()}</span>
                        <span className="pill">{t(src.role)}</span>
                        {docInfo && (
                          <span className="small muted">
                            {t("Synced")} <When at={docInfo.fetched_at} />
                            {docInfo.records_count > 0 ? ` · ${docInfo.records_count} ${t("rows")}` : ""}
                          </span>
                        )}
                      </div>
                      <a href={src.url} target="_blank" rel="noreferrer" className="small muted truncate">
                        {src.url}
                      </a>
                    </div>
                    <button
                      type="button"
                      className="ghost sm"
                      disabled={delSource.isPending}
                      onClick={() =>
                        delSource.mutate(src.id, {
                          onSuccess: () => toast({ title: t("Feishu source removed"), icon: "check" }),
                        })
                      }
                    >
                      {t("Remove")}
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          <div className="tax-cat-editor">
            <strong className="small">{t("Add Feishu Docx, Wiki, or Bitable link")}</strong>
            <div className="ml-editor-grid">
              <input
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder={t("Document title, e.g. Q2 Roadmap")}
              />
              <input
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://xxx.feishu.cn/docx/... or /wiki/... or /base/..."
              />
              <select value={role} onChange={(e) => setRole(e.target.value as FeishuSourceRole)}>
                <option value="roadmap">{t("Roadmap")}</option>
                <option value="weekly">{t("Weekly notes")}</option>
                <option value="bitable">{t("Task Bitable")}</option>
                <option value="spec">{t("Design spec")}</option>
              </select>
            </div>
            <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
              <label className="row small" style={{ gap: 5 }}>
                <input type="checkbox" checked={syncNow} onChange={(e) => setSyncNow(e.target.checked)} disabled={!appReady} />
                {t("Sync immediately after adding")}
              </label>
              <button
                type="button"
                className="primary sm right"
                disabled={!title.trim() || !url.trim() || addSource.isPending}
                onClick={() =>
                  addSource.mutate(
                    { title: title.trim(), url: url.trim(), role, sync_now: appReady && syncNow },
                    {
                      onSuccess: (res) => {
                        setTitle("");
                        setUrl("");
                        toast({
                          title: res.applied ? t("Feishu source added") : t("Proposed for maintainer approval"),
                          body: res.applied ? undefined : res.reason,
                          icon: "check",
                        });
                      },
                    },
                  )
                }
              >
                <Icon name="plus" size={14} />
                {addSource.isPending ? t("Adding…") : t("Add source")}
              </button>
            </div>
            <ErrorBox error={addSource.error || delSource.error} />
          </div>
        </div>
      </Section>

      <Section title={t("Paste planning notes or exported Feishu Markdown")}>
        <div className="stack" style={{ gap: 10 }}>
          <p className="small muted" style={{ margin: 0 }}>
            {t("Paste meeting notes, OKRs, or a copied Feishu document. An agent will extract structured mainlines and deliverables as a draft for your review.")}
          </p>
          <input
            value={noteTitle}
            onChange={(e) => setNoteTitle(e.target.value)}
            placeholder={t("Notes title, e.g. Weekly sync 2026-04")}
          />
          <textarea
            rows={8}
            value={markdown}
            onChange={(e) => setMarkdown(e.target.value)}
            placeholder={t("Paste Markdown, bullet points, or Feishu table content here…")}
          />
          <div className="row">
            <button
              type="button"
              className="primary sm"
              disabled={markdown.trim().length < 10 || parseNotes.isPending}
              onClick={() =>
                parseNotes.mutate(
                  { title: noteTitle.trim() || "Planning notes", markdown },
                  {
                    onSuccess: (res) => {
                      toast({
                        title: t("Extracting mainlines from notes"),
                        body: t("A draft will appear on the Mainlines tab once ready."),
                        icon: "sparkles",
                        action: res.event ? { label: t("Watch"), onClick: () => openJob(res.event) } : undefined,
                      });
                    },
                  },
                )
              }
            >
              <Icon name="sparkles" size={14} />
              {parseNotes.isPending ? t("Starting…") : t("Generate mainlines with AI")}
            </button>
          </div>
          <ErrorBox error={parseNotes.error} />
        </div>
      </Section>
    </div>
  );
}

// ---- Tab 3: Gaps & Drift -----------------------------------------------------------------------

function GapsTab({ repo, data }: { repo: string; data: RepoMainlinesView }) {
  const t = useT();
  const toast = useToast();
  const agent = useAgent();
  const [targetIssue, setTargetIssue] = useState<number>(data.tracking_issues[0]?.number ?? 0);

  const sendToTracking = useAct(
    ({ deliverableId, issueNumber }: { deliverableId: string; issueNumber: number }) =>
      api.post<{ proposal_id: string | null; issue_number: number }>(
        `/api/repos/${repo}/mainlines/gaps/${encodeURIComponent(deliverableId)}/to-tracking`,
        { issue_number: issueNumber },
      ),
    [["proposals"], ["issues"], ["mainlines", repo]],
  );

  const askGap = (g: MainlineGapItem) =>
    agent.open({
      prompt: `${t("This roadmap deliverable has no PR or issue yet")}: [${g.mainline_priority} ${g.mainline_title}] ${g.deliverable_title}. ${t("Check the codebase and propose a concrete breakdown or task plan.")}`,
      send: true,
    });

  if (data.gaps.length === 0 && data.drifts.length === 0 && data.blockers.length === 0) {
    return (
      <Empty icon="check">
        {t("No roadmap gaps, status drifts, or critical path blockers detected.")}
      </Empty>
    );
  }

  return (
    <div className="stack" style={{ gap: 16 }}>
      {data.blockers.length > 0 && (
        <Section title={`${t("Critical path blockers")} (${data.blockers.length})`}>
          <div className="list">
            {data.blockers.map((item) => (
              <div key={`blk-${item.deliverable_id}`} className="list-row">
                <StagePill stage={item.stage} />
                <div className="stack tax-grow" style={{ gap: 2 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <span className={`ml-prio-tag prio-${item.mainline_priority.toLowerCase()}`}>{item.mainline_priority}</span>
                    <strong>{item.deliverable_title}</strong>
                    <span className="small muted">· {item.mainline_title}</span>
                  </div>
                  {item.failing_prs.length > 0 && (
                    <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                      <span className="small" style={{ color: "var(--bad)" }}>{t("Failing CI")}:</span>
                      {item.failing_prs.map((n) => (
                        <Link key={n} to={prPath(repo, n)} className="pill status-bad">
                          PR #{n}
                        </Link>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
        </Section>
      )}

      {data.drifts.length > 0 && (
        <Section title={`${t("Feishu vs GitHub status drifts")} (${data.drifts.length})`}>
          <div className="list">
            {data.drifts.map((item) => (
              <div key={`drf-${item.deliverable_id}`} className="list-row">
                <StagePill stage={item.stage} />
                <div className="stack tax-grow" style={{ gap: 3 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <strong>{item.deliverable_title}</strong>
                    <span className="small muted">· {item.mainline_title}</span>
                  </div>
                  {item.drift && <span className="small ml-drift-note">{item.drift}</span>}
                </div>
                <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                  {item.open_prs.map((n) => (
                    <Link key={n} to={prPath(repo, n)} className="pill">
                      PR #{n}
                    </Link>
                  ))}
                  {item.merged_prs.map((n) => (
                    <Link key={n} to={prPath(repo, n)} className="pill status-ok">
                      PR #{n} ✓
                    </Link>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </Section>
      )}

      {data.gaps.length > 0 && (
        <Section
          title={`${t("Planned but unstarted gaps")} (${data.gaps.length})`}
          aside={
            data.tracking_issues.length > 0 && (
              <select
                value={targetIssue}
                onChange={(e) => setTargetIssue(Number(e.target.value))}
                aria-label={t("Target tracking issue")}
              >
                {data.tracking_issues.map((ti) => (
                  <option key={ti.number} value={ti.number}>
                    #{ti.number} {ti.title}
                  </option>
                ))}
              </select>
            )
          }
        >
          <div className="list">
            {data.gaps.map((item) => (
              <div key={`gap-${item.deliverable_id}`} className="list-row">
                <StagePill stage="gap" />
                <div className="stack tax-grow" style={{ gap: 2 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <span className={`ml-prio-tag prio-${item.mainline_priority.toLowerCase()}`}>{item.mainline_priority}</span>
                    <strong>{item.deliverable_title}</strong>
                    <span className="small muted">· {item.mainline_title}</span>
                    {item.critical_path && <span className="ml-alert-chip bad">{t("Critical path")}</span>}
                    {item.due_date && <span className="small muted">{item.due_date}</span>}
                  </div>
                  {item.description && <span className="small muted">{item.description}</span>}
                </div>
                <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                  {targetIssue > 0 && (
                    <button
                      type="button"
                      className="sm"
                      disabled={sendToTracking.isPending}
                      onClick={() =>
                        sendToTracking.mutate(
                          { deliverableId: item.deliverable_id, issueNumber: targetIssue },
                          {
                            onSuccess: () =>
                              toast({
                                title: t("Added to tracking issue proposal"),
                                body: `${t("Review and approve in Approvals for")} #${targetIssue}`,
                                icon: "check",
                              }),
                          },
                        )
                      }
                    >
                      <Icon name="issue" size={13} />
                      {t("Add to tracking issue")}
                    </button>
                  )}
                  <button type="button" className="ghost sm" onClick={() => askGap(item)}>
                    <Icon name="sparkles" size={13} />
                    {t("Ask agent")}
                  </button>
                </div>
              </div>
            ))}
          </div>
          <ErrorBox error={sendToTracking.error} />
        </Section>
      )}
    </div>
  );
}
