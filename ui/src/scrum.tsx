// Daily Scrum & Focus PR Board + Release Banner + Mainline Timeline & Progress Drawer.
// Mirrors the team's Feishu Scrum workflow (# Release, # PR, # YYYY.MM.DD) with
// inline editing and safe, section-targeted Feishu write-back (manual by default,
// with optional 5-second auto-sync toggle and revision conflict detection).

import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  type Mainline,
  type MainlineMilestone,
  type MainlineSummary,
  type ReleaseInfo,
  type RepoMainlinesView,
  type ScrumBoardView,
  type ScrumDay,
  type ScrumEntry,
  type ScrumEntryKind,
  type ScrumFocusPr,
  type ScrumPushResult,
  type ScrumTrackedPr,
  type ScrumUnlistedPr,
} from "./api";
import { Person } from "./avatar";
import { ErrorBox, prPath, Section, useAct, When } from "./components";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { Skeleton, useToast } from "./ui";

export function useRepoScrum(repo: string | null, date?: string) {
  return useQuery({
    queryKey: ["scrum", repo, date ?? ""],
    queryFn: () =>
      api.get<ScrumBoardView>(
        `/api/repos/${repo}/scrum${date ? `?date=${encodeURIComponent(date)}` : ""}`,
      ),
    enabled: !!repo,
    refetchInterval: 30_000,
  });
}

function fmtAge(hours: number): string {
  if (hours < 24) return `${Math.max(1, Math.round(hours))}h`;
  return `${Math.round(hours / 24)}d`;
}

function daysUntil(isoDate?: string | null): number | null {
  if (!isoDate) return null;
  const parsed = Date.parse(`${isoDate}T00:00:00Z`);
  if (Number.isNaN(parsed)) return null;
  const todayUtc = Date.UTC(
    new Date().getUTCFullYear(),
    new Date().getUTCMonth(),
    new Date().getUTCDate(),
  );
  return Math.round((parsed - todayUtc) / 86_400_000);
}

function extractPrNumbersFromText(text: string): number[] {
  const out: number[] = [];
  const seen = new Set<number>();
  const re = /(?:#|\/pull\/)(\d{1,7})\b/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    const n = Number(m[1]);
    if (n > 0 && !seen.has(n)) {
      seen.add(n);
      out.push(n);
    }
  }
  return out;
}

function makeLocalId(prefix: string): string {
  return `${prefix}_${Math.random().toString(36).slice(2, 9)}`;
}

// ---- Top Release Banner ------------------------------------------------------------------------

export function ReleaseBanner({
  repo,
  scrum,
  summaries,
  onSyncTrigger,
}: {
  repo: string;
  scrum: ScrumBoardView;
  summaries: MainlineSummary[];
  onSyncTrigger?: (section: "release") => void;
}) {
  const t = useT();
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const [form, setForm] = useState<ReleaseInfo>(scrum.release);
  const [msText, setMsText] = useState((scrum.release.milestones ?? []).join("\n"));

  useEffect(() => {
    if (!editing) {
      setForm(scrum.release);
      setMsText((scrum.release.milestones ?? []).join("\n"));
    }
  }, [scrum.release, editing]);

  const saveRelease = useAct(
    (release: ReleaseInfo) =>
      api.put<{ ok: boolean; release: ReleaseInfo }>(`/api/repos/${repo}/scrum/release`, { release }),
    [["scrum", repo]],
  );

  const active = summaries.filter((s) => s.status !== "paused");
  const totalD = active.reduce((acc, s) => acc + s.total_deliverables, 0);
  const doneD = active.reduce((acc, s) => acc + s.done_deliverables, 0);
  const overallPct =
    active.length > 0
      ? Math.round(active.reduce((acc, s) => acc + s.progress_pct, 0) / active.length)
      : 0;
  const relDays = daysUntil(scrum.release.release_date);
  const freezeDays = daysUntil(scrum.release.code_freeze_date);
  const hasInfo = !!(
    scrum.release.version ||
    scrum.release.theme ||
    scrum.release.release_manager ||
    scrum.release.release_date ||
    scrum.release.code_freeze_date ||
    scrum.release.milestones.length
  );

  const handleSave = () => {
    const clean: ReleaseInfo = {
      version: form.version.trim(),
      theme: form.theme.trim(),
      release_manager: form.release_manager.trim().replace(/^@/, ""),
      code_freeze_date: form.code_freeze_date?.trim() || null,
      release_date: form.release_date?.trim() || null,
      milestones: msText
        .split("\n")
        .map((s) => s.trim())
        .filter(Boolean)
        .slice(0, 12),
    };
    saveRelease.mutate(clean, {
      onSuccess: () => {
        setEditing(false);
        toast({ title: t("Release info saved"), icon: "check" });
        onSyncTrigger?.("release");
      },
    });
  };

  if (editing) {
    return (
      <section className="card scrum-release-banner stack" style={{ gap: 10 }}>
        <div className="row" style={{ gap: 8, justifyContent: "space-between" }}>
          <strong>{t("Edit Release & Milestones")}</strong>
          <div className="row" style={{ gap: 6 }}>
            <button type="button" className="primary sm" disabled={saveRelease.isPending} onClick={handleSave}>
              <Icon name="check" size={13} />
              {saveRelease.isPending ? t("Saving…") : t("Save")}
            </button>
            <button type="button" className="ghost sm" onClick={() => setEditing(false)}>
              {t("Cancel")}
            </button>
          </div>
        </div>
        <div className="ml-editor-grid">
          <label className="stack" style={{ gap: 3 }}>
            <span className="small muted">{t("Version")}</span>
            <input
              value={form.version}
              onChange={(e) => setForm({ ...form, version: e.target.value })}
              placeholder="v0.5"
            />
          </label>
          <label className="stack" style={{ gap: 3 }}>
            <span className="small muted">{t("Release Manager")}</span>
            <input
              value={form.release_manager}
              onChange={(e) => setForm({ ...form, release_manager: e.target.value })}
              placeholder="github_login"
            />
          </label>
          <label className="stack" style={{ gap: 3 }}>
            <span className="small muted">{t("Code Freeze")}</span>
            <input
              type="date"
              value={form.code_freeze_date ?? ""}
              onChange={(e) => setForm({ ...form, code_freeze_date: e.target.value || null })}
            />
          </label>
          <label className="stack" style={{ gap: 3 }}>
            <span className="small muted">{t("Release Date")}</span>
            <input
              type="date"
              value={form.release_date ?? ""}
              onChange={(e) => setForm({ ...form, release_date: e.target.value || null })}
            />
          </label>
        </div>
        <label className="stack" style={{ gap: 3 }}>
          <span className="small muted">{t("Release Theme")}</span>
          <input
            value={form.theme}
            onChange={(e) => setForm({ ...form, theme: e.target.value })}
            placeholder={t("e.g. Embodied Agentic RL & Multi-Robot Support")}
          />
        </label>
        <label className="stack" style={{ gap: 3 }}>
          <span className="small muted">{t("Key Milestones (one per line)")}</span>
          <textarea
            rows={2}
            value={msText}
            onChange={(e) => setMsText(e.target.value)}
            placeholder={t("e.g. 2027-01-20 Feature complete")}
          />
        </label>
        <ErrorBox error={saveRelease.error} />
      </section>
    );
  }

  return (
    <section className="card scrum-release-banner">
      <div className="row" style={{ gap: 10, flexWrap: "wrap", alignItems: "center" }}>
        <span className="pill status-ok" style={{ fontWeight: 600 }}>
          <Icon name="compass" size={12} />
          {scrum.release.version || t("Release")}
        </span>
        <div className="stack tax-grow" style={{ gap: 2, flex: "1 1 200px", minWidth: 0 }}>
          <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <strong>{scrum.release.theme || (hasInfo ? t("Active release") : t("Set release theme & milestones"))}</strong>
            {scrum.release.release_manager && (
              <span className="small muted row" style={{ gap: 4 }}>
                <span>RM:</span>
                <Person login={scrum.release.release_manager} />
              </span>
            )}
          </div>
          <div className="row small muted" style={{ gap: 10, flexWrap: "wrap" }}>
            {scrum.release.code_freeze_date && (
              <span>
                Code Freeze: <strong>{scrum.release.code_freeze_date}</strong>
                {freezeDays !== null && ` (${freezeDays >= 0 ? `T-${freezeDays}d` : `${Math.abs(freezeDays)}d ago`})`}
              </span>
            )}
            {scrum.release.release_date && (
              <span>
                Release: <strong>{scrum.release.release_date}</strong>
                {relDays !== null && ` (${relDays >= 0 ? `T-${relDays}d` : `${Math.abs(relDays)}d ago`})`}
              </span>
            )}
            {active.length > 0 && (
              <span>
                {t("Overall progress")}: <strong>{overallPct}%</strong>
                {totalD > 0 ? ` (${doneD}/${totalD})` : ""}
              </span>
            )}
          </div>
        </div>
        {scrum.can_edit && (
          <button type="button" className="ghost sm" onClick={() => setEditing(true)}>
            <Icon name="pencil" size={13} />
            {t("Edit release")}
          </button>
        )}
      </div>
      {scrum.release.milestones.length > 0 && (
        <div className="row" style={{ gap: 6, flexWrap: "wrap", marginTop: 8 }}>
          {scrum.release.milestones.map((ms, i) => (
            <span key={i} className="pill small">
              🏁 {ms}
            </span>
          ))}
        </div>
      )}
    </section>
  );
}

// ---- Tab 1: Daily Scrum & Focus PR Workspace ---------------------------------------------------

