// Roadmap & Task Mainlines: repository mainline command center with Feishu Docx/Wiki/Bitable
// sync, Markdown planning-note parser, live GitHub reconciliation, and Gap/Drift detection.

import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  api,
  type CategoryColor,
  type DeliverableProgress,
  type EmergentTaskItem,
  type FeishuProbeResult,
  type FeishuSignal,
  type FeishuSourceRole,
  type Mainline,
  type MainlineDeliverable,
  type MainlineGapItem,
  type MainlineRoadmap,
  type RepoMainlinesView,
} from "../api";
import { useAgent } from "../agent";
import { Empty, ErrorBox, issuePath, PageHead, prPath, Section, useAct, When } from "../components";
import { useMe, useRepos } from "../data";
import { useT } from "../i18n";
import { Icon } from "../icons";
import {
  detectFeishuUrlKind,
  FeishuOnboardingGuide,
  feishuProbeDiagnosis,
  type FeishuGuideMode,
  MainlineSyncProgress,
  StagePill,
  usePushFeishuFeedback,
  useRepoMainlines,
  useTriggerMainlineSync,
} from "../mainlines";
import { DispatchTab, useRepoDispatch } from "../dispatch";
import { openJob } from "../openJob";
import { RepoTabs, useRepoScope } from "../repoScope";
import {
  DailyScrumTab,
  MainlineProgressDrawer,
  MainlineTimelineStrip,
  ScrumPrTableTab,
  useRepoScrum,
} from "../scrum";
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
  const me = useMe();
  if (me.data?.can_see_feishu === false) {
    return (
      <div className="stack" style={{ gap: 16 }}>
        <PageHead title={t("Task mainlines")} />
        <Empty icon="shield">
          {t("Feishu group membership is required to view Feishu, Roadmap, and Mainline content.")}
        </Empty>
      </div>
    );
  }
  return <RoadmapWorkspace />;
}

function RoadmapWorkspace() {
  const t = useT();
  const me = useMe();
  const repos = useRepos();
  const names = (repos.data ? repos.data.map((r) => r.repo) : (me.data?.repos ?? [])).slice().sort((a, b) => a.localeCompare(b));
  const [scope, setScope] = useRepoScope(names);
  const [scrumDate, setScrumDate] = useState<string>("");
  const q = useRepoMainlines(scope);
  const sq = useRepoScrum(scope, scrumDate || undefined);
  const dq = useRepoDispatch(scope);
  const data = q.data;

  const unstaffedBadge = (dq.data?.unstaffed_prs.length ?? 0) + (dq.data?.unowned_issues.length ?? 0);
  const prTableCount = sq.data?.focus_prs.length ?? 0;
  const dailyBadge = sq.data?.day_diff?.prev_date
    ? sq.data.day_diff.new_count
    : (sq.data?.day.entries.length ?? 0);
  const planCount = (data?.roadmap?.mainlines.length ?? 0) + (data?.emergent_tasks?.length ?? 0);
  const tabs = [
    { id: "prs", label: t("PR Progress Table"), count: prTableCount },
    { id: "daily", label: t("Daily Progress"), count: dailyBadge },
    { id: "mainlines", label: t("Mainlines & Timeline"), count: planCount },
    { id: "dispatch", label: t("PR Assignment"), count: unstaffedBadge },
    { id: "feishu", label: t("Feishu & Planning"), count: data?.roadmap?.sources.length ?? 0 },
  ];
  const [tab, setTab] = useTab(tabs, "tab");
  const [guideMode, setGuideMode] = useState<FeishuGuideMode | null>(null);
  const openFeishuGuide = (m: FeishuGuideMode) => {
    setGuideMode(m);
    setTab("feishu");
  };

  return (
    <div className="stack" style={{ gap: 16 }}>
      <PageHead
        title={t("Task mainlines")}
        sub={t("Scrum & roadmap workspace: manage focus PRs and daily project updates synced with Feishu Scrum docs, and track strategic mainlines & timelines.")}
      />
      <RepoTabs names={names} scope={scope} onPick={(next) => { setScope(next); setScrumDate(""); }} />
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
          {tab === "prs" && (
            <ScrumPrTableTab
              repo={scope}
              mainlinesData={data}
              scrumQuery={sq}
              selectedDate={scrumDate}
              onSwitchTab={setTab}
            />
          )}
          {tab === "daily" && (
            <DailyScrumTab
              repo={scope}
              mainlinesData={data}
              scrumQuery={sq}
              selectedDate={scrumDate}
              onSelectDate={setScrumDate}
              onSwitchTab={setTab}
            />
          )}
          {tab === "mainlines" && (
            <MainlinesTab repo={scope} data={data} onSwitchTab={setTab} onOpenFeishuGuide={openFeishuGuide} />
          )}
          {tab === "dispatch" && <DispatchTab repo={scope} onOpenFeishuGuide={openFeishuGuide} />}
          {tab === "feishu" && (
            <FeishuSourcesTab
              repo={scope}
              data={data}
              requestedMode={guideMode}
              onModeHandled={() => setGuideMode(null)}
            />
          )}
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
  onOpenFeishuGuide,
}: {
  repo: string;
  data: RepoMainlinesView;
  onSwitchTab: (id: string) => void;
  onOpenFeishuGuide: (mode: FeishuGuideMode) => void;
}) {
  const t = useT();
  const toast = useToast();
  const sync = useTriggerMainlineSync(repo);
  const pushFeedback = usePushFeishuFeedback(repo);
  const [editing, setEditing] = useState<Mainline | null>(null);
  const expandKey = `am.roadmap.mainlines.expanded.${repo}`;
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => {
    try {
      const raw = localStorage.getItem(expandKey);
      return raw ? (JSON.parse(raw) as Record<string, boolean>) : {};
    } catch {
      return {};
    }
  });
  const setExpandedPersist = (updater: (prev: Record<string, boolean>) => Record<string, boolean>) =>
    setExpanded((prev) => {
      const next = updater(prev);
      try {
        localStorage.setItem(expandKey, JSON.stringify(next));
      } catch {
        // ignore storage errors
      }
      return next;
    });
  const [viewFilter, setViewFilter] = useState<"all" | "attention">("all");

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
  const emergentTasks = data.emergent_tasks ?? [];
  const signals = data.signal_coverage ?? { plan: [], scrum: [], assignment: [] };
  const writebackCount = sources.filter((s) => s.enabled && s.write_back).length;
  const attentionCount = data.blockers.length + data.drifts.length + data.gaps.length;
  const summaryById = new Map(data.summaries.map((s) => [s.id, s]));
  const busy = !!data.active_job || sync.isPending;

  const promoteEmergent = (et: EmergentTaskItem) => {
    const newDeliv: MainlineDeliverable = {
      ...emptyDeliverable(),
      id: slugLocal(et.title, "d"),
      title: et.title,
      description: et.summary,
      linked_prs: et.pr_numbers,
      linked_topics: [et.id],
      pinned: true,
    };
    const matchingMl = mainlines.find(
      (m) => m.linked_categories.includes(et.category_id) || m.title.toLowerCase() === et.category_label.toLowerCase(),
    );
    if (matchingMl) {
      const next = mainlines.map((m) =>
        m.id === matchingMl.id ? { ...m, deliverables: [...m.deliverables, newDeliv] } : m,
      );
      commitMainlines(next, `${t("Added to plan")}: ${et.title}`);
    } else {
      const newMl: Mainline = {
        ...emptyMainline(),
        id: slugLocal(et.category_label || et.title, "ml"),
        title: et.category_label || et.title,
        color: et.category_color || "blue",
        linked_categories: et.category_id ? [et.category_id] : [],
        deliverables: [newDeliv],
      };
      commitMainlines([...mainlines, newMl], `${t("Added to plan")}: ${et.title}`);
    }
  };

  const runFeishuFeedback = () =>
    pushFeedback.mutate(
      { write_docs: writebackCount > 0, notify_users: true, notify_group: data.feishu_status.webhook_configured },
      {
        onSuccess: (res) => {
          const parts: string[] = [];
          if (res.docs_updated.length > 0) parts.push(`${res.docs_updated.length} ${t("Feishu docs updated")}`);
          if (res.users_notified.length > 0) parts.push(`${res.users_notified.length} ${t("members notified")}`);
          if (res.group_sent) parts.push(t("Group card sent"));
          toast({
            title: parts.length ? t("Progress pushed to Feishu") : t("No Feishu write-back docs or member contacts configured yet"),
            body: res.doc_errors.length ? res.doc_errors.join(" · ") : parts.join(" · ") || undefined,
            icon: res.doc_errors.length ? "alert" : "check",
          });
        },
      },
    );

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

      {/* Signal Coverage, Focus Ratio & Actions */}
      <section className="card stack" style={{ gap: 12 }}>
        <div className="signal-strip">
          {(
            [
              ["plan", t("Version Plan")],
              ["scrum", t("Scrum Progress")],
              ["assignment", t("PR Assignment")],
            ] as const
          ).map(([sig, label]) => {
            const titles = signals[sig] ?? [];
            const linked = titles.length > 0;
            return (
              <button
                key={sig}
                type="button"
                className={`signal-chip${linked ? " linked" : ""}`}
                onClick={() => onSwitchTab("feishu")}
                title={linked ? titles.join(", ") : t("Click to link a Feishu doc (optional — works automatically from GitHub too)")}
              >
                <Icon name={linked ? "check" : "sparkles"} size={12} />
                <span>{label}:</span>
                <span className="muted">
                  {linked ? titles.join(" / ") : t("Auto from GitHub")}
                </span>
              </button>
            );
          })}
        </div>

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
            {(data.feishu_status.app_configured || data.feishu_status.webhook_configured) && (
              <button
                type="button"
                className="primary sm"
                disabled={pushFeedback.isPending}
                onClick={runFeishuFeedback}
              >
                <Icon name="send" size={14} />
                {pushFeedback.isPending ? t("Pushing…") : t("Push progress to Feishu")}
              </button>
            )}
            {sources.length > 0 && (
              <button type="button" className="sm" disabled={busy} onClick={() => trigger("sync")}>
                <Icon name="refresh" size={14} />
                {busy ? t("Syncing…") : t("Sync from Feishu")}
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

        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <button
            type="button"
            className={`chip-btn${viewFilter === "all" ? " on" : ""}`}
            style={{ borderStyle: "solid", height: 28 }}
            onClick={() => setViewFilter("all")}
          >
            {t("All tracks & tasks")} ({mainlines.length + emergentTasks.length})
          </button>
          <button
            type="button"
            className={`chip-btn${viewFilter === "attention" ? " on" : ""}`}
            style={{ borderStyle: "solid", height: 28 }}
            onClick={() => setViewFilter("attention")}
          >
            {t("Drifts, blockers & gaps")} ({attentionCount})
          </button>
          {viewFilter === "all" && mainlines.length > 1 && (
            <button
              type="button"
              className="ghost sm right"
              onClick={() => {
                const anyOpen = mainlines.some((m) => expanded[m.id] ?? true);
                const next: Record<string, boolean> = {};
                for (const m of mainlines) next[m.id] = !anyOpen;
                setExpandedPersist(() => next);
              }}
            >
              {mainlines.some((m) => expanded[m.id] ?? true) ? t("Collapse all") : t("Expand all")}
            </button>
          )}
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
        <ErrorBox error={sync.error || saveRoadmap.error || pushFeedback.error} />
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

      {/* Inline Attention View OR Unified Tracks + Emergent PR Clusters */}
      {viewFilter === "attention" ? (
        <GapsTab repo={repo} data={data} />
      ) : (
        <>
      {/* Mainline Timeline Strip */}
      {viewFilter === "all" && mainlines.length > 0 && !editing && (
        <MainlineTimelineStrip
          mainlines={mainlines}
          summaries={data.summaries}
          onSelectMainline={(id) => {
            setExpandedPersist((prev) => ({ ...prev, [id]: true }));
            document.getElementById(`ml-card-${id}`)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
          }}
        />
      )}

      {/* Mainline Cards */}
      {mainlines.length === 0 && !editing ? (
        <section className="card stack" style={{ gap: 14 }}>
          <div className="stack" style={{ gap: 4 }}>
            <div className="row" style={{ gap: 8 }}>
              <Icon name="compass" size={18} />
              <strong>{t("No task mainlines configured yet for this repository.")}</strong>
            </div>
            <span className="small muted">
              {t("Choose how you want to bring in your team's roadmap:")}
            </span>
          </div>
          <div className="feishu-quickstart-grid">
            <div className="feishu-quickstart-card">
              <div className="row" style={{ gap: 6, justifyContent: "space-between" }}>
                <span className="row" style={{ gap: 6 }}>
                  <Icon name="file" size={15} />
                  <strong>{t("Auto-sync Feishu docs")}</strong>
                </span>
                <span className="pill status-ok">{t("Recommended option")}</span>
              </div>
              <p className="small muted" style={{ margin: 0 }}>
                {t("Connect Feishu Docx, Wiki, or Bitable links with a guided 4-step wizard.")}
              </p>
              <button
                type="button"
                className="primary sm"
                onClick={() => onOpenFeishuGuide("app")}
              >
                <Icon name="compass" size={14} />
                {t("Open Feishu setup guide")}
              </button>
            </div>

            <div className="feishu-quickstart-card">
              <div className="row" style={{ gap: 6, justifyContent: "space-between" }}>
                <span className="row" style={{ gap: 6 }}>
                  <Icon name="sparkles" size={15} />
                  <strong>{t("Paste planning notes")}</strong>
                </span>
                <span className="pill">{t("Instant")}</span>
              </div>
              <p className="small muted" style={{ margin: 0 }}>
                {t("Copy any Feishu doc or meeting notes and let AI extract mainlines as a draft.")}
              </p>
              <button
                type="button"
                className="sm"
                onClick={() => onOpenFeishuGuide("paste")}
              >
                <Icon name="sparkles" size={14} />
                {t("Paste planning notes")}
              </button>
            </div>

            <div className="feishu-quickstart-card">
              <div className="row" style={{ gap: 6 }}>
                <Icon name="plus" size={15} />
                <strong>{t("Create mainline manually")}</strong>
              </div>
              <p className="small muted" style={{ margin: 0 }}>
                {t("Define P0/P1/P2 mainlines and deliverables directly on the dashboard.")}
              </p>
              <button
                type="button"
                className="sm"
                onClick={() => setEditing(emptyMainline())}
              >
                <Icon name="plus" size={14} />
                {t("Create mainline manually")}
              </button>
            </div>
          </div>
        </section>
      ) : (
        <div className="stack" style={{ gap: 12 }}>
          {mainlines.map((ml) => {
            const sum = summaryById.get(ml.id);
            const isOpen = expanded[ml.id] ?? true;
            const totalDeliv = ml.deliverables.length;
            const doneDeliv = sum?.done_deliverables ?? 0;
            const computedPct = totalDeliv > 0 ? Math.round((doneDeliv / totalDeliv) * 100) : ml.status === "completed" ? 100 : 0;
            const pct = sum?.progress_pct ?? computedPct;

            return (
              <section id={`ml-card-${ml.id}`} key={ml.id} className={`card ml-card cat-${ml.color}`}>
                <div className="ml-card-head">
                  <button
                    type="button"
                    className="ghost sm ml-expand-btn"
                    onClick={() => setExpandedPersist((prev) => ({ ...prev, [ml.id]: !isOpen }))}
                    aria-expanded={isOpen}
                  >
                    <Icon name={isOpen ? "chevronDown" : "chevronRight"} size={14} />
                  </button>
                  <span className={`ml-prio-tag prio-${ml.priority.toLowerCase()}`}>{t(`Track ${ml.priority}`)}</span>
                  <span className={`cat-dot cat-dot-${ml.color}`} />
                  <div className="stack tax-grow" style={{ gap: 2 }}>
                    <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                      <strong style={{ fontSize: 15 }}>{ml.title}</strong>
                      {ml.status !== "active" && <span className="pill status-idle">{t(ml.status)}</span>}
                      {ml.milestone && <span className="pill">{ml.milestone}</span>}
                      {(ml.start_date || ml.target_date) && (
                        <span className="small muted num">
                          {ml.start_date || "?"} → {ml.target_date || "?"}
                        </span>
                      )}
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

                {(totalDeliv > 0 || ml.progress_override != null) && (
                  <div className="ml-progress-track">
                    <div className={`ml-progress-fill cat-bg-${ml.color}`} style={{ width: `${pct}%` }} />
                  </div>
                )}

                <MainlineProgressDrawer repo={repo} ml={ml} computedPct={computedPct} />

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

      {/* Emergent / Unplanned PR Clusters (unified into the same Plan & Scrum board) */}
      {emergentTasks.length > 0 && (
        <Section
          title={`${t("Emergent PR tasks (unplanned)")} (${emergentTasks.length})`}
          hint={t("Active multi-PR work detected automatically from GitHub that is not yet in the version plan.")}
          collapsible
          storageKey={`am.roadmap.emergent.${repo}`}
        >
          <div className="list">
            {emergentTasks.map((et) => (
              <div key={et.id} className="list-row">
                <div className="stack tax-grow" style={{ gap: 4 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    <span className={`cat-pill compact cat-${et.category_color}`}>
                      <span className="cat-dot" aria-hidden="true" />
                      <span>{et.category_label}</span>
                    </span>
                    <strong>{et.title}</strong>
                    {et.overlap_warning && (
                      <span className="ml-alert-chip warn" title={et.overlap_warning}>
                        ⚠ {t("Possible overlap")}
                      </span>
                    )}
                  </div>
                  {et.summary && <span className="small muted">{et.summary}</span>}
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    {et.prs.map((p) => (
                      <Link key={p.number} to={prPath(repo, p.number)} className="pill">
                        #{p.number} {p.title}
                      </Link>
                    ))}
                  </div>
                </div>
                <button
                  type="button"
                  className="sm"
                  disabled={saveRoadmap.isPending}
                  onClick={() => promoteEmergent(et)}
                >
                  <Icon name="plus" size={13} />
                  {t("Promote to plan")}
                </button>
              </div>
            ))}
          </div>
        </Section>
      )}
        </>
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
              placeholder="v0.5 / Q2"
            />
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Start date")}</span>
            <input
              type="date"
              value={ml.start_date ?? ""}
              onChange={(e) => setMl({ ...ml, start_date: e.target.value || null })}
            />
          </label>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">{t("Target date")}</span>
            <input
              type="date"
              value={ml.target_date ?? ""}
              onChange={(e) => setMl({ ...ml, target_date: e.target.value || null })}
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

function FeishuSourcesTab({
  repo,
  data,
  requestedMode,
  onModeHandled,
}: {
  repo: string;
  data: RepoMainlinesView;
  requestedMode?: FeishuGuideMode | null;
  onModeHandled?: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const sync = useTriggerMainlineSync(repo);
  const pushFeedback = usePushFeishuFeedback(repo);
  const urlInputRef = useRef<HTMLInputElement>(null);
  const notesInputRef = useRef<HTMLTextAreaElement>(null);

  const [title, setTitle] = useState("");
  const [url, setUrl] = useState("");
  const [role, setRole] = useState<FeishuSourceRole>("plan");
  const [selectedSignals, setSelectedSignals] = useState<FeishuSignal[]>(["plan"]);
  const [writeBack, setWriteBack] = useState(true);
  const [syncNow, setSyncNow] = useState(true);
  const [probeResult, setProbeResult] = useState<FeishuProbeResult | null>(null);

  const [noteTitle, setNoteTitle] = useState("");
  const [markdown, setMarkdown] = useState("");

  const addSource = useAct(
    (payload: { title: string; url: string; role: FeishuSourceRole; signals: FeishuSignal[]; write_back: boolean; sync_now: boolean }) =>
      api.post<{ applied: boolean; reason: string; sync_event: string | null }>(`/api/repos/${repo}/mainlines/sources`, payload),
    [["mainlines", repo], ["memory"]],
  );
  const updateSource = useAct(
    ({ id, ...patch }: { id: string; signals?: FeishuSignal[]; write_back?: boolean }) =>
      api.patch<{ applied: boolean; reason: string }>(`/api/repos/${repo}/mainlines/sources/${encodeURIComponent(id)}`, patch),
    [["mainlines", repo], ["memory"]],
  );
  const probeSource = useAct(
    (payload: { url: string }) =>
      api.post<FeishuProbeResult>(`/api/repos/${repo}/mainlines/sources/probe`, payload),
    [],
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
  const detectedKind = detectFeishuUrlKind(url);
  const fetchErrors = data.draft?.fetch_errors ?? [];

  const jumpToUrl = () => {
    urlInputRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
    urlInputRef.current?.focus();
  };
  const jumpToNotes = () => {
    notesInputRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
    notesInputRef.current?.focus();
  };

  const probeDiag = probeResult && !probeResult.ok ? feishuProbeDiagnosis(t, probeResult.hint_code) : null;

  return (
    <div className="stack" style={{ gap: 16 }}>
      <FeishuOnboardingGuide
        sourcesCount={sources.length}
        requestedMode={requestedMode}
        onModeHandled={onModeHandled}
        onJumpToUrl={jumpToUrl}
        onJumpToNotes={jumpToNotes}
      />

      {fetchErrors.length > 0 && (
        <div className="feishu-probe-banner bad" role="alert">
          <Icon name="alert" size={15} />
          <div className="stack" style={{ gap: 4 }}>
            <strong>{t("Some Feishu documents failed to fetch during the last sync")}</strong>
            <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>
              {fetchErrors.map((err, i) => (
                <li key={i}>{err}</li>
              ))}
            </ul>
            <span className="small muted">
              {t("Tip: In Feishu, open the doc's top-right ··· → Add Document App and grant Can view before syncing.")}
            </span>
          </div>
        </div>
      )}

      <Section
        title={t("Connected Feishu documents")}
        tour="feishu-add-source"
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
                const wbInfo = data.feedback_settings?.writebacks?.[src.id];
                const curSignals: FeishuSignal[] =
                  src.signals && src.signals.length > 0
                    ? src.signals
                    : src.role === "weekly" || src.role === "scrum"
                      ? ["scrum"]
                      : src.role === "bitable" || src.role === "task_table" || src.role === "assignment"
                        ? ["assignment"]
                        : ["plan"];
                const toggleSig = (sig: FeishuSignal) => {
                  const has = curSignals.includes(sig);
                  const next = has ? curSignals.filter((x) => x !== sig) : [...curSignals, sig];
                  if (next.length === 0) return;
                  updateSource.mutate(
                    { id: src.id, signals: next },
                    { onSuccess: () => toast({ title: t("Source signals updated"), icon: "check" }) },
                  );
                };
                return (
                  <div key={src.id} className="list-row feishu-secret-row">
                    <div className="stack tax-grow" style={{ gap: 5 }}>
                      <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                        <strong>{src.title}</strong>
                        <span className="pill">{src.kind.toUpperCase()}</span>
                        {docInfo && (
                          <span className="small muted">
                            {t("Synced")} <When at={docInfo.fetched_at} />
                            {docInfo.records_count > 0 ? ` · ${docInfo.records_count} ${t("rows")}` : ""}
                          </span>
                        )}
                        {wbInfo?.at && (
                          <span className="small muted">
                            · {t("Written back")} <When at={wbInfo.at} />
                          </span>
                        )}
                      </div>
                      <a href={src.url} target="_blank" rel="noreferrer" className="small muted truncate">
                        {src.url}
                      </a>
                      <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        {(
                          [
                            ["plan", t("Version Plan")],
                            ["scrum", t("Scrum Progress")],
                            ["assignment", t("PR Assignment")],
                          ] as const
                        ).map(([sig, label]) => {
                          const on = curSignals.includes(sig);
                          return (
                            <button
                              key={sig}
                              type="button"
                              className={`chip-btn${on ? " on" : ""}`}
                              style={{ borderStyle: "solid", height: 24, fontSize: 11.5 }}
                              disabled={updateSource.isPending}
                              onClick={() => toggleSig(sig)}
                            >
                              {label}
                            </button>
                          );
                        })}
                        <label className="row small" style={{ gap: 5, marginLeft: 4 }}>
                          <input
                            type="checkbox"
                            checked={!!src.write_back}
                            disabled={updateSource.isPending}
                            onChange={(e) =>
                              updateSource.mutate(
                                { id: src.id, write_back: e.target.checked },
                                { onSuccess: () => toast({ title: t("Write-back setting updated"), icon: "check" }) },
                              )
                            }
                          />
                          {t("Write progress back")}
                        </label>
                      </div>
                    </div>
                    <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                      {appReady && (
                        <button
                          type="button"
                          className="sm"
                          disabled={pushFeedback.isPending}
                          onClick={() =>
                            pushFeedback.mutate(
                              { write_docs: true, notify_users: false, notify_group: false, source_ids: [src.id] },
                              {
                                onSuccess: (res) =>
                                  toast({
                                    title: res.docs_updated.length ? t("Progress written to Feishu doc") : t("Write-back failed"),
                                    body: res.doc_errors[0] || undefined,
                                    icon: res.docs_updated.length ? "check" : "alert",
                                  }),
                              },
                            )
                          }
                        >
                          <Icon name="send" size={12} />
                          {t("Write back now")}
                        </button>
                      )}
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
                  </div>
                );
              })}
            </div>
          )}

          <div className="tax-cat-editor">
            <strong className="small">{t("Add Feishu Docx, Wiki, Bitable, or Sheet link")}</strong>
            <div className="ml-editor-grid">
              <input
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder={t("Document title, e.g. v0.3 Plan / Scrum / PR Assignment")}
              />
              <input
                ref={urlInputRef}
                value={url}
                onChange={(e) => {
                  const next = e.target.value;
                  setUrl(next);
                  setProbeResult(null);
                }}
                placeholder="https://xxx.feishu.cn/docx/... /wiki/... /base/... /sheets/..."
              />
              <select
                value={role}
                onChange={(e) => {
                  const r = e.target.value as FeishuSourceRole;
                  setRole(r);
                  if (r === "plan" || r === "roadmap") setSelectedSignals(["plan"]);
                  else if (r === "scrum" || r === "weekly") setSelectedSignals(["scrum"]);
                  else if (r === "assignment" || r === "bitable") setSelectedSignals(["assignment"]);
                }}
              >
                <option value="plan">{t("Version Plan")}</option>
                <option value="scrum">{t("Scrum Progress")}</option>
                <option value="assignment">{t("PR Assignment")}</option>
                <option value="roadmap">{t("Roadmap")}</option>
              </select>
            </div>

            <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
              <span className="small muted">{t("Document signals")}:</span>
              {(
                [
                  ["plan", t("Version Plan")],
                  ["scrum", t("Scrum Progress")],
                  ["assignment", t("PR Assignment")],
                ] as const
              ).map(([sig, label]) => {
                const on = selectedSignals.includes(sig);
                return (
                  <button
                    key={sig}
                    type="button"
                    className={`chip-btn${on ? " on" : ""}`}
                    style={{ borderStyle: "solid", height: 24, fontSize: 11.5 }}
                    onClick={() =>
                      setSelectedSignals((prev) => {
                        const next = prev.includes(sig) ? prev.filter((x) => x !== sig) : [...prev, sig];
                        return next.length ? next : prev;
                      })
                    }
                  >
                    {label}
                  </button>
                );
              })}
            </div>

            {detectedKind && (
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                {detectedKind === "docx" && (
                  <span className="pill status-ok">{t("Detected: Feishu Docx")}</span>
                )}
                {detectedKind === "wiki" && (
                  <span className="pill status-ok">{t("Detected: Feishu Wiki")}</span>
                )}
                {detectedKind === "bitable" && (
                  <span className="pill status-ok">{t("Detected: Feishu Bitable")}</span>
                )}
                {detectedKind === "sheet" && (
                  <span className="pill status-ok">{t("Detected: Feishu Sheet")}</span>
                )}
                {detectedKind === "invalid" && (
                  <span className="small" style={{ color: "var(--warn)" }}>
                    {t("Enter a valid Feishu/Lark /docx/, /wiki/, /base/, or /sheets/ link.")}
                  </span>
                )}
              </div>
            )}

            <span className="small muted">
              {t("Tip: Grant Can view in Feishu (··· → Add Document App) for read-only sync, or Can edit to let auto-maintainer write live progress back.")}
            </span>

            <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
              <label className="row small" style={{ gap: 5 }}>
                <input type="checkbox" checked={writeBack} onChange={(e) => setWriteBack(e.target.checked)} />
                {t("Write progress back")}
              </label>
              <label className="row small" style={{ gap: 5 }}>
                <input type="checkbox" checked={syncNow} onChange={(e) => setSyncNow(e.target.checked)} disabled={!appReady} />
                {t("Sync immediately after adding")}
              </label>
              <div className="row right" style={{ gap: 8, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="sm"
                  disabled={!url.trim() || detectedKind === "invalid" || probeSource.isPending}
                  onClick={() =>
                    probeSource.mutate(
                      { url: url.trim() },
                      {
                        onSuccess: (res) => {
                          setProbeResult(res);
                          if (res.ok && res.title && !title.trim()) {
                            setTitle(res.title);
                          }
                        },
                      },
                    )
                  }
                >
                  <Icon name="check" size={14} />
                  {probeSource.isPending ? t("Checking…") : t("Verify access & fetch title")}
                </button>
                <button
                  type="button"
                  className="primary sm"
                  disabled={!title.trim() || !url.trim() || detectedKind === "invalid" || addSource.isPending}
                  onClick={() =>
                    addSource.mutate(
                      {
                        title: title.trim(),
                        url: url.trim(),
                        role,
                        signals: selectedSignals,
                        write_back: writeBack,
                        sync_now: appReady && syncNow,
                      },
                      {
                        onSuccess: (res) => {
                          setTitle("");
                          setUrl("");
                          setProbeResult(null);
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
            </div>

            {probeResult && (
              <div className={`feishu-probe-banner ${probeResult.ok ? "ok" : "bad"}`} role="status">
                <Icon name={probeResult.ok ? "check" : "alert"} size={15} />
                {probeResult.ok ? (
                  <div className="stack" style={{ gap: 2 }}>
                    <strong>
                      {t("Document readable")}: {probeResult.title}
                    </strong>
                    <span className="small muted">
                      {probeResult.chars ?? 0} {t("characters")}
                      {(probeResult.records_count ?? 0) > 0 ? ` · ${probeResult.records_count} ${t("rows")}` : ""}
                    </span>
                  </div>
                ) : (
                  <div className="stack" style={{ gap: 3 }}>
                    <strong>{probeDiag?.title}</strong>
                    <span className="small">{probeDiag?.fix}</span>
                    {probeResult.error && (
                      <code className="small muted">{probeResult.error}</code>
                    )}
                  </div>
                )}
              </div>
            )}

            <ErrorBox error={addSource.error || delSource.error || probeSource.error} />
          </div>
        </div>
      </Section>

      <Section title={t("Paste planning notes or exported Feishu Markdown")} tour="feishu-paste-notes">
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
            ref={notesInputRef}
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
                    <span className={`ml-prio-tag prio-${item.mainline_priority.toLowerCase()}`}>{t(`Track ${item.mainline_priority}`)}</span>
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
                    <span className={`ml-prio-tag prio-${item.mainline_priority.toLowerCase()}`}>{t(`Track ${item.mainline_priority}`)}</span>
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