export function ScrumBoardTab({
  repo,
  mainlinesData,
  scrumQuery,
  selectedDate,
  onSelectDate,
  onSwitchTab,
}: {
  repo: string;
  mainlinesData: RepoMainlinesView;
  scrumQuery: ReturnType<typeof useRepoScrum>;
  selectedDate: string;
  onSelectDate: (d: string) => void;
  onSwitchTab: (tab: string) => void;
}) {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const data = scrumQuery.data;
  const mainlines = mainlinesData.roadmap?.mainlines ?? [];

  // Local editable state for the selected Scrum day
  const [dayDraft, setDayDraft] = useState<ScrumDay | null>(null);
  const [feishuDirty, setFeishuDirty] = useState(false);
  const [conflictInfo, setConflictInfo] = useState<ScrumPushResult | null>(null);
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [originFilter, setOriginFilter] = useState<"all" | "internal" | "external">("all");
  const [tierFilter, setTierFilter] = useState<string>("all");
  const [alignFilter, setAlignFilter] = useState<string>("all");
  const [quickLens, setQuickLens] = useState<"none" | "drift" | "high_impact" | "attention">("none");
  const [sortMode, setSortMode] = useState<"doc" | "priority" | "mainline" | "alerts" | "age">("doc");
  const [showUnlisted, setShowUnlisted] = useState<boolean>(false);
  const [openOnly, setOpenOnly] = useState<boolean>(false);
  const [prSearch, setPrSearch] = useState<string>("");
  const [mlFilter, setMlFilter] = useState<string>("all");
  const [addPrNum, setAddPrNum] = useState<string>("");
  const [editingNotePr, setEditingNotePr] = useState<number | null>(null);
  const [noteDraft, setNoteDraft] = useState<string>("");
  const [editingPeoplePr, setEditingPeoplePr] = useState<number | null>(null);
  const [ownerDraft, setOwnerDraft] = useState<string>("");
  const [reviewerDraft, setReviewerDraft] = useState<string>("");

  // Quick-add entry form state
  const [showAddForm, setShowAddForm] = useState(false);
  const [newMainlineId, setNewMainlineId] = useState<string>("");
  const [newSubtopic, setNewSubtopic] = useState<string>("");
  const [newKind, setNewKind] = useState<ScrumEntryKind>("progress");
  const [newText, setNewText] = useState<string>("");
  const [newOwner, setNewOwner] = useState<string>("");

  // Daily Scrum progress tracker view state
  const [scrumLens, setScrumLens] = useState<"auto" | "new" | "blockers" | "todos" | "all">("auto");
  const [scrumOwnerFilter, setScrumOwnerFilter] = useState<string>("all");
  const [scrumSearch, setScrumSearch] = useState<string>("");
  const [topicExpanded, setTopicExpanded] = useState<Record<string, boolean>>({});
  const [topicFullHistory, setTopicFullHistory] = useState<Record<string, boolean>>({});

  // Inline edit state for an existing ScrumEntry
  const [editingEntryId, setEditingEntryId] = useState<string | null>(null);
  const [editEntryDraft, setEditEntryDraft] = useState<ScrumEntry | null>(null);

  // Collapsible groups persisted in localStorage
  const collapseKey = `am.scrum.groups.${repo}`;
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(() => {
    try {
      const raw = localStorage.getItem(collapseKey);
      return raw ? (JSON.parse(raw) as Record<string, boolean>) : {};
    } catch {
      return {};
    }
  });
  const toggleGroup = (key: string) =>
    setCollapsed((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      try {
        localStorage.setItem(collapseKey, JSON.stringify(next));
      } catch {
        // ignore storage errors
      }
      return next;
    });

  // Sync server day into local state when date or server version changes
  const lastServerStamp = useRef<string>("");
  useEffect(() => {
    if (!data?.day) return;
    const stamp = `${data.selected_date}:${data.day.updated_at ?? ""}:${data.day.entries.length}`;
    if (stamp !== lastServerStamp.current) {
      lastServerStamp.current = stamp;
      setDayDraft(data.day);
    }
  }, [data?.day, data?.selected_date]);

  const saveDay = useAct(
    (payload: { date: string; summary: string; entries: ScrumEntry[] }) =>
      api.put<{ ok: boolean; day: ScrumDay }>(
        `/api/repos/${repo}/scrum/day/${encodeURIComponent(payload.date)}`,
        { summary: payload.summary, entries: payload.entries },
      ),
    [["scrum", repo]],
  );

  const generateDraft = useAct(
    (date: string) =>
      api.post<{ ok: boolean; added: number; day: ScrumDay }>(
        `/api/repos/${repo}/scrum/day/${encodeURIComponent(date)}/generate-draft`,
        {},
      ),
    [["scrum", repo]],
  );

  const saveTrackedPrs = useAct(
    (tracked_prs: ScrumTrackedPr[]) =>
      api.put<{ ok: boolean; tracked_prs: ScrumTrackedPr[] }>(
        `/api/repos/${repo}/scrum/tracked-prs`,
        { tracked_prs },
      ),
    [["scrum", repo]],
  );

  const alignTrackedStatuses = useAct(
    (body: { numbers?: number[] | null; remove_closed?: boolean }) =>
      api.post<{ ok: boolean; updated: number; removed: number; tracked_prs: ScrumTrackedPr[] }>(
        `/api/repos/${repo}/scrum/tracked-prs/align-status`,
        body,
      ),
    [["scrum", repo]],
  );

  const saveSettings = useAct(
    (body: { auto_sync_feishu?: boolean; scrum_source_id?: string | null }) =>
      api.put<{ ok: boolean; auto_sync_feishu: boolean; scrum_source_id: string | null }>(
        `/api/repos/${repo}/scrum/prefs`,
        body,
      ),
    [["scrum", repo]],
  );

  const pullFeishu = useAct(
    (body: { source_id?: string | null; overwrite_date?: string | null }) =>
      api.post<{ ok: boolean; source_title: string; days_imported: string[]; prs_found: number }>(
        `/api/repos/${repo}/scrum/feishu/pull`,
        body,
      ),
    [["scrum", repo], ["mainlines", repo]],
  );

  const pushFeishu = useAct(
    (body: {
      source_id?: string | null;
      date?: string | null;
      include_release?: boolean;
      include_pr?: boolean;
      include_day?: boolean;
      force?: boolean;
    }) => api.post<ScrumPushResult>(`/api/repos/${repo}/scrum/feishu/push`, body),
    [["scrum", repo]],
  );

  const promoteToMainline = useAct(
    (payload: { mainlineId: string; summary: string; date: string; pr_numbers: number[] }) =>
      api.post<{ applied: boolean; reason: string }>(
        `/api/repos/${repo}/mainlines/${encodeURIComponent(payload.mainlineId)}/progress`,
        { summary: payload.summary, date: payload.date, pr_numbers: payload.pr_numbers },
      ),
    [["mainlines", repo]],
  );

  // Debounced 5s auto-sync timer (only active when user explicitly enabled auto_sync_feishu!)
  const autoTimer = useRef<number | null>(null);
  const scheduleAutoPush = (dateStr: string) => {
    setFeishuDirty(true);
    if (!data?.auto_sync_feishu || !data?.scrum_source || !data?.feishu_app_configured) return;
    if (autoTimer.current !== null) window.clearTimeout(autoTimer.current);
    autoTimer.current = window.setTimeout(() => {
      autoTimer.current = null;
      pushFeishu.mutate(
        {
          source_id: data.scrum_source?.id ?? null,
          date: dateStr,
          include_release: true,
          include_pr: true,
          include_day: true,
          force: false,
        },
        {
          onSuccess: (res) => {
            if (res.conflict) {
              setConflictInfo(res);
              toast({
                title: t("Feishu document was modified externally"),
                body: t("Pull latest or force overwrite this section."),
                icon: "alert",
              });
            } else if (res.ok) {
              setFeishuDirty(false);
              setConflictInfo(null);
            }
          },
        },
      );
    }, 5000);
  };

  useEffect(() => {
    return () => {
      if (autoTimer.current !== null) window.clearTimeout(autoTimer.current);
    };
  }, []);

  const activeDay: ScrumDay | null = dayDraft ?? data?.day ?? null;
  const focusPrs = data?.focus_prs ?? [];
  const dayEntries = activeDay?.entries ?? [];
  const bitable = data?.embedded_bitable ?? null;

  // All derived memos must run before any early return to satisfy React's Rules of Hooks.
  const statusOptions = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const s of bitable?.status_options ?? []) {
      if (s && !seen.has(s)) {
        seen.add(s);
        out.push(s);
      }
    }
    for (const p of focusPrs) {
      const s = (p.doc_status ?? "").trim();
      if (s && !seen.has(s)) {
        seen.add(s);
        out.push(s);
      }
    }
    return out;
  }, [bitable?.status_options, focusPrs]);

  const statusCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const p of focusPrs) {
      if (openOnly && p.state !== "open") continue;
      const s = (p.doc_status ?? "").trim();
      if (s) counts.set(s, (counts.get(s) ?? 0) + 1);
    }
    return counts;
  }, [focusPrs, openOnly]);

  const dirtyPrCount = useMemo(
    () => focusPrs.filter((p) => p.dirty).length,
    [focusPrs],
  );

  const unlistedHighPrio = data?.unlisted_high_prio ?? [];

  const planningStats = useMemo(() => {
    let drift = 0;
    let alignable = 0;
    let removable = 0;
    let highImpact = 0;
    let attention = 0;
    let internal = 0;
    let external = 0;
    for (const p of focusPrs) {
      if (p.has_drift) drift += 1;
      if (p.suggested_action === "update_status") alignable += 1;
      if (p.suggested_action === "remove") removable += 1;
      if (p.tier === "P0" || p.mainline?.alignment === "critical_path") highImpact += 1;
      if (p.needs_attention) attention += 1;
      if (p.is_internal) internal += 1;
      else external += 1;
    }
    return { drift, alignable, removable, highImpact, attention, internal, external };
  }, [focusPrs]);

  // Filtered & sorted focus PRs (aligned 1:1 with the Scrum PR table, enriched for planning)
  const filteredPrs = useMemo(() => {
    const q = prSearch.trim().toLowerCase();
    const matched = focusPrs.filter((p) => {
      if (openOnly && p.state !== "open") return false;
      if (statusFilter !== "all" && (p.doc_status ?? "").trim() !== statusFilter) return false;
      if (originFilter === "internal" && !p.is_internal) return false;
      if (originFilter === "external" && p.is_internal) return false;
      if (tierFilter !== "all") {
        if (tierFilter === "unscored" && p.tier) return false;
        if (tierFilter !== "unscored" && (p.tier ?? "") !== tierFilter) return false;
      }
      if (alignFilter !== "all") {
        const al = p.mainline?.alignment ?? "off_track";
        if (alignFilter !== al) return false;
      }
      if (quickLens === "drift" && !p.has_drift) return false;
      if (
        quickLens === "high_impact" &&
        !(p.tier === "P0" || p.mainline?.alignment === "critical_path")
      ) {
        return false;
      }
      if (quickLens === "attention" && !p.needs_attention) return false;
      if (mlFilter !== "all") {
        if (mlFilter === "unlinked" && p.mainline !== null) return false;
        if (mlFilter !== "unlinked" && p.mainline?.mainline_id !== mlFilter) return false;
      }
      if (q) {
        const hay = [
          `#${p.number}`,
          String(p.number),
          p.summary ?? "",
          p.ai_summary ?? "",
          p.title,
          p.tier ?? "",
          p.doc_status ?? "",
          p.owner_text ?? "",
          p.reviewer_text ?? "",
          p.author,
          p.note ?? "",
          p.mainline?.mainline_title ?? "",
          p.mainline?.deliverable_title ?? "",
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (sortMode === "doc") return matched;
    const tierRank = (tier?: string | null) =>
      tier === "P0" ? 0 : tier === "P1" ? 1 : tier === "P2" ? 2 : tier === "P3" ? 3 : 4;
    const alignRank = (al?: string) =>
      al === "critical_path" ? 0 : al === "on_track" ? 1 : 2;

    return [...matched].sort((a, b) => {
      if (sortMode === "priority") {
        return (
          tierRank(a.tier) - tierRank(b.tier) ||
          (b.priority_score ?? -1) - (a.priority_score ?? -1) ||
          alignRank(a.mainline?.alignment) - alignRank(b.mainline?.alignment) ||
          b.number - a.number
        );
      }
      if (sortMode === "mainline") {
        return (
          alignRank(a.mainline?.alignment) - alignRank(b.mainline?.alignment) ||
          tierRank(a.tier) - tierRank(b.tier) ||
          (a.mainline?.mainline_title ?? "zzz").localeCompare(b.mainline?.mainline_title ?? "zzz") ||
          b.number - a.number
        );
      }
      if (sortMode === "alerts") {
        const scoreA = (a.has_drift ? 0 : 2) + (a.needs_attention ? 0 : 1);
        const scoreB = (b.has_drift ? 0 : 2) + (b.needs_attention ? 0 : 1);
        return scoreA - scoreB || tierRank(a.tier) - tierRank(b.tier) || b.age_hours - a.age_hours;
      }
      if (sortMode === "age") {
        return b.age_hours - a.age_hours;
      }
      return 0;
    });
  }, [
    focusPrs,
    openOnly,
    statusFilter,
    originFilter,
    tierFilter,
    alignFilter,
    quickLens,
    mlFilter,
    prSearch,
    sortMode,
  ]);

  const dayDiff = data?.day_diff ?? null;
  const newEntryIdSet = useMemo(
    () => new Set(dayDiff?.new_entry_ids ?? []),
    [dayDiff?.new_entry_ids],
  );
  const hasPrevDayDiff = !!(
    dayDiff?.prev_date &&
    dayDiff.new_count > 0 &&
    dayDiff.new_count < dayEntries.length
  );
  const effectiveScrumLens: "new" | "blockers" | "todos" | "all" =
    scrumLens === "auto" ? (hasPrevDayDiff ? "new" : "all") : scrumLens;

  // Group Scrum entries by mainline -> structured Workstream Topic Cards
  const groupedScrum = useMemo(() => {
    const mlOrder = new Map(mainlines.map((m, i) => [m.id, i]));
    const map = new Map<string, { key: string; title: string; ml: Mainline | null; items: ScrumEntry[] }>();
    for (const e of dayEntries) {
      const ml = e.mainline_id ? mainlines.find((m) => m.id === e.mainline_id) ?? null : null;
      const key = ml ? `ml:${ml.id}` : e.mainline_title ? `custom:${e.mainline_title.toLowerCase()}` : "general";
      const title = ml ? ml.title : e.mainline_title || t("General updates");
      const bucket = map.get(key) ?? { key, title, ml, items: [] };
      bucket.items.push(e);
      map.set(key, bucket);
    }
    const groups = Array.from(map.values()).sort((a, b) => {
      const oa = a.ml ? mlOrder.get(a.ml.id) ?? 999 : a.key === "general" ? 2000 : 1000;
      const ob = b.ml ? mlOrder.get(b.ml.id) ?? 999 : b.key === "general" ? 2000 : 1000;
      return oa - ob || a.title.localeCompare(b.title);
    });
    return groups.map((g) => ({
      ...g,
      topics: buildTopicCards(g.key, g.items, newEntryIdSet, t("General updates")),
    }));
  }, [dayEntries, mainlines, newEntryIdSet, t]);

  // Distinct owners across all workstream topic cards (for instant per-member filtering)
  const scrumOwnerOptions = useMemo(() => {
    const counts = new Map<string, number>();
    for (const g of groupedScrum) {
      for (const tc of g.topics) {
        for (const o of tc.owners) {
          counts.set(o, (counts.get(o) ?? 0) + 1);
        }
      }
    }
    return Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [groupedScrum]);

  // Apply lens (Today's New / Blockers / TODOs / All), owner filter, and search
  const visibleScrumGroups = useMemo(() => {
    const q = scrumSearch.trim().toLowerCase();
    return groupedScrum
      .map((g) => {
        const topics = g.topics
          .map((tc) => {
            if (scrumOwnerFilter !== "all" && !tc.owners.includes(scrumOwnerFilter)) {
              return null;
            }
            const showFull = !!topicFullHistory[tc.key];
            let shownEntries = tc.entries;
            if (effectiveScrumLens === "new" && !showFull) {
              shownEntries = tc.entries.filter((e) => newEntryIdSet.has(e.id));
              if (shownEntries.length === 0 && tc.headerEntry && newEntryIdSet.has(tc.headerEntry.id)) {
                shownEntries = [tc.headerEntry];
              }
            } else if (effectiveScrumLens === "blockers" && !showFull) {
              shownEntries = tc.entries.filter((e) => e.kind === "blocker");
              if (shownEntries.length === 0 && tc.headerEntry?.kind === "blocker") {
                shownEntries = [tc.headerEntry];
              }
            } else if (effectiveScrumLens === "todos" && !showFull) {
              shownEntries = tc.entries.filter((e) => e.kind === "todo");
              if (shownEntries.length === 0 && tc.headerEntry?.kind === "todo") {
                shownEntries = [tc.headerEntry];
              }
            }

            if (q) {
              const titleHit =
                tc.title.toLowerCase().includes(q) ||
                tc.owners.some((o) => o.toLowerCase().includes(q)) ||
                tc.prNumbers.some((n) => `#${n}`.includes(q) || String(n).includes(q));
              if (!titleHit) {
                shownEntries = shownEntries.filter(
                  (e) =>
                    e.text.toLowerCase().includes(q) ||
                    e.subtopic.toLowerCase().includes(q) ||
                    e.owners.some((o) => o.toLowerCase().includes(q)),
                );
              }
            }

            if (shownEntries.length === 0) return null;
            return { ...tc, shownEntries, showFull };
          })
          .filter((x): x is NonNullable<typeof x> => x !== null);
        return { ...g, topics };
      })
      .filter((g) => g.topics.length > 0);
  }, [
    groupedScrum,
    effectiveScrumLens,
    scrumOwnerFilter,
    scrumSearch,
    newEntryIdSet,
    topicFullHistory,
  ]);

  const totalTopicCount = useMemo(
    () => groupedScrum.reduce((acc, g) => acc + g.topics.length, 0),
    [groupedScrum],
  );

  if (scrumQuery.isLoading && !data) {
    return (
      <div className="card">
        <Skeleton rows={6} />
      </div>
    );
  }
  if (scrumQuery.error) {
    return <ErrorBox error={scrumQuery.error} />;
  }
  if (!data || !activeDay) return null;

  const activeDate = selectedDate || data.selected_date;

  const persistDay = (next: ScrumDay, toastMsg?: string) => {
    setDayDraft(next);
    saveDay.mutate(
      { date: next.date, summary: next.summary, entries: next.entries },
      {
        onSuccess: (res) => {
          lastServerStamp.current = `${res.day.date}:${res.day.updated_at ?? ""}:${res.day.entries.length}`;
          setDayDraft(res.day);
          if (toastMsg) toast({ title: toastMsg, icon: "check" });
          scheduleAutoPush(next.date);
        },
      },
    );
  };

  const handleManualPush = (force = false) => {
    if (autoTimer.current !== null) {
      window.clearTimeout(autoTimer.current);
      autoTimer.current = null;
    }
    pushFeishu.mutate(
      {
        source_id: data.scrum_source?.id ?? null,
        date: activeDate,
        include_release: true,
        include_pr: true,
        include_day: true,
        force,
      },
      {
        onSuccess: (res) => {
          if (res.conflict) {
            setConflictInfo(res);
            toast({
              title: t("Feishu doc changed by someone else"),
              body: t("Choose Pull latest or Force overwrite."),
              icon: "alert",
            });
          } else if (res.ok) {
            setFeishuDirty(false);
            setConflictInfo(null);
            toast({
              title: t("Synced to Feishu Scrum doc"),
              body: `${res.source_title ?? ""} (${(res.updated_sections ?? []).join(", ")})`,
              icon: "check",
            });
          } else {
            toast({
              title: t("Feishu sync failed"),
              body: res.reason || t("Unknown error"),
              icon: "alert",
            });
          }
        },
      },
    );
  };

  const handlePull = (overwriteCurrentDate = false) => {
    pullFeishu.mutate(
      {
        source_id: data.scrum_source?.id ?? null,
        overwrite_date: overwriteCurrentDate ? activeDate : null,
      },
      {
        onSuccess: (res) => {
          setConflictInfo(null);
          setFeishuDirty(false);
          lastServerStamp.current = "";
          qc.invalidateQueries({ queryKey: ["scrum", repo] });
          toast({
            title: t("Pulled latest from Feishu"),
            body: `${res.source_title} · ${res.days_imported.length} ${t("days")} · ${res.prs_found} PRs`,
            icon: "check",
          });
        },
      },
    );
  };

  // Scrum PR table row operations (preserving record_id & all Feishu Bitable columns)
  const patchTrackedPr = (prNum: number, patch: Partial<ScrumTrackedPr>) => {
    const exists = data.tracked_prs.some((tp) => tp.number === prNum);
    const prMeta = data.focus_prs.find((p) => p.number === prNum);
    const next = exists
      ? data.tracked_prs.map((tp) => (tp.number === prNum ? { ...tp, ...patch } : tp))
      : [
          {
            number: prNum,
            summary: prMeta?.summary || prMeta?.title || "",
            doc_status: prMeta?.doc_status || "",
            owner_text: prMeta?.owner_text || prMeta?.author || "",
            reviewer_text: prMeta?.reviewer_text || "",
            score_text: prMeta?.score_text || "",
            note: prMeta?.note || "",
            priority_tag: "",
            pinned: true,
            ...patch,
          },
          ...data.tracked_prs,
        ];
    saveTrackedPrs.mutate(next, {
      onSuccess: () => scheduleAutoPush(activeDate),
    });
  };

  const removeTrackedPr = (prNum: number) => {
    const next = data.tracked_prs.filter((tp) => tp.number !== prNum);
    saveTrackedPrs.mutate(next, {
      onSuccess: () => scheduleAutoPush(activeDate),
    });
  };

  const savePrNote = (prNum: number) => {
    setEditingNotePr(null);
    patchTrackedPr(prNum, { note: noteDraft.trim() });
  };

  const savePrPeople = (prNum: number) => {
    setEditingPeoplePr(null);
    patchTrackedPr(prNum, {
      owner_text: ownerDraft.trim(),
      reviewer_text: reviewerDraft.trim(),
    });
  };

  const handleAddTrackedPr = () => {
    const num = Number(addPrNum.replace(/^#/, "").trim());
    if (!num) return;
    if (!data.tracked_prs.some((tp) => tp.number === num)) {
      const picked = data.open_prs_picker.find((p) => p.number === num);
      saveTrackedPrs.mutate(
        [
          {
            number: num,
            summary: picked?.title || "",
            doc_status: statusOptions[0] || "",
            owner_text: picked?.author || "",
            reviewer_text: "",
            score_text: "",
            note: "",
            priority_tag: "",
            pinned: true,
          },
          ...data.tracked_prs,
        ],
        {
          onSuccess: () => {
            setAddPrNum("");
            scheduleAutoPush(activeDate);
          },
        },
      );
    } else {
      setAddPrNum("");
    }
  };

  const handleAddUnlistedPr = (u: ScrumUnlistedPr) => {
    if (data.tracked_prs.some((tp) => tp.number === u.number)) return;
    saveTrackedPrs.mutate(
      [
        {
          number: u.number,
          summary: u.title,
          doc_status: statusOptions[0] || "",
          owner_text: u.author,
          reviewer_text: "",
          score_text: u.priority_score !== null ? String(Math.round(u.priority_score)) : "",
          note: "",
          priority_tag: u.tier || "",
          pinned: true,
        },
        ...data.tracked_prs,
      ],
      {
        onSuccess: () => {
          toast({ title: `#${u.number} ${t("Add to table")}`, icon: "check" });
          scheduleAutoPush(activeDate);
        },
      },
    );
  };

  // Scrum entry operations
  const handleAddEntry = (overrideMlId?: string) => {
    const txt = newText.trim();
    if (!txt) return;
    const mlId = (overrideMlId ?? newMainlineId) || null;
    const ml = mainlines.find((m) => m.id === mlId);
    const prs = extractPrNumbersFromText(txt);
    const owners = newOwner.trim() ? [newOwner.trim().replace(/^@/, "")] : [];
    const entry: ScrumEntry = {
      id: makeLocalId("sc"),
      mainline_id: ml ? ml.id : null,
      mainline_title: ml ? ml.title : "",
      subtopic: newSubtopic.trim(),
      text: txt,
      kind: newKind,
      done: false,
      owners,
      pr_numbers: prs,
    };
    setNewText("");
    setNewSubtopic("");
    persistDay({ ...activeDay, entries: [...activeDay.entries, entry] }, t("Scrum entry added"));
  };

  const toggleTodoDone = (entryId: string) => {
    const nextEntries = activeDay.entries.map((e) =>
      e.id === entryId ? { ...e, done: !e.done } : e,
    );
    persistDay({ ...activeDay, entries: nextEntries });
  };

  const deleteEntry = (entryId: string) => {
    persistDay({
      ...activeDay,
      entries: activeDay.entries.filter((e) => e.id !== entryId),
    });
  };

  const commitEditEntry = () => {
    if (!editEntryDraft || !editEntryDraft.text.trim()) return;
    const ml = mainlines.find((m) => m.id === editEntryDraft.mainline_id);
    const mergedPrs = Array.from(
      new Set([...editEntryDraft.pr_numbers, ...extractPrNumbersFromText(editEntryDraft.text)]),
    );
    const clean: ScrumEntry = {
      ...editEntryDraft,
      mainline_title: ml ? ml.title : editEntryDraft.mainline_title,
      text: editEntryDraft.text.trim(),
      subtopic: editEntryDraft.subtopic.trim(),
      pr_numbers: mergedPrs,
    };
    setEditingEntryId(null);
    setEditEntryDraft(null);
    persistDay(
      {
        ...activeDay,
        entries: activeDay.entries.map((e) => (e.id === clean.id ? clean : e)),
      },
      t("Entry updated"),
    );
  };

  const todoTotal = dayEntries.filter((e) => e.kind === "todo").length;
  const todoDone = dayEntries.filter((e) => e.kind === "todo" && e.done).length;
  const blockerCount = dayEntries.filter((e) => e.kind === "blocker").length;

  return (
    <div className="stack" style={{ gap: 14 }}>
      {/* Top Release Banner */}
      <ReleaseBanner
        repo={repo}
        scrum={data}
        summaries={mainlinesData.summaries}
        onSyncTrigger={() => scheduleAutoPush(activeDate)}
      />

      {/* Scrum Sync & Date Bar */}
      <section className="card stack" style={{ gap: 10 }}>
        <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            <Icon name="clock" size={14} />
            <input
              type="date"
              className="scrum-date-input"
              value={activeDate}
              onChange={(e) => e.target.value && onSelectDate(e.target.value)}
            />
            {data.available_dates.slice(0, 6).map((d) => (
              <button
                key={d}
                type="button"
                className={`chip-btn${d === activeDate ? " on" : ""}`}
                style={{ borderStyle: "solid", height: 26, fontSize: 12 }}
                onClick={() => onSelectDate(d)}
              >
                {d === data.today ? `${t("Today")} (${d.slice(5)})` : d.slice(5)}
              </button>
            ))}
          </div>

          <div className="row right" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            {data.can_edit && (
              <button
                type="button"
                className="sm"
                disabled={generateDraft.isPending}
                onClick={() =>
                  generateDraft.mutate(activeDate, {
                    onSuccess: (res) => {
                      lastServerStamp.current = "";
                      setDayDraft(res.day);
                      toast({
                        title:
                          res.added > 0
                            ? `${t("Draft generated")} (+${res.added})`
                            : t("No new items to add to today's draft"),
                        icon: "sparkles",
                      });
                      if (res.added > 0) scheduleAutoPush(activeDate);
                    },
                  })
                }
              >
                <Icon name="sparkles" size={13} />
                {generateDraft.isPending ? t("Generating…") : t("Generate draft")}
              </button>
            )}

            {data.scrum_source && data.feishu_app_configured ? (
              <>
                <button
                  type="button"
                  className="sm"
                  disabled={pullFeishu.isPending}
                  onClick={() => handlePull(false)}
                  title={`${t("Pull latest from")} ${data.scrum_source.title}`}
                >
                  <Icon name="download" size={13} />
                  {pullFeishu.isPending ? t("Pulling…") : t("Pull Feishu")}
                </button>
                {data.can_edit && (
                  <button
                    type="button"
                    className={`sm ${feishuDirty || dirtyPrCount > 0 ? "primary" : ""}`}
                    disabled={pushFeishu.isPending}
                    onClick={() => handleManualPush(false)}
                  >
                    <Icon name="upload" size={13} />
                    {pushFeishu.isPending
                      ? t("Syncing…")
                      : feishuDirty || dirtyPrCount > 0
                        ? t("Write back to Feishu *")
                        : t("Write back to Feishu")}
                  </button>
                )}
              </>
            ) : (
              <button type="button" className="ghost sm" onClick={() => onSwitchTab("feishu")}>
                <Icon name="file" size={13} />
                {t("Connect Feishu Scrum doc")}
              </button>
            )}
          </div>
        </div>

        {/* Feishu Sync Status & Auto-Sync Toggle Row */}
        {data.scrum_source && (
          <div className="row small muted scrum-sync-meta" style={{ gap: 10, flexWrap: "wrap", alignItems: "center" }}>
            <span className="row" style={{ gap: 4 }}>
              <Icon name="file" size={12} />
              <a href={data.scrum_source.url} target="_blank" rel="noreferrer">
                {data.scrum_source.title}
              </a>
            </span>
            {data.scrum_sources.length > 1 && data.can_edit && (
              <select
                className="scrum-inline-select"
                value={data.scrum_source.id}
                onChange={(e) => saveSettings.mutate({ scrum_source_id: e.target.value })}
              >
                {data.scrum_sources.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.title}
                  </option>
                ))}
              </select>
            )}
            <span>
              {data.last_synced_at ? (
                <>
                  {t("Last synced")}: <When at={data.last_synced_at} />
                  {feishuDirty || dirtyPrCount > 0 ? ` · ${t("Unsynced local edits")}` : ""}
                </>
              ) : (
                dirtyPrCount > 0 ? t("Unsynced local edits") : t("Not written back yet")
              )}
            </span>
            {data.can_edit && (
              <label className="row right" style={{ gap: 5, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={data.auto_sync_feishu}
                  onChange={(e) => saveSettings.mutate({ auto_sync_feishu: e.target.checked })}
                />
                <span>{t("Auto write-back to Feishu (5s)")}</span>
              </label>
            )}
          </div>
        )}

        {/* Optimistic Revision Conflict Banner */}
        {conflictInfo && (
          <div className="scrum-conflict-banner row" style={{ gap: 10, flexWrap: "wrap" }}>
            <Icon name="alert" size={15} />
            <div className="stack tax-grow" style={{ gap: 2 }}>
              <strong>{t("Feishu document was updated by someone else")}</strong>
              <span className="small muted">
                {t("Pull latest first to avoid overwriting teammates' edits, or force overwrite today's section.")}
                {conflictInfo.current_revision ? ` (rev ${conflictInfo.expected_revision ?? "?"} → ${conflictInfo.current_revision})` : ""}
              </span>
            </div>
            <button type="button" className="sm" onClick={() => handlePull(true)}>
              <Icon name="download" size={13} />
              {t("Pull latest & refresh")}
            </button>
            <button type="button" className="primary sm" onClick={() => handleManualPush(true)}>
              {t("Force overwrite section")}
            </button>
            <button type="button" className="ghost sm" onClick={() => setConflictInfo(null)}>
              <Icon name="x" size={13} />
            </button>
          </div>
        )}

        <ErrorBox error={saveDay.error || pushFeishu.error || pullFeishu.error || generateDraft.error} />
      </section>

      {/* Section A: Scrum PR Table (# PR / Embedded Feishu Bitable) */}
      <Section
        title={`${bitable ? t("Scrum PR Table") : t("Focus PRs")} (${filteredPrs.length}/${data.focus_prs.length})`}
        hint={
          bitable
            ? `${t("Synced 1:1 with embedded Feishu Bitable")} · ${bitable.title}`
            : t("Synced with the # PR section of your Scrum doc. Pin PRs, add standup notes, and track CI/review progress.")
        }
        collapsible
        storageKey={`am.scrum.prs.${repo}`}
        aside={
          data.can_edit ? (
            <div className="row" style={{ gap: 6 }}>
              <input
                list={`scrum-open-prs-${repo}`}
                className="scrum-pr-picker"
                value={addPrNum}
                onChange={(e) => setAddPrNum(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && handleAddTrackedPr()}
                placeholder={t("Pin PR #...")}
              />
              <datalist id={`scrum-open-prs-${repo}`}>
                {data.open_prs_picker.slice(0, 60).map((p) => (
                  <option key={p.number} value={String(p.number)}>
                    #{p.number} {p.title.slice(0, 60)} (@{p.author})
                  </option>
                ))}
              </datalist>
              <button type="button" className="sm" onClick={handleAddTrackedPr}>
                <Icon name="plus" size={13} />
                {t("Pin")}
              </button>
            </div>
          ) : undefined
        }
      >
        {/* Planning Pulse Strip: auto-maintainer unique intelligence for 3-second decisions */}
        <div className="scrum-pulse-strip">
          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            <button
              type="button"
              className={`scrum-pulse-pill${quickLens === "drift" ? " is-active" : ""}${planningStats.drift > 0 ? " has-signal tone-accent" : ""}`}
              onClick={() => setQuickLens(quickLens === "drift" ? "none" : "drift")}
            >
              <span>⚡ {t("Status drift")}</span>
              <strong className="num">{planningStats.drift}</strong>
            </button>
            <button
              type="button"
              className={`scrum-pulse-pill${quickLens === "high_impact" ? " is-active" : ""}${planningStats.highImpact > 0 ? " has-signal tone-bad" : ""}`}
              onClick={() => setQuickLens(quickLens === "high_impact" ? "none" : "high_impact")}
            >
              <span>🔥 {t("P0 / Critical path")}</span>
              <strong className="num">{planningStats.highImpact}</strong>
            </button>
            <button
              type="button"
              className={`scrum-pulse-pill${quickLens === "attention" ? " is-active" : ""}${planningStats.attention > 0 ? " has-signal tone-warn" : ""}`}
              onClick={() => setQuickLens(quickLens === "attention" ? "none" : "attention")}
            >
              <span>🚧 {t("Blockers & stale")}</span>
              <strong className="num">{planningStats.attention}</strong>
            </button>

            <div className="scrum-seg-switch" role="group" aria-label={t("All origins")}>
              <button
                type="button"
                className={originFilter === "all" ? "on" : ""}
                onClick={() => setOriginFilter("all")}
              >
                {t("All origins")}
              </button>
              <button
                type="button"
                className={originFilter === "internal" ? "on" : ""}
                onClick={() => setOriginFilter("internal")}
              >
                {t("Internal")} <span className="num">{planningStats.internal}</span>
              </button>
              <button
                type="button"
                className={originFilter === "external" ? "on" : ""}
                onClick={() => setOriginFilter("external")}
              >
                {t("External")} <span className="num">{planningStats.external}</span>
              </button>
            </div>
          </div>

          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            {data.can_edit && planningStats.alignable > 0 && (
              <button
                type="button"
                className="scrum-align-batch-btn"
                disabled={alignTrackedStatuses.isPending}
                onClick={() =>
                  alignTrackedStatuses.mutate(
                    { remove_closed: false },
                    {
                      onSuccess: (res) => {
                        if (res.updated > 0) {
                          toast({
                            title: `${t("Table statuses aligned with system state")} (${res.updated})`,
                            icon: "check",
                          });
                          scheduleAutoPush(activeDate);
                        }
                      },
                    },
                  )
                }
              >
                <Icon name="sparkles" size={12} />
                <span>{t("Align table statuses")}</span>
                <strong className="num">{planningStats.alignable}</strong>
              </button>
            )}
            {data.can_edit && planningStats.removable > 0 && (
              <button
                type="button"
                className="scrum-pulse-pill has-signal tone-ok"
                disabled={alignTrackedStatuses.isPending}
                onClick={() =>
                  alignTrackedStatuses.mutate(
                    { remove_closed: true },
                    {
                      onSuccess: (res) => {
                        if (res.removed > 0) {
                          toast({
                            title: `${t("Merged/closed rows removed")} (${res.removed})`,
                            icon: "check",
                          });
                          scheduleAutoPush(activeDate);
                        }
                      },
                    },
                  )
                }
              >
                <span>🧹 {t("Remove merged/closed")}</span>
                <strong className="num">{planningStats.removable}</strong>
              </button>
            )}
            {unlistedHighPrio.length > 0 && (
              <button
                type="button"
                className={`scrum-unlisted-toggle${showUnlisted ? " is-open" : ""}`}
                onClick={() => setShowUnlisted((v) => !v)}
              >
                <span>💡 +{unlistedHighPrio.length} {t("unlisted high-priority PRs")}</span>
                <Icon name={showUnlisted ? "chevronDown" : "chevronRight"} size={12} />
              </button>
            )}
          </div>
        </div>

        {/* Collapsible Unlisted High-Priority PRs Drawer (keeps main table 1:1 clean!) */}
        {showUnlisted && unlistedHighPrio.length > 0 && (
          <div className="scrum-unlisted-drawer">
            <div className="small muted" style={{ marginBottom: 6 }}>
              {t("High-priority / critical-path Open PRs not yet in your Scrum table")}
            </div>
            <div className="stack" style={{ gap: 6 }}>
              {unlistedHighPrio.map((u) => (
                <div key={u.number} className="scrum-unlisted-item">
                  <div className="stack tax-grow" style={{ gap: 2, minWidth: 0 }}>
                    <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                      <Link to={prPath(repo, u.number)} className="scrum-pr-num-link">
                        <strong>#{u.number}</strong>
                      </Link>
                      {u.tier && (
                        <span className={`scrum-tier-badge tier-${u.tier.toLowerCase()}`}>
                          {u.tier}
                          {u.priority_score !== null ? ` · ${Math.round(u.priority_score)}` : ""}
                        </span>
                      )}
                      <span className={`scrum-origin-tag ${u.is_internal ? "is-internal" : "is-external"}`}>
                        {u.is_internal ? t("Internal") : t("External")}
                      </span>
                      {u.reasons.map((r) => (
                        <span key={r} className="pill small status-warn">{r}</span>
                      ))}
                      <Link to={prPath(repo, u.number)} className="scrum-pr-link">
                        {u.title}
                      </Link>
                    </div>
                    {u.ai_summary && (
                      <div className="small muted scrum-unlisted-summary">{u.ai_summary}</div>
                    )}
                  </div>
                  {data.can_edit && (
                    <button
                      type="button"
                      className="sm"
                      onClick={() => handleAddUnlistedPr(u)}
                    >
                      <Icon name="plus" size={12} />
                      {t("Add to table")}
                    </button>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Filter, Sort & Search Bar */}
        <div className="scrum-table-toolbar">
          <div className="row" style={{ gap: 5, flexWrap: "wrap", alignItems: "center" }}>
            <button
              type="button"
              className={`chip-btn${statusFilter === "all" ? " on" : ""}`}
              style={{ borderStyle: "solid", height: 26, fontSize: 12 }}
              onClick={() => setStatusFilter("all")}
            >
              {t("All statuses")} ({openOnly ? focusPrs.filter((p) => p.state === "open").length : focusPrs.length})
            </button>
            {statusOptions.map((st) => {
              const cnt = statusCounts.get(st) ?? 0;
              return (
                <button
                  key={st}
                  type="button"
                  className={`chip-btn${statusFilter === st ? " on" : ""}`}
                  style={{ borderStyle: "solid", height: 26, fontSize: 12 }}
                  onClick={() => setStatusFilter(statusFilter === st ? "all" : st)}
                >
                  {st} <span className="num muted" style={{ marginLeft: 3 }}>{cnt}</span>
                </button>
              );
            })}
          </div>

          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            {data.can_see_scores !== false && (
              <select
                className="scrum-inline-select"
                value={tierFilter}
                onChange={(e) => setTierFilter(e.target.value)}
                aria-label={t("All priorities")}
              >
                <option value="all">{t("All priorities")}</option>
                <option value="P0">P0</option>
                <option value="P1">P1</option>
                <option value="P2">P2</option>
                <option value="P3">P3</option>
              </select>
            )}
            <select
              className="scrum-inline-select"
              value={alignFilter}
              onChange={(e) => setAlignFilter(e.target.value)}
              aria-label={t("All alignments")}
            >
              <option value="all">{t("All alignments")}</option>
              <option value="critical_path">★ {t("Critical path")}</option>
              <option value="on_track">{t("On track")}</option>
              <option value="off_track">{t("Off track / unlinked")}</option>
            </select>
            {mainlines.length > 0 && (
              <select
                className="scrum-inline-select"
                value={mlFilter}
                onChange={(e) => setMlFilter(e.target.value)}
              >
                <option value="all">{t("All mainlines")}</option>
                {mainlines.map((m) => (
                  <option key={m.id} value={m.id}>
                    [{m.priority}] {m.title}
                  </option>
                ))}
                <option value="unlinked">{t("Unlinked")}</option>
              </select>
            )}
            <select
              className="scrum-inline-select"
              value={sortMode}
              onChange={(e) => setSortMode(e.target.value as typeof sortMode)}
            >
              <option value="doc">{t("Feishu order")}</option>
              <option value="priority">{t("Sort: Priority")}</option>
              <option value="mainline">{t("Sort: Mainline")}</option>
              <option value="alerts">{t("Sort: Alerts first")}</option>
              <option value="age">{t("Sort: Oldest first")}</option>
            </select>
            <label className="row small muted" style={{ gap: 4, cursor: "pointer", whiteSpace: "nowrap" }}>
              <input
                type="checkbox"
                checked={openOnly}
                onChange={(e) => setOpenOnly(e.target.checked)}
              />
              <span>{t("Open only")}</span>
            </label>
            <input
              type="search"
              className="scrum-table-search"
              value={prSearch}
              onChange={(e) => setPrSearch(e.target.value)}
              placeholder={t("Search PR #, summary, owner, comments…")}
            />
          </div>
        </div>

        {filteredPrs.length === 0 ? (
          <div className="small muted" style={{ padding: "12px 4px" }}>
            {t("No matching focus PRs yet. Pin any open PR above or align PRs to a mainline.")}
          </div>
        ) : (
          <div className="scrum-pr-table-wrap">
            <table className="scrum-pr-table">
              <thead>
                <tr>
                  <th style={{ width: 146 }}>{t("PR & Priority")}</th>
                  <th style={{ minWidth: 340 }}>{t("Title, AI Summary & Mainline")}</th>
                  <th style={{ width: 184 }}>{t("System / Table Status")}</th>
                  <th style={{ width: 160 }}>{t("Owner / Reviewer")}</th>
                  <th style={{ minWidth: 220 }}>{t("Progress Comments")}</th>
                  {data.can_edit && <th style={{ width: 32 }} aria-label={t("Actions")} />}
                </tr>
              </thead>
              <tbody>
                {filteredPrs.map((pr) => (
                  <ScrumPrTableRow
                    key={pr.number}
                    repo={repo}
                    pr={pr}
                    canEdit={data.can_edit}
                    statusOptions={statusOptions}
                    isEditingNote={editingNotePr === pr.number}
                    noteDraft={noteDraft}
                    onStartEditNote={() => {
                      setEditingPeoplePr(null);
                      setEditingNotePr(pr.number);
                      setNoteDraft(pr.note || "");
                    }}
                    onChangeNote={setNoteDraft}
                    onSaveNote={() => savePrNote(pr.number)}
                    onCancelNote={() => setEditingNotePr(null)}
                    isEditingPeople={editingPeoplePr === pr.number}
                    ownerDraft={ownerDraft}
                    reviewerDraft={reviewerDraft}
                    onStartEditPeople={() => {
                      setEditingNotePr(null);
                      setEditingPeoplePr(pr.number);
                      setOwnerDraft(pr.owner_text || pr.author || "");
                      setReviewerDraft(pr.reviewer_text || pr.assignees.map((a) => a.login).join(", "));
                    }}
                    onChangeOwner={setOwnerDraft}
                    onChangeReviewer={setReviewerDraft}
                    onSavePeople={() => savePrPeople(pr.number)}
                    onCancelPeople={() => setEditingPeoplePr(null)}
                    onChangeStatus={(nextStatus) => patchTrackedPr(pr.number, { doc_status: nextStatus })}
                    onRemove={() => removeTrackedPr(pr.number)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      {/* Section B: Daily Scrum Progress Tracker (# YYYY.MM.DD) */}
      <Section
        title={`${t("Daily Scrum")} · ${activeDate}`}
        hint={
          dayDiff?.prev_date && dayDiff.carried_count > 0
            ? `${totalTopicCount} ${t("workstreams")} · ✨ ${dayDiff.new_count} ${t("new")} (${t("vs")} ${dayDiff.prev_date.slice(5)}) · ${dayDiff.carried_count} ${t("carried over")}`
            : `${totalTopicCount} ${t("workstreams")} · ${activeDay.entries.length} ${t("items")}${todoTotal ? ` · TODO ${todoDone}/${todoTotal}` : ""}${blockerCount ? ` · 🔴 ${blockerCount} ${t("blockers")}` : ""}`
        }
        aside={
          data.can_edit ? (
            <button
              type="button"
              className={`sm ${showAddForm ? "" : "primary"}`}
              onClick={() => setShowAddForm((v) => !v)}
            >
              <Icon name={showAddForm ? "x" : "plus"} size={13} />
              {showAddForm ? t("Cancel") : t("Add progress")}
            </button>
          ) : undefined
        }
      >
        {/* Daily Scrum Focus Lens & Filter Bar */}
        <div className="scrum-pulse-strip">
          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            {dayDiff?.prev_date && (
              <button
                type="button"
                className={`scrum-pulse-pill${effectiveScrumLens === "new" ? " is-active" : ""}${dayDiff.new_count > 0 ? " has-signal tone-accent" : ""}`}
                onClick={() => setScrumLens("new")}
                title={`${t("vs")} ${dayDiff.prev_date}`}
              >
                <span>✨ {t("New today")}</span>
                <strong className="num">{dayDiff.new_count}</strong>
              </button>
            )}
            <button
              type="button"
              className={`scrum-pulse-pill${effectiveScrumLens === "blockers" ? " is-active" : ""}${blockerCount > 0 ? " has-signal tone-bad" : ""}`}
              onClick={() => setScrumLens(effectiveScrumLens === "blockers" ? "all" : "blockers")}
            >
              <span>🔴 {t("Blockers")}</span>
              <strong className="num">{blockerCount}</strong>
            </button>
            <button
              type="button"
              className={`scrum-pulse-pill${effectiveScrumLens === "todos" ? " is-active" : ""}${todoTotal - todoDone > 0 ? " has-signal tone-warn" : ""}`}
              onClick={() => setScrumLens(effectiveScrumLens === "todos" ? "all" : "todos")}
            >
              <span>☑ {t("Open TODOs")}</span>
              <strong className="num">{todoTotal - todoDone}/{todoTotal}</strong>
            </button>
            <button
              type="button"
              className={`scrum-pulse-pill${effectiveScrumLens === "all" ? " is-active" : ""}`}
              onClick={() => setScrumLens("all")}
            >
              <span>📋 {t("All records")}</span>
              <strong className="num">{dayEntries.length}</strong>
            </button>
          </div>

          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
            {scrumOwnerOptions.length > 0 && (
              <select
                className="scrum-inline-select"
                value={scrumOwnerFilter}
                onChange={(e) => setScrumOwnerFilter(e.target.value)}
                aria-label={t("All members")}
              >
                <option value="all">{t("All members")}</option>
                {scrumOwnerOptions.map(([lg, cnt]) => (
                  <option key={lg} value={lg}>
                    @{lg} ({cnt})
                  </option>
                ))}
              </select>
            )}
            <input
              type="search"
              className="scrum-table-search"
              style={{ width: 185 }}
              value={scrumSearch}
              onChange={(e) => setScrumSearch(e.target.value)}
              placeholder={t("Search Scrum progress…")}
            />
            {effectiveScrumLens === "all" && totalTopicCount > 0 && (
              <button
                type="button"
                className="ghost sm"
                onClick={() => {
                  const anyOpen = visibleScrumGroups.some((g) =>
                    g.topics.some((tc) => !!topicExpanded[tc.key]),
                  );
                  const next: Record<string, boolean> = {};
                  for (const g of visibleScrumGroups) {
                    for (const tc of g.topics) {
                      next[tc.key] = !anyOpen;
                    }
                  }
                  setTopicExpanded(next);
                }}
              >
                {visibleScrumGroups.some((g) => g.topics.some((tc) => !!topicExpanded[tc.key]))
                  ? t("Collapse all")
                  : t("Expand all")}
              </button>
            )}
          </div>
        </div>

        {/* Optional Daily Headline (compact, shown when non-empty or when adding) */}
        {(activeDay.summary || showAddForm) && data.can_edit && (
          <div className="row" style={{ gap: 8, marginBottom: 10 }}>
            <input
              className="tax-grow"
              value={activeDay.summary}
              onChange={(e) => setDayDraft({ ...activeDay, summary: e.target.value })}
              onBlur={() => {
                if (activeDay.summary !== data.day.summary) persistDay(activeDay);
              }}
              placeholder={t("Optional daily summary / standup highlight…")}
            />
          </div>
        )}

        {/* On-demand Quick Add Entry Bar */}
        {data.can_edit && showAddForm && (
          <div className="scrum-add-bar" style={{ marginBottom: 12 }}>
            <select
              value={newMainlineId}
              onChange={(e) => setNewMainlineId(e.target.value)}
              style={{ maxWidth: 210 }}
            >
              <option value="">{t("General / no mainline")}</option>
              {mainlines.map((m) => (
                <option key={m.id} value={m.id}>
                  [{m.priority}] {m.title}
                </option>
              ))}
            </select>
            <select
              value={newKind}
              onChange={(e) => setNewKind(e.target.value as ScrumEntryKind)}
              style={{ width: 96 }}
            >
              <option value="progress">{t("Progress")}</option>
              <option value="todo">TODO</option>
              <option value="blocker">{t("Blocker")}</option>
              <option value="milestone">{t("Milestone")}</option>
            </select>
            <input
              value={newSubtopic}
              onChange={(e) => setNewSubtopic(e.target.value)}
              placeholder={t("Subtopic (optional)")}
              style={{ width: 150 }}
            />
            <input
              className="tax-grow"
              value={newText}
              onChange={(e) => setNewText(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && handleAddEntry()}
              placeholder={t("Write today's progress, metrics, or TODO (type #1234 to auto-link PR)…")}
            />
            <input
              list={`scrum-members-${repo}`}
              value={newOwner}
              onChange={(e) => setNewOwner(e.target.value)}
              placeholder="@owner"
              style={{ width: 120 }}
            />
            <datalist id={`scrum-members-${repo}`}>
              {data.members.map((m) => (
                <option key={m.login} value={m.login}>
                  {m.name ? `${m.login} (${m.name})` : m.login}
                </option>
              ))}
            </datalist>
            <button type="button" className="primary sm" disabled={!newText.trim() || saveDay.isPending} onClick={() => handleAddEntry()}>
              <Icon name="plus" size={13} />
              {t("Add")}
            </button>
          </div>
        )}

        {/* Structured Mainline Groups -> Collapsible Workstream Topic Cards */}
        {visibleScrumGroups.length === 0 ? (
          <div className="small muted" style={{ padding: "14px 4px" }}>
            {effectiveScrumLens === "new" && dayEntries.length > 0
              ? t("No new updates compared to previous Scrum. Switch to All records to browse full history.")
              : t("No Scrum updates for this date yet. Add an entry above, click Generate draft, or Pull from Feishu.")}
          </div>
        ) : (
          <div className="stack" style={{ gap: 12 }}>
            {visibleScrumGroups.map((grp) => {
              const isCollapsed = !!collapsed[grp.key];
              const grpNew = grp.topics.reduce((a, tc) => a + tc.newCount, 0);
              const grpBlockers = grp.topics.reduce((a, tc) => a + tc.blockerCount, 0);
              return (
                <div key={grp.key} className={`scrum-group ${grp.ml ? `cat-${grp.ml.color}` : ""}`}>
                  <div className="scrum-group-head" onClick={() => toggleGroup(grp.key)}>
                    <Icon name={isCollapsed ? "chevronRight" : "chevronDown"} size={14} />
                    {grp.ml && <span className={`ml-prio-tag prio-${grp.ml.priority.toLowerCase()}`}>{grp.ml.priority}</span>}
                    {grp.ml && <span className={`cat-dot cat-dot-${grp.ml.color}`} />}
                    <strong className="tax-grow">{grp.title}</strong>
                    <div className="row" style={{ gap: 6, alignItems: "center" }}>
                      {grpNew > 0 && dayDiff?.prev_date && (
                        <span className="scrum-new-pill">✨ +{grpNew}</span>
                      )}
                      {grpBlockers > 0 && (
                        <span className="ml-alert-chip bad">🔴 {grpBlockers}</span>
                      )}
                      <span className="small muted num">
                        {grp.topics.length} {t("workstreams")}
                      </span>
                    </div>
                  </div>

                  {!isCollapsed && (
                    <div className="scrum-topic-list">
                      {grp.topics.map((tc) => {
                        // In focused lenses (New/Blockers/TODOs) or when searching, auto-expand cards!
                        // In "All records" archive mode, collapse cards by default to clean 1-line summaries.
                        const defaultOpen = effectiveScrumLens !== "all" || !!scrumSearch.trim();
                        const isTopicOpen =
                          topicExpanded[tc.key] !== undefined ? topicExpanded[tc.key] : defaultOpen;
                        const hiddenHistoryCount =
                          tc.entries.length - tc.shownEntries.length;

                        return (
                          <div
                            key={tc.key}
                            className={`scrum-topic-card${tc.newCount > 0 && dayDiff?.prev_date ? " has-new" : ""}${tc.blockerCount > 0 ? " has-blocker" : ""}`}
                          >
                            <div
                              className="scrum-topic-head"
                              onClick={() =>
                                setTopicExpanded((prev) => ({
                                  ...prev,
                                  [tc.key]: !isTopicOpen,
                                }))
                              }
                            >
                              <Icon name={isTopicOpen ? "chevronDown" : "chevronRight"} size={13} />
                              <div className="stack tax-grow" style={{ gap: 2, minWidth: 0 }}>
                                <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                                  <strong className="scrum-topic-title">{tc.title}</strong>
                                  {tc.owners.slice(0, 3).map((lg) => (
                                    <span key={lg} className="small muted">
                                      <Person login={lg} />
                                    </span>
                                  ))}
                                  {tc.prNumbers.slice(0, 3).map((n) => (
                                    <Link
                                      key={n}
                                      to={prPath(repo, n)}
                                      className="pill small"
                                      onClick={(e) => e.stopPropagation()}
                                    >
                                      PR #{n}
                                    </Link>
                                  ))}
                                </div>
                                {!isTopicOpen && tc.previewText && (
                                  <div className="scrum-topic-preview">{tc.previewText}</div>
                                )}
                              </div>

                              <div className="row" style={{ gap: 5, alignItems: "center", flexShrink: 0 }}>
                                {tc.newCount > 0 && dayDiff?.prev_date && (
                                  <span className="scrum-new-pill">+{tc.newCount} {t("new")}</span>
                                )}
                                {tc.blockerCount > 0 && (
                                  <span className="ml-alert-chip bad">🔴 {tc.blockerCount}</span>
                                )}
                                {tc.todoTotal > 0 && (
                                  <span className="pill small muted num">
                                    ☑ {tc.todoDone}/{tc.todoTotal}
                                  </span>
                                )}
                                <span className="small muted num">{tc.entries.length}</span>
                              </div>
                            </div>

                            {isTopicOpen && (
                              <div className="scrum-topic-body">
                                {tc.shownEntries.map((entry) => {
                                  const isEditing = editingEntryId === entry.id && editEntryDraft;
                                  if (isEditing) {
                                    return (
                                      <div key={entry.id} className="scrum-entry editing stack" style={{ gap: 8 }}>
                                        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                                          <select
                                            value={editEntryDraft.mainline_id ?? ""}
                                            onChange={(e) =>
                                              setEditEntryDraft({
                                                ...editEntryDraft,
                                                mainline_id: e.target.value || null,
                                              })
                                            }
                                          >
                                            <option value="">{t("General / no mainline")}</option>
                                            {mainlines.map((m) => (
                                              <option key={m.id} value={m.id}>
                                                [{m.priority}] {m.title}
                                              </option>
                                            ))}
                                          </select>
                                          <select
                                            value={editEntryDraft.kind}
                                            onChange={(e) =>
                                              setEditEntryDraft({
                                                ...editEntryDraft,
                                                kind: e.target.value as ScrumEntryKind,
                                              })
                                            }
                                          >
                                            <option value="progress">{t("Progress")}</option>
                                            <option value="todo">TODO</option>
                                            <option value="blocker">{t("Blocker")}</option>
                                            <option value="milestone">{t("Milestone")}</option>
                                          </select>
                                          <input
                                            value={editEntryDraft.subtopic}
                                            onChange={(e) =>
                                              setEditEntryDraft({ ...editEntryDraft, subtopic: e.target.value })
                                            }
                                            placeholder={t("Subtopic")}
                                            style={{ width: 160 }}
                                          />
                                          <input
                                            value={editEntryDraft.owners.join(", ")}
                                            onChange={(e) =>
                                              setEditEntryDraft({
                                                ...editEntryDraft,
                                                owners: e.target.value
                                                  .split(/[,，\s]+/)
                                                  .map((s) => s.trim().replace(/^@/, ""))
                                                  .filter(Boolean),
                                              })
                                            }
                                            placeholder="owner1, owner2"
                                            style={{ width: 160 }}
                                          />
                                        </div>
                                        <textarea
                                          rows={2}
                                          value={editEntryDraft.text}
                                          onChange={(e) =>
                                            setEditEntryDraft({ ...editEntryDraft, text: e.target.value })
                                          }
                                        />
                                        <div className="row" style={{ gap: 6 }}>
                                          <button type="button" className="primary sm" onClick={commitEditEntry}>
                                            <Icon name="check" size={13} />
                                            {t("Save")}
                                          </button>
                                          <button
                                            type="button"
                                            className="ghost sm"
                                            onClick={() => {
                                              setEditingEntryId(null);
                                              setEditEntryDraft(null);
                                            }}
                                          >
                                            {t("Cancel")}
                                          </button>
                                        </div>
                                      </div>
                                    );
                                  }

                                  const isNewItem = !!(dayDiff?.prev_date && newEntryIdSet.has(entry.id));
                                  const relIndent = Math.max(0, Math.min((entry.indent ?? 0) - tc.baseIndent - 1, 3));
                                  return (
                                    <div
                                      key={entry.id}
                                      className={`scrum-entry${entry.kind === "blocker" ? " is-blocker" : ""}${entry.done ? " is-done" : ""}${isNewItem ? " is-new-entry" : ""}${relIndent > 0 ? " is-indented" : ""}`}
                                      style={relIndent > 0 ? { paddingLeft: 14 + relIndent * 18 } : undefined}
                                    >
                                      {relIndent > 0 && (
                                        <span className="scrum-indent-branch" aria-hidden="true">└</span>
                                      )}
                                      {entry.kind === "todo" ? (
                                        <input
                                          type="checkbox"
                                          checked={entry.done}
                                          disabled={!data.can_edit}
                                          onChange={() => toggleTodoDone(entry.id)}
                                          style={{ marginTop: 3 }}
                                        />
                                      ) : (
                                        <span className={`scrum-kind-dot kind-${entry.kind}`} />
                                      )}
                                      <div className="stack tax-grow" style={{ gap: 3, minWidth: 0 }}>
                                        <div className="scrum-entry-body">
                                          {isNewItem && (
                                            <span className="scrum-new-tag" style={{ marginRight: 6 }}>
                                              {t("NEW")}
                                            </span>
                                          )}
                                          {entry.kind === "blocker" && (
                                            <span className="ml-alert-chip bad" style={{ marginRight: 6 }}>
                                              {t("Blocker")}
                                            </span>
                                          )}
                                          {entry.kind === "milestone" && (
                                            <span className="pill status-ok" style={{ marginRight: 6 }}>
                                              🏁 {t("Milestone")}
                                            </span>
                                          )}
                                          <span className={entry.done ? "scrum-done-text" : ""}>{entry.text}</span>
                                        </div>
                                        {(entry.pr_numbers.length > 0 || entry.owners.length > 0) && (
                                          <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                                            {entry.pr_numbers.map((n) => (
                                              <Link key={n} to={prPath(repo, n)} className="pill small">
                                                PR #{n}
                                              </Link>
                                            ))}
                                            {entry.owners.map((lg) => (
                                              <span key={lg} className="small muted">
                                                <Person login={lg} />
                                              </span>
                                            ))}
                                          </div>
                                        )}
                                      </div>

                                      {data.can_edit && (
                                        <div className="row scrum-entry-actions" style={{ gap: 2 }}>
                                          {grp.ml && (
                                            <button
                                              type="button"
                                              className="ghost sm"
                                              title={t("Log to mainline progress timeline")}
                                              onClick={() =>
                                                promoteToMainline.mutate(
                                                  {
                                                    mainlineId: grp.ml!.id,
                                                    summary: `[${tc.title}] ${entry.text}`,
                                                    date: activeDate,
                                                    pr_numbers: entry.pr_numbers,
                                                  },
                                                  {
                                                    onSuccess: (res) =>
                                                      toast({
                                                        title: res.applied
                                                          ? t("Logged to mainline timeline")
                                                          : t("Proposed for maintainer approval"),
                                                        icon: "check",
                                                      }),
                                                  },
                                                )
                                              }
                                            >
                                              <Icon name="compass" size={12} />
                                            </button>
                                          )}
                                          <button
                                            type="button"
                                            className="ghost sm"
                                            title={t("Edit")}
                                            onClick={() => {
                                              setEditingEntryId(entry.id);
                                              setEditEntryDraft({ ...entry });
                                            }}
                                          >
                                            <Icon name="pencil" size={12} />
                                          </button>
                                          <button
                                            type="button"
                                            className="ghost sm"
                                            title={t("Delete")}
                                            onClick={() => deleteEntry(entry.id)}
                                          >
                                            <Icon name="x" size={12} />
                                          </button>
                                        </div>
                                      )}
                                    </div>
                                  );
                                })}

                                {/* Per-card footer: peek at carried-over history or add under this topic */}
                                {(hiddenHistoryCount > 0 || tc.showFull || data.can_edit) && (
                                  <div className="scrum-topic-foot row" style={{ gap: 8 }}>
                                    {(hiddenHistoryCount > 0 || tc.showFull) && effectiveScrumLens !== "all" && (
                                      <button
                                        type="button"
                                        className="ghost sm"
                                        style={{ fontSize: 11.5, padding: "2px 6px" }}
                                        onClick={() =>
                                          setTopicFullHistory((prev) => ({
                                            ...prev,
                                            [tc.key]: !tc.showFull,
                                          }))
                                        }
                                      >
                                        {tc.showFull
                                          ? t("Show new only")
                                          : `${t("Show full history")} (+${hiddenHistoryCount})`}
                                      </button>
                                    )}
                                    {data.can_edit && (
                                      <button
                                        type="button"
                                        className="ghost sm right"
                                        style={{ fontSize: 11.5, padding: "2px 6px" }}
                                        onClick={() => {
                                          setNewMainlineId(grp.ml?.id ?? "");
                                          setNewSubtopic(tc.title);
                                          setNewOwner(tc.owners[0] ?? "");
                                          setShowAddForm(true);
                                        }}
                                      >
                                        + {t("Add progress")}
                                      </button>
                                    )}
                                  </div>
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </Section>
    </div>
  );
}

interface ScrumTopicCard {
  key: string;
  title: string;
  headerEntry: ScrumEntry | null;
  baseIndent: number;
  entries: ScrumEntry[];
  owners: string[];
  prNumbers: number[];
  newCount: number;
  blockerCount: number;
  todoTotal: number;
  todoDone: number;
  previewText: string;
}

function cleanTopicHeading(text: string): string {
  const cleaned = text.replace(/\s*@[A-Za-z0-9_.-]+/g, "").replace(/[:：]\s*$/, "").trim();
  return cleaned || text.trim();
}

function buildTopicCards(
  groupKey: string,
  items: ScrumEntry[],
  newIdSet: Set<string>,
  fallbackTitle: string,
): ScrumTopicCard[] {
  interface RawCard {
    key: string;
    title: string;
    headerEntry: ScrumEntry | null;
    baseIndent: number;
    entries: ScrumEntry[];
  }
  const raw: RawCard[] = [];
  let current: RawCard | null = null;

  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    const ind = item.indent ?? 0;
    const nextInd = i + 1 < items.length ? (items[i + 1].indent ?? 0) : 0;
    const isHeader = ind <= 1 && (nextInd > ind || ind === 1 || raw.length === 0);

    if (isHeader) {
      current = {
        key: `${groupKey}:${item.id}`,
        title: cleanTopicHeading(item.text),
        headerEntry: item,
        baseIndent: ind,
        entries: [],
      };
      raw.push(current);
    } else if (current && ind > current.baseIndent) {
      current.entries.push(item);
    } else if (item.subtopic && (!current || current.title !== item.subtopic)) {
      current = {
        key: `${groupKey}:sub:${item.subtopic}:${i}`,
        title: item.subtopic,
        headerEntry: null,
        baseIndent: Math.max(0, ind - 1),
        entries: [item],
      };
      raw.push(current);
    } else if (current) {
      current.entries.push(item);
    } else {
      current = {
        key: `${groupKey}:fallback:${i}`,
        title: item.subtopic || fallbackTitle,
        headerEntry: null,
        baseIndent: 0,
        entries: [item],
      };
      raw.push(current);
    }
  }

  return raw.map((c) => {
    const entries = c.entries.length > 0 ? c.entries : c.headerEntry ? [c.headerEntry] : [];
    const all =
      c.headerEntry && entries[0]?.id !== c.headerEntry.id
        ? [c.headerEntry, ...entries]
        : entries;
    const owners = Array.from(new Set(all.flatMap((e) => e.owners)));
    const prNumbers = Array.from(new Set(all.flatMap((e) => e.pr_numbers)));
    const newEntries = all.filter((e) => newIdSet.has(e.id));
    const blockerCount = all.filter((e) => e.kind === "blocker").length;
    const todos = all.filter((e) => e.kind === "todo");
    const todoDone = todos.filter((e) => e.done).length;
    const firstNewChild = entries.find((e) => newIdSet.has(e.id));
    const previewText = (firstNewChild ?? entries[0])?.text ?? "";
    return {
      key: c.key,
      title: c.title,
      headerEntry: c.headerEntry,
      baseIndent: c.baseIndent,
      entries,
      owners,
      prNumbers,
      newCount: newEntries.length,
      blockerCount,
      todoTotal: todos.length,
      todoDone,
      previewText,
    };
  });
}

function docStatusTone(status: string): string {
  const s = status.toLowerCase();
  if (!s) return "";
  if (s.includes("merge") || s.includes("合并") || s.includes("done")) return "is-ok";
  if (s.includes("under review") || s.includes("正在")) return "is-accent";
  if (s.includes("pending") || s.includes("排队")) return "is-warn";
  if (s.includes("reject") || s.includes("未 ready") || s.includes("block")) return "is-bad";
  return "";
}

function ScrumPrTableRow({
  repo,
  pr,
  canEdit,
  statusOptions,
  isEditingNote,
  noteDraft,
  onStartEditNote,
  onChangeNote,
  onSaveNote,
  onCancelNote,
  isEditingPeople,
  ownerDraft,
  reviewerDraft,
  onStartEditPeople,
  onChangeOwner,
  onChangeReviewer,
  onSavePeople,
  onCancelPeople,
  onChangeStatus,
  onRemove,
}: {
  repo: string;
  pr: ScrumFocusPr;
  canEdit: boolean;
  statusOptions: string[];
  isEditingNote: boolean;
  noteDraft: string;
  onStartEditNote: () => void;
  onChangeNote: (v: string) => void;
  onSaveNote: () => void;
  onCancelNote: () => void;
  isEditingPeople: boolean;
  ownerDraft: string;
  reviewerDraft: string;
  onStartEditPeople: () => void;
  onChangeOwner: (v: string) => void;
  onChangeReviewer: (v: string) => void;
  onSavePeople: () => void;
  onCancelPeople: () => void;
  onChangeStatus: (nextStatus: string) => void;
  onRemove: () => void;
}) {
  const t = useT();
  const liveCls =
    pr.state === "merged"
      ? "status-ok"
      : pr.state === "closed"
        ? ""
        : pr.ci_state === "failed" || pr.merge_phase === "failed"
          ? "status-bad"
          : pr.armed || pr.status_label === "已批准"
            ? "status-ok"
            : pr.status_label === "待修改"
              ? "status-warn"
              : "";

  const currentStatus = (pr.doc_status ?? "").trim();
  const opts = currentStatus && !statusOptions.includes(currentStatus)
    ? [currentStatus, ...statusOptions]
    : statusOptions;

  // Prefer real GitHub PR title as headline, and full AI summary (or distinct Feishu summary) below it.
  const headline =
    pr.title && pr.title !== `PR #${pr.number}`
      ? pr.title
      : (pr.summary ?? "").trim() || pr.title;
  const aiSummary = (pr.ai_summary ?? "").trim();
  const docSummary = (pr.summary ?? "").trim();
  const secondarySummary =
    aiSummary || (docSummary && docSummary !== headline ? docSummary : "");

  const ownerDisplay = (pr.owner_text ?? "").trim() || pr.author;
  const reviewerDisplay =
    (pr.reviewer_text ?? "").trim() || pr.assignees.map((a) => a.login).join(", ");
  const alerts = pr.alerts ?? [];
  const diffTooltip =
    pr.additions || pr.deletions
      ? `+${pr.additions ?? 0} / -${pr.deletions ?? 0}${pr.files_count ? ` · ${pr.files_count} files` : ""}`
      : undefined;

  return (
    <tr
      className={`scrum-pr-tr${pr.dirty ? " is-dirty" : ""}${pr.state !== "open" ? " is-closed" : ""}${pr.has_drift ? " has-drift" : ""}`}
    >
      {/* Col 1: PR # + Priority Tier + Internal/External + Age + Alerts */}
      <td className="scrum-td-pr">
        <div className="stack" style={{ gap: 5 }}>
          <div className="row" style={{ gap: 5, alignItems: "center", flexWrap: "wrap" }}>
            <Link to={prPath(repo, pr.number)} className="scrum-pr-num-link">
              <strong>#{pr.number}</strong>
            </Link>
            {pr.tier ? (
              <span
                className={`scrum-tier-badge tier-${pr.tier.toLowerCase()}`}
                title={
                  pr.priority_score !== null && pr.priority_score !== undefined
                    ? `Score: ${pr.priority_score}`
                    : undefined
                }
              >
                {pr.tier}
                {pr.priority_score !== null && pr.priority_score !== undefined
                  ? `·${Math.round(pr.priority_score)}`
                  : ""}
              </span>
            ) : pr.score_text ? (
              <span className="scrum-tier-badge tier-muted">{pr.score_text}</span>
            ) : null}
            {pr.dirty && (
              <span className="scrum-dirty-dot" title={t("Pending Feishu sync")} />
            )}
          </div>

          <div className="row" style={{ gap: 5, alignItems: "center", flexWrap: "wrap" }}>
            <span
              className={`scrum-origin-tag ${pr.is_internal ? "is-internal" : "is-external"}`}
              title={pr.author_association || undefined}
            >
              {pr.is_internal ? t("Internal") : t("External")}
            </span>
            {pr.age_hours > 0 && (
              <span className="small muted num">{fmtAge(pr.age_hours)}</span>
            )}
          </div>

          {alerts.length > 0 && (
            <div className="row" style={{ gap: 4, flexWrap: "wrap" }}>
              {alerts.slice(0, 2).map((al) => (
                <span key={al.code} className={`scrum-alert-chip tone-${al.tone}`}>
                  {al.label}
                </span>
              ))}
            </div>
          )}
        </div>
      </td>

      {/* Col 2: Title + Diff Size + FULL AI Core Summary + Mainline & Relevance */}
      <td className="scrum-td-summary">
        <div className="stack" style={{ gap: 5 }}>
          <div className="row" style={{ gap: 6, alignItems: "baseline" }}>
            <Link to={prPath(repo, pr.number)} className="scrum-pr-link">
              {headline}
            </Link>
            {pr.size_bucket && (
              <span
                className={`scrum-size-tag size-${pr.size_bucket.toLowerCase()}`}
                title={diffTooltip}
              >
                {pr.size_bucket}
              </span>
            )}
          </div>

          {secondarySummary && (
            <div className="scrum-ai-summary">
              {secondarySummary}
            </div>
          )}

          <div className="row" style={{ gap: 5, flexWrap: "wrap", alignItems: "center" }}>
            {pr.mainline ? (
              <>
                <span className={`cat-pill compact cat-${pr.mainline.mainline_color}`}>
                  <span className="cat-dot" aria-hidden="true" />
                  <span>{pr.mainline.mainline_title}</span>
                </span>
                <span
                  className={`scrum-align-tag align-${pr.mainline.alignment}`}
                  title={pr.mainline.reason || undefined}
                >
                  {pr.mainline.alignment === "critical_path"
                    ? `★ ${t("Critical path")}`
                    : pr.mainline.alignment === "on_track"
                      ? t("On track")
                      : t("Off track / unlinked")}
                </span>
                {pr.mainline.deliverable_title && (
                  <span className="small muted scrum-deliv-tag">
                    · {pr.mainline.deliverable_title}
                  </span>
                )}
              </>
            ) : (
              <span className="scrum-align-tag align-off_track">
                {t("Off track / unlinked")}
              </span>
            )}
          </div>
        </div>
      </td>

      {/* Col 3: Live System Status + Feishu Table Status + 1-click Align */}
      <td className="scrum-td-status">
        <div className="stack" style={{ gap: 5 }}>
          <div className="row" style={{ gap: 4, alignItems: "center", flexWrap: "wrap" }}>
            <span className="scrum-sys-label">{t("System")}</span>
            <span className={`pill small ${liveCls}`}>{pr.status_label}</span>
          </div>

          {canEdit && opts.length > 0 ? (
            <select
              className={`scrum-status-select ${docStatusTone(currentStatus)}`}
              value={currentStatus}
              onChange={(e) => onChangeStatus(e.target.value)}
              aria-label={t("Doc Status")}
            >
              <option value="">—</option>
              {opts.map((st) => (
                <option key={st} value={st}>
                  {st}
                </option>
              ))}
            </select>
          ) : currentStatus ? (
            <span className={`scrum-status-pill ${docStatusTone(currentStatus)}`}>{currentStatus}</span>
          ) : (
            <span className="small muted">—</span>
          )}

          {canEdit && pr.suggested_action === "update_status" && pr.suggested_doc_status && (
            <button
              type="button"
              className="scrum-align-inline-btn"
              onClick={() => onChangeStatus(pr.suggested_doc_status!)}
              title={pr.suggested_reason || undefined}
            >
              <span>↳ {t("Align to")} {pr.suggested_doc_status}</span>
            </button>
          )}
          {canEdit && pr.suggested_action === "remove" && (
            <button
              type="button"
              className="scrum-align-inline-btn is-remove"
              onClick={onRemove}
              title={pr.suggested_reason || undefined}
            >
              <span>↳ {pr.suggested_reason || t("Remove row")} · {t("Remove row")}</span>
            </button>
          )}
        </div>
      </td>

      {/* Col 4: Owner / Reviewer */}
      <td className="scrum-td-people">
        {isEditingPeople ? (
          <div className="stack" style={{ gap: 4 }}>
            <input
              className="scrum-cell-input"
              value={ownerDraft}
              autoFocus
              onChange={(e) => onChangeOwner(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") onSavePeople();
                if (e.key === "Escape") onCancelPeople();
              }}
              placeholder={t("Owner")}
            />
            <input
              className="scrum-cell-input"
              value={reviewerDraft}
              onChange={(e) => onChangeReviewer(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") onSavePeople();
                if (e.key === "Escape") onCancelPeople();
              }}
              placeholder={t("Reviewer")}
            />
            <div className="row" style={{ gap: 4 }}>
              <button type="button" className="primary sm" onClick={onSavePeople}>
                {t("Save")}
              </button>
              <button type="button" className="ghost sm" onClick={onCancelPeople}>
                <Icon name="x" size={12} />
              </button>
            </div>
          </div>
        ) : (
          <div
            className={`scrum-people-cell${canEdit ? " is-editable" : ""}`}
            onClick={canEdit ? onStartEditPeople : undefined}
            title={canEdit ? t("Click to edit owner/reviewer…") : undefined}
          >
            <div className="scrum-person-line">
              <span className="scrum-role-tag">O</span>
              <span className="scrum-person-val">{ownerDisplay || "—"}</span>
            </div>
            <div className="scrum-person-line">
              <span className="scrum-role-tag">R</span>
              <span
                className={`scrum-person-val${reviewerDisplay ? "" : pr.state === "open" ? " is-unassigned" : " muted"}`}
              >
                {reviewerDisplay || (pr.state === "open" ? t("Unassigned") : "—")}
              </span>
            </div>
          </div>
        )}
      </td>

      {/* Col 5: Progress Comments (multi-line text synced with Feishu Bitable Comments column) */}
      <td className="scrum-td-comments">
        {isEditingNote ? (
          <div className="stack" style={{ gap: 5 }}>
            <textarea
              className="scrum-comments-textarea"
              rows={Math.min(8, Math.max(3, (noteDraft.match(/\n/g)?.length ?? 0) + 2))}
              value={noteDraft}
              autoFocus
              onChange={(e) => onChangeNote(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) onSaveNote();
                if (e.key === "Escape") onCancelNote();
              }}
              placeholder={t("Add standup note (e.g. waiting for CI, merge today)…")}
            />
            <div className="row" style={{ gap: 4 }}>
              <button type="button" className="primary sm" onClick={onSaveNote}>
                <Icon name="check" size={12} />
                {t("Save")}
              </button>
              <button type="button" className="ghost sm" onClick={onCancelNote}>
                {t("Cancel")}
              </button>
            </div>
          </div>
        ) : (
          <div
            className={`scrum-comments-cell${canEdit ? " is-editable" : ""}${pr.note ? "" : " is-empty"}`}
            onClick={canEdit ? onStartEditNote : undefined}
            title={canEdit ? t("Click to edit progress comments…") : undefined}
          >
            {pr.note || (canEdit ? t("Click to edit progress comments…") : "—")}
          </div>
        )}
      </td>

      {/* Col 6: Remove */}
      {canEdit && (
        <td className="scrum-td-actions">
          <button
            type="button"
            className="ghost sm"
            onClick={onRemove}
            title={t("Remove row")}
            style={{ padding: "2px 5px" }}
          >
            <Icon name="x" size={12} />
          </button>
        </td>
      )}
    </tr>
  );
}

// ---- Tab 2: Mainline Timeline Strip & Quick Progress Drawer ------------------------------------

export function MainlineTimelineStrip({
  mainlines,
  summaries,
  onSelectMainline,
}: {
  mainlines: Mainline[];
  summaries: MainlineSummary[];
  onSelectMainline?: (id: string) => void;
}) {
  const t = useT();
  const sumMap = new Map(summaries.map((s) => [s.id, s]));

  const dated = mainlines.filter((m) => m.start_date || m.target_date || (m.milestones?.length ?? 0) > 0);
  if (mainlines.length === 0) return null;

  const todayMs = Date.UTC(
    new Date().getUTCFullYear(),
    new Date().getUTCMonth(),
    new Date().getUTCDate(),
  );
  const allTimes: number[] = [todayMs];
  for (const m of mainlines) {
    if (m.start_date) {
      const p = Date.parse(`${m.start_date}T00:00:00Z`);
      if (!Number.isNaN(p)) allTimes.push(p);
    }
    if (m.target_date) {
      const p = Date.parse(`${m.target_date}T00:00:00Z`);
      if (!Number.isNaN(p)) allTimes.push(p);
    }
    for (const ms of m.milestones ?? []) {
      if (ms.date) {
        const p = Date.parse(`${ms.date}T00:00:00Z`);
        if (!Number.isNaN(p)) allTimes.push(p);
      }
    }
  }

  const minMs = Math.min(...allTimes) - 7 * 86_400_000;
  const maxMs = Math.max(...allTimes, todayMs + 30 * 86_400_000) + 7 * 86_400_000;
  const span = Math.max(maxMs - minMs, 14 * 86_400_000);
  const pctOf = (ms: number) => Math.max(0, Math.min(100, ((ms - minMs) / span) * 100));
  const todayPct = pctOf(todayMs);

  const fmtShort = (ms: number) => new Date(ms).toISOString().slice(0, 10);

  return (
    <section className="card stack" style={{ gap: 10 }}>
      <div className="row" style={{ gap: 8, justifyContent: "space-between", flexWrap: "wrap" }}>
        <div className="row" style={{ gap: 6 }}>
          <Icon name="activity" size={15} />
          <strong>{t("Mainline Timeline")}</strong>
          <span className="small muted">
            {fmtShort(minMs)} → {fmtShort(maxMs)}
          </span>
        </div>
        {dated.length === 0 && (
          <span className="small muted">
            {t("Set start/target dates or milestones on mainlines below to plot the schedule.")}
          </span>
        )}
      </div>

      <div className="ml-timeline-grid">
        {mainlines.map((ml) => {
          const sum = sumMap.get(ml.id);
          const pct = sum?.progress_pct ?? 0;
          const startMs = ml.start_date ? Date.parse(`${ml.start_date}T00:00:00Z`) : todayMs - 10 * 86_400_000;
          const endMs = ml.target_date ? Date.parse(`${ml.target_date}T00:00:00Z`) : todayMs + 28 * 86_400_000;
          const left = pctOf(Number.isNaN(startMs) ? todayMs : startMs);
          const right = pctOf(Number.isNaN(endMs) ? todayMs + 28 * 86_400_000 : endMs);
          const width = Math.max(6, right - left);
          const overdue = !!ml.target_date && ml.status !== "completed" && !Number.isNaN(endMs) && endMs < todayMs;

          return (
            <div
              key={ml.id}
              className="ml-timeline-row"
              onClick={() => onSelectMainline?.(ml.id)}
              title={`${ml.title} (${pct}%)`}
            >
              <div className="ml-timeline-label">
                <span className={`ml-prio-tag prio-${ml.priority.toLowerCase()}`}>{ml.priority}</span>
                <span className="ml-timeline-title">{ml.title}</span>
                <span className="small muted num">{pct}%</span>
              </div>
              <div className="ml-timeline-track">
                <div className="ml-timeline-today" style={{ left: `${todayPct}%` }} title={t("Today")} />
                <div
                  className={`ml-timeline-bar cat-bg-${ml.color}${overdue ? " is-overdue" : ""}`}
                  style={{ left: `${left}%`, width: `${width}%` }}
                >
                  <div className="ml-timeline-fill" style={{ width: `${pct}%` }} />
                </div>
                {(ml.milestones ?? []).map((ms) => {
                  if (!ms.date) return null;
                  const tms = Date.parse(`${ms.date}T00:00:00Z`);
                  if (Number.isNaN(tms)) return null;
                  return (
                    <span
                      key={ms.id}
                      className={`ml-timeline-dot ms-${ms.status}`}
                      style={{ left: `${pctOf(tms)}%` }}
                      title={`${ms.date} · ${ms.title} (${ms.status})`}
                    />
                  );
                })}
              </div>
              <div className="ml-timeline-dates small muted num">
                {ml.target_date ? (
                  <span className={overdue ? "text-bad" : ""}>{ml.target_date}</span>
                ) : (
                  "—"
                )}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}

export function MainlineProgressDrawer({
  repo,
  ml,
  computedPct,
}: {
  repo: string;
  ml: Mainline;
  computedPct: number;
}) {
  const t = useT();
  const toast = useToast();
  const [openForm, setOpenForm] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [summary, setSummary] = useState("");
  const [status, setStatus] = useState<Mainline["status"]>(ml.status);
  const [startDate, setStartDate] = useState(ml.start_date ?? "");
  const [targetDate, setTargetDate] = useState(ml.target_date ?? "");
  const [progressOverride, setProgressOverride] = useState<string>(
    ml.progress_override != null ? String(ml.progress_override) : "",
  );
  const [milestones, setMilestones] = useState<MainlineMilestone[]>(ml.milestones ?? []);
  const [newMsTitle, setNewMsTitle] = useState("");
  const [newMsDate, setNewMsDate] = useState("");

  useEffect(() => {
    if (!openForm) {
      setStatus(ml.status);
      setStartDate(ml.start_date ?? "");
      setTargetDate(ml.target_date ?? "");
      setProgressOverride(ml.progress_override != null ? String(ml.progress_override) : "");
      setMilestones(ml.milestones ?? []);
    }
  }, [ml, openForm]);

  const updateProgress = useAct(
    (payload: Record<string, unknown>) =>
      api.post<{ applied: boolean; reason: string }>(
        `/api/repos/${repo}/mainlines/${encodeURIComponent(ml.id)}/progress`,
        payload,
      ),
    [["mainlines", repo]],
  );

  const updates = ml.progress_updates ?? [];
  const msList = ml.milestones ?? [];

  const handleSubmit = () => {
    const numPct = progressOverride.trim() === "" ? null : Math.max(0, Math.min(100, Number(progressOverride)));
    updateProgress.mutate(
      {
        summary: summary.trim(),
        status,
        start_date: startDate.trim(),
        target_date: targetDate.trim(),
        progress_override: Number.isNaN(numPct as number) ? null : numPct,
        clear_progress_override: progressOverride.trim() === "" && ml.progress_override != null,
        milestones,
        pr_numbers: extractPrNumbersFromText(summary),
      },
      {
        onSuccess: (res) => {
          setSummary("");
          setOpenForm(false);
          toast({
            title: res.applied ? t("Mainline progress & timeline updated") : t("Proposed for maintainer approval"),
            body: res.applied ? undefined : res.reason,
            icon: "check",
          });
        },
      },
    );
  };

  const addMilestone = () => {
    if (!newMsTitle.trim()) return;
    setMilestones((prev) => [
      ...prev,
      {
        id: makeLocalId("ms"),
        title: newMsTitle.trim(),
        date: newMsDate || null,
        status: "planned",
        note: "",
      },
    ]);
    setNewMsTitle("");
    setNewMsDate("");
  };

  return (
    <div className="ml-progress-drawer stack" style={{ gap: 8 }}>
      {/* Milestones & Latest Update Compact Bar */}
      <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        {msList.length > 0 && (
          <div className="row" style={{ gap: 5, flexWrap: "wrap" }}>
            {msList.map((ms) => (
              <span
                key={ms.id}
                className={`pill small ${ms.status === "done" ? "status-ok" : ms.status === "at_risk" ? "status-bad" : ""}`}
              >
                {ms.status === "done" ? "✓" : ms.status === "at_risk" ? "!" : "◆"} {ms.title}
                {ms.date ? ` (${ms.date.slice(5)})` : ""}
              </span>
            ))}
          </div>
        )}
        <button
          type="button"
          className="ghost sm right"
          onClick={() => setOpenForm((v) => !v)}
        >
          <Icon name="activity" size={12} />
          {openForm ? t("Close update") : t("Update progress & timeline")}
        </button>
      </div>

      {/* Latest progress updates feed */}
      {updates.length > 0 && (
        <div className="ml-updates-feed stack" style={{ gap: 4 }}>
          {(showHistory ? updates : updates.slice(0, 2)).map((u) => (
            <div key={u.id} className="ml-update-item small">
              <span className="muted num">{u.date}</span>
              {u.author && <Person login={u.author} />}
              <span className="tax-grow">{u.summary}</span>
              {u.pr_numbers?.map((n) => (
                <Link key={n} to={prPath(repo, n)} className="pill small">
                  #{n}
                </Link>
              ))}
            </div>
          ))}
          {updates.length > 2 && (
            <button
              type="button"
              className="ghost sm"
              style={{ alignSelf: "flex-start" }}
              onClick={() => setShowHistory((v) => !v)}
            >
              {showHistory ? t("Show less") : `${t("View all updates")} (${updates.length})`}
            </button>
          )}
        </div>
      )}

      {/* Inline Quick Update Form */}
      {openForm && (
        <div className="ml-quick-update-box stack" style={{ gap: 8 }}>
          <div className="ml-editor-grid">
            <label className="stack" style={{ gap: 3 }}>
              <span className="small muted">{t("Start date")}</span>
              <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
            </label>
            <label className="stack" style={{ gap: 3 }}>
              <span className="small muted">{t("Target date")}</span>
              <input type="date" value={targetDate} onChange={(e) => setTargetDate(e.target.value)} />
            </label>
            <label className="stack" style={{ gap: 3 }}>
              <span className="small muted">{t("Status")}</span>
              <select value={status} onChange={(e) => setStatus(e.target.value as Mainline["status"])}>
                <option value="active">{t("active")}</option>
                <option value="planning">{t("planning")}</option>
                <option value="paused">{t("paused")}</option>
                <option value="completed">{t("completed")}</option>
              </select>
            </label>
            <label className="stack" style={{ gap: 3 }}>
              <span className="small muted">{t("Progress %")} ({t("auto")}: {computedPct}%)</span>
              <input
                type="number"
                min={0}
                max={100}
                value={progressOverride}
                onChange={(e) => setProgressOverride(e.target.value)}
                placeholder={String(computedPct)}
              />
            </label>
          </div>

          <label className="stack" style={{ gap: 3 }}>
            <span className="small muted">{t("Log a progress update")}</span>
            <textarea
              rows={2}
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
              placeholder={t("Record key milestone progress, decisions, or blockers (mention #PR to link)…")}
            />
          </label>

          {/* Milestones editor */}
          <div className="stack" style={{ gap: 5 }}>
            <span className="small muted">{t("Milestones")}</span>
            {milestones.map((ms, idx) => (
              <div key={ms.id} className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                <input
                  className="tax-grow"
                  value={ms.title}
                  onChange={(e) =>
                    setMilestones((prev) =>
                      prev.map((m, i) => (i === idx ? { ...m, title: e.target.value } : m)),
                    )
                  }
                />
                <input
                  type="date"
                  value={ms.date ?? ""}
                  onChange={(e) =>
                    setMilestones((prev) =>
                      prev.map((m, i) => (i === idx ? { ...m, date: e.target.value || null } : m)),
                    )
                  }
                />
                <select
                  value={ms.status}
                  onChange={(e) =>
                    setMilestones((prev) =>
                      prev.map((m, i) =>
                        i === idx ? { ...m, status: e.target.value as MainlineMilestone["status"] } : m,
                      ),
                    )
                  }
                >
                  <option value="planned">{t("planned")}</option>
                  <option value="in_progress">{t("in_progress")}</option>
                  <option value="done">{t("done")}</option>
                  <option value="at_risk">{t("at_risk")}</option>
                </select>
                <button
                  type="button"
                  className="ghost sm"
                  onClick={() => setMilestones((prev) => prev.filter((_, i) => i !== idx))}
                >
                  <Icon name="x" size={12} />
                </button>
              </div>
            ))}
            <div className="row" style={{ gap: 6 }}>
              <input
                className="tax-grow"
                value={newMsTitle}
                onChange={(e) => setNewMsTitle(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && addMilestone()}
                placeholder={t("Add milestone checkpoint…")}
              />
              <input type="date" value={newMsDate} onChange={(e) => setNewMsDate(e.target.value)} />
              <button type="button" className="sm" onClick={addMilestone}>
                <Icon name="plus" size={12} />
                {t("Add")}
              </button>
            </div>
          </div>

          <div className="row" style={{ gap: 6 }}>
            <button type="button" className="primary sm" disabled={updateProgress.isPending} onClick={handleSubmit}>
              <Icon name="check" size={13} />
              {updateProgress.isPending ? t("Saving…") : t("Save update")}
            </button>
            <button type="button" className="ghost sm" onClick={() => setOpenForm(false)}>
              {t("Cancel")}
            </button>
          </div>
          <ErrorBox error={updateProgress.error} />
        </div>
      )}
    </div>
  );
}
