// Focused Roadmap Scrum Workspace:
//  1. ScrumPrTableTab  — Linear-style status-grouped PR progress table synced 1:1 with embedded
//                        Feishu Bitables, enriched with Auto-Maintainer priority, full AI summary,
//                        mainline alignment, internal/external tag, and live status alignment.
//  2. DailyScrumTab    — Executive AI standup brief + Today's-Delta workstream topic cards
//                        with safe section-targeted Feishu write-back.
//  3. MainlineTimelineStrip & MainlineProgressDrawer — Timeline & milestone updates for Tab 3.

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
  type ScrumAiDigest,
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
import { ErrorBox, prPath, useAct, When } from "./components";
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

function docStatusTone(status: string): "ok" | "accent" | "warn" | "bad" | "muted" {
  const s = status.toLowerCase();
  if (!s) return "muted";
  if (s.includes("merge") || s.includes("合并") || s.includes("done")) return "ok";
  if (s.includes("under review") || s.includes("正在")) return "accent";
  if (s.includes("pending") || s.includes("排队")) return "warn";
  if (s.includes("reject") || s.includes("block")) return "bad";
  return "muted";
}

function stageOrderRank(status: string): number {
  const s = status.toLowerCase();
  if (!s) return 80;
  if (s.includes("merge today") || s.includes("今日 merge") || s.includes("今日合入")) return 0;
  if (s.includes("under review") || s.includes("正在")) return 10;
  if (s.includes("pending") || s.includes("排队")) return 20;
  if (s.includes("未 ready") || s.includes("学生") || s.includes("draft")) return 30;
  if (s.includes("内部")) return 40;
  if (s.includes("reject") || s.includes("拒绝")) return 90;
  return 50;
}

function liveStatusDotTone(pr: ScrumFocusPr): "ok" | "warn" | "bad" | "accent" | "muted" {
  const st = (pr.state || "open").toLowerCase();
  if (st === "merged") return "ok";
  if (st === "closed") return "muted";
  if (pr.ci_state === "failed" || pr.merge_phase === "failed") return "bad";
  if (pr.armed || pr.status_label === "已批准") return "ok";
  if (pr.status_label === "待修改") return "warn";
  if (pr.status_label === "评审中" || pr.status_label === "待复审") return "accent";
  return "muted";
}

// ---- Shared Feishu Sync Hook -------------------------------------------------------------------

function useScrumFeishuSync(
  repo: string,
  data: ScrumBoardView | undefined,
  pushScope: { include_release?: boolean; include_pr?: boolean; include_day?: boolean } = {},
) {
  const includeRelease = pushScope.include_release ?? true;
  const includePr = pushScope.include_pr ?? true;
  const includeDay = pushScope.include_day ?? true;
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const [feishuDirty, setFeishuDirty] = useState(false);
  const [conflictInfo, setConflictInfo] = useState<ScrumPushResult | null>(null);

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
          include_release: includeRelease,
          include_pr: includePr,
          include_day: includeDay,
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

  const handleManualPush = (dateStr: string, force = false) => {
    if (autoTimer.current !== null) {
      window.clearTimeout(autoTimer.current);
      autoTimer.current = null;
    }
    pushFeishu.mutate(
      {
        source_id: data?.scrum_source?.id ?? null,
        date: dateStr,
        include_release: includeRelease,
        include_pr: includePr,
        include_day: includeDay,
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

  const handlePull = (dateStr: string, overwriteCurrentDate = false, onDone?: () => void) => {
    pullFeishu.mutate(
      {
        source_id: data?.scrum_source?.id ?? null,
        overwrite_date: overwriteCurrentDate ? dateStr : null,
      },
      {
        onSuccess: (res) => {
          setConflictInfo(null);
          setFeishuDirty(false);
          onDone?.();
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

  return {
    feishuDirty,
    setFeishuDirty,
    conflictInfo,
    setConflictInfo,
    saveSettings,
    pullFeishu,
    pushFeishu,
    scheduleAutoPush,
    handleManualPush,
    handlePull,
  };
}

function ConflictNotice({
  conflictInfo,
  onPull,
  onForce,
  onDismiss,
}: {
  conflictInfo: ScrumPushResult;
  onPull: () => void;
  onForce: () => void;
  onDismiss: () => void;
}) {
  const t = useT();
  return (
    <div className="scrum-conflict-banner">
      <Icon name="alert" size={15} />
      <div className="stack tax-grow" style={{ gap: 2 }}>
        <strong>{t("Feishu document was updated by someone else")}</strong>
        <span className="small muted">
          {t("Pull latest first to avoid overwriting teammates' edits, or force overwrite today's section.")}
          {conflictInfo.current_revision
            ? ` (rev ${conflictInfo.expected_revision ?? "?"} → ${conflictInfo.current_revision})`
            : ""}
        </span>
      </div>
      <button type="button" className="sm" onClick={onPull}>
        <Icon name="download" size={13} />
        {t("Pull latest & refresh")}
      </button>
      <button type="button" className="primary sm" onClick={onForce}>
        {t("Force overwrite section")}
      </button>
      <button type="button" className="ghost sm" onClick={onDismiss}>
        <Icon name="x" size={13} />
      </button>
    </div>
  );
}

// ---- Tab 1: Linear-Style Status-Grouped PR Progress Table --------------------------------------

export function ScrumPrTableTab({
  repo,
  mainlinesData,
  scrumQuery,
  selectedDate,
  onSwitchTab,
}: {
  repo: string;
  mainlinesData: RepoMainlinesView;
  scrumQuery: ReturnType<typeof useRepoScrum>;
  selectedDate: string;
  onSwitchTab: (tab: string) => void;
}) {
  const t = useT();
  const toast = useToast();
  const data = scrumQuery.data;
  const mainlines = mainlinesData.roadmap?.mainlines ?? [];
  const sync = useScrumFeishuSync(repo, data, {
    include_release: false,
    include_pr: true,
    include_day: false,
  });

  const [viewLayout, setViewLayout] = useState<"grouped" | "flat">("grouped");
  const [quickLens, setQuickLens] = useState<"all" | "drift" | "high_impact" | "attention">("all");
  const [originFilter, setOriginFilter] = useState<"all" | "internal" | "external">("all");
  const [mlFilter, setMlFilter] = useState<string>("all");
  const [sortMode, setSortMode] = useState<"priority" | "doc" | "alerts" | "mainline" | "age">("priority");
  const [prSearch, setPrSearch] = useState<string>("");
  const [openOnly, setOpenOnly] = useState<boolean>(false);
  const [showUnlisted, setShowUnlisted] = useState<boolean>(false);
  const [addPrNum, setAddPrNum] = useState<string>("");
  const [collapsedStages, setCollapsedStages] = useState<Record<string, boolean>>({});

  // Inline cell editors
  const [editingNotePr, setEditingNotePr] = useState<number | null>(null);
  const [noteDraft, setNoteDraft] = useState<string>("");
  const [editingPeoplePr, setEditingPeoplePr] = useState<number | null>(null);
  const [ownerDraft, setOwnerDraft] = useState<string>("");
  const [reviewerDraft, setReviewerDraft] = useState<string>("");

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

  const focusPrs = data?.focus_prs ?? [];
  const bitable = data?.embedded_bitable ?? null;
  const unlistedHighPrio = data?.unlisted_high_prio ?? [];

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

  const stats = useMemo(() => {
    let drift = 0;
    let alignable = 0;
    let removable = 0;
    let highImpact = 0;
    let attention = 0;
    let internal = 0;
    let external = 0;
    let dirty = 0;
    for (const p of focusPrs) {
      if (p.has_drift) drift += 1;
      if (p.suggested_action === "update_status") alignable += 1;
      if (p.suggested_action === "remove") removable += 1;
      if (p.tier === "P0" || p.mainline?.alignment === "critical_path") highImpact += 1;
      if (p.needs_attention) attention += 1;
      if (p.is_internal) internal += 1;
      else external += 1;
      if (p.dirty) dirty += 1;
    }
    return { drift, alignable, removable, highImpact, attention, internal, external, dirty };
  }, [focusPrs]);

  const filteredPrs = useMemo(() => {
    const q = prSearch.trim().toLowerCase();
    const matched = focusPrs.filter((p) => {
      if (openOnly && (p.state || "open").toLowerCase() !== "open") return false;
      if (originFilter === "internal" && !p.is_internal) return false;
      if (originFilter === "external" && p.is_internal) return false;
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
          p.title,
          p.summary ?? "",
          p.ai_summary ?? "",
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
        const sa = (a.has_drift ? 0 : 2) + (a.needs_attention ? 0 : 1);
        const sb = (b.has_drift ? 0 : 2) + (b.needs_attention ? 0 : 1);
        return sa - sb || tierRank(a.tier) - tierRank(b.tier) || b.age_hours - a.age_hours;
      }
      return b.age_hours - a.age_hours;
    });
  }, [focusPrs, openOnly, originFilter, quickLens, mlFilter, prSearch, sortMode]);

  // Linear-style status grouping ordered by release urgency
  const statusGroups = useMemo(() => {
    const map = new Map<string, ScrumFocusPr[]>();
    for (const pr of filteredPrs) {
      const key = (pr.doc_status ?? "").trim() || "";
      const list = map.get(key) ?? [];
      list.push(pr);
      map.set(key, list);
    }
    return Array.from(map.entries())
      .sort(([a], [b]) => stageOrderRank(a) - stageOrderRank(b) || a.localeCompare(b))
      .map(([status, items]) => ({
        key: status || "__none__",
        label: status || t("Uncategorized"),
        tone: docStatusTone(status),
        items,
        defaultCollapsed: status.toLowerCase().includes("reject"),
      }));
  }, [filteredPrs, t]);

  if (scrumQuery.isLoading && !data) {
    return (
      <div className="card">
        <Skeleton rows={8} />
      </div>
    );
  }
  if (scrumQuery.error) return <ErrorBox error={scrumQuery.error} />;
  if (!data) return null;

  const activeDate = selectedDate || data.selected_date;
  const hasUnsynced = sync.feishuDirty || stats.dirty > 0;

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
      onSuccess: () => sync.scheduleAutoPush(activeDate),
    });
  };

  const removeTrackedPr = (prNum: number) => {
    saveTrackedPrs.mutate(
      data.tracked_prs.filter((tp) => tp.number !== prNum),
      { onSuccess: () => sync.scheduleAutoPush(activeDate) },
    );
  };

  const handleAddTrackedPr = () => {
    const num = Number(addPrNum.replace(/^#/, "").trim());
    if (!num) return;
    if (data.tracked_prs.some((tp) => tp.number === num)) {
      setAddPrNum("");
      return;
    }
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
          sync.scheduleAutoPush(activeDate);
        },
      },
    );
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
          sync.scheduleAutoPush(activeDate);
        },
      },
    );
  };

  const renderTable = (rows: ScrumFocusPr[]) => (
    <div className="scrum-table-scroll">
      <table className="scrum-table">
        <thead>
          <tr>
            <th style={{ width: 136 }}>PR</th>
            <th className="scrum-col-summary">{t("Title, AI Summary & Mainline")}</th>
            <th style={{ width: 184 }}>{t("System / Table Status")}</th>
            <th style={{ width: 156 }}>{t("Owner / Reviewer")}</th>
            <th className="scrum-col-comments">{t("Progress Comments")}</th>
            {data.can_edit && <th style={{ width: 34 }} aria-label={t("Actions")} />}
          </tr>
        </thead>
        <tbody>
          {rows.map((pr) => (
            <ScrumPrRow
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
              onSaveNote={() => {
                setEditingNotePr(null);
                patchTrackedPr(pr.number, { note: noteDraft.trim() });
              }}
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
              onSavePeople={() => {
                setEditingPeoplePr(null);
                patchTrackedPr(pr.number, {
                  owner_text: ownerDraft.trim(),
                  reviewer_text: reviewerDraft.trim(),
                });
              }}
              onCancelPeople={() => setEditingPeoplePr(null)}
              onChangeStatus={(nextStatus) => patchTrackedPr(pr.number, { doc_status: nextStatus })}
              onRemove={() => removeTrackedPr(pr.number)}
            />
          ))}
        </tbody>
      </table>
    </div>
  );

  return (
    <div className="stack" style={{ gap: 14 }}>
      {/* Slim Top Workspace Bar */}
      <div className="scrum-top-bar">
        <div className="row" style={{ gap: 10, alignItems: "center", flexWrap: "wrap", minWidth: 0 }}>
          <div className="row" style={{ gap: 7, alignItems: "center" }}>
            <strong className="scrum-top-title">
              {bitable ? bitable.title : t("Scrum PR Table")}
            </strong>
            <span className="scrum-count-badge num">
              {filteredPrs.length}
              {filteredPrs.length !== focusPrs.length ? ` / ${focusPrs.length}` : ""}
            </span>
          </div>
          {data.scrum_source && (
            <span className="small muted row" style={{ gap: 6, alignItems: "center" }}>
              <a href={data.scrum_source.url} target="_blank" rel="noreferrer" className="muted">
                {data.scrum_source.title}
              </a>
              <span>·</span>
              {data.last_synced_at ? (
                <span>
                  {t("Last synced")} <When at={data.last_synced_at} />
                  {hasUnsynced ? ` · ${t("Unsynced local edits")}` : ""}
                </span>
              ) : (
                <span>{hasUnsynced ? t("Unsynced local edits") : t("Not written back yet")}</span>
              )}
            </span>
          )}
        </div>

        <div className="row" style={{ gap: 6, alignItems: "center", flexWrap: "wrap" }}>
          {data.can_edit && (
            <div className="scrum-pin-box">
              <input
                list={`scrum-open-prs-${repo}`}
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
                <Icon name="plus" size={12} />
                {t("Pin")}
              </button>
            </div>
          )}

          {data.scrum_source && data.feishu_app_configured ? (
            <>
              <button
                type="button"
                className="sm"
                disabled={sync.pullFeishu.isPending}
                onClick={() => sync.handlePull(activeDate, false)}
              >
                <Icon name="download" size={12} />
                {sync.pullFeishu.isPending ? t("Pulling…") : t("Pull Feishu")}
              </button>
              {data.can_edit && (
                <button
                  type="button"
                  className={`sm ${hasUnsynced ? "primary" : ""}`}
                  disabled={sync.pushFeishu.isPending}
                  onClick={() => sync.handleManualPush(activeDate, false)}
                >
                  <Icon name="upload" size={12} />
                  {sync.pushFeishu.isPending
                    ? t("Syncing…")
                    : hasUnsynced
                      ? t("Write back to Feishu *")
                      : t("Write back to Feishu")}
                </button>
              )}
              {data.can_edit && (
                <label className="scrum-auto-check" title={t("Auto write-back to Feishu (5s)")}>
                  <input
                    type="checkbox"
                    checked={data.auto_sync_feishu}
                    onChange={(e) => sync.saveSettings.mutate({ auto_sync_feishu: e.target.checked })}
                  />
                  <span>5s</span>
                </label>
              )}
            </>
          ) : (
            <button type="button" className="ghost sm" onClick={() => onSwitchTab("feishu")}>
              <Icon name="file" size={12} />
              {t("Connect Feishu Scrum doc")}
            </button>
          )}
        </div>
      </div>

      {sync.conflictInfo && (
        <ConflictNotice
          conflictInfo={sync.conflictInfo}
          onPull={() => sync.handlePull(activeDate, true)}
          onForce={() => sync.handleManualPush(activeDate, true)}
          onDismiss={() => sync.setConflictInfo(null)}
        />
      )}
      <ErrorBox error={saveTrackedPrs.error || alignTrackedStatuses.error || sync.pushFeishu.error || sync.pullFeishu.error} />

      {/* Single Calm Filter & Action Strip */}
      <div className="scrum-filter-bar">
        <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          <div className="scrum-seg" role="group">
            <button type="button" className={quickLens === "all" ? "on" : ""} onClick={() => setQuickLens("all")}>
              {t("All")} <span className="num">{focusPrs.length}</span>
            </button>
            <button
              type="button"
              className={quickLens === "drift" ? "on" : ""}
              onClick={() => setQuickLens(quickLens === "drift" ? "all" : "drift")}
            >
              ⚡ {t("Status drift")} <span className="num">{stats.drift}</span>
            </button>
            <button
              type="button"
              className={quickLens === "high_impact" ? "on" : ""}
              onClick={() => setQuickLens(quickLens === "high_impact" ? "all" : "high_impact")}
            >
              🔥 {t("P0 / Critical path")} <span className="num">{stats.highImpact}</span>
            </button>
            <button
              type="button"
              className={quickLens === "attention" ? "on" : ""}
              onClick={() => setQuickLens(quickLens === "attention" ? "all" : "attention")}
            >
              🚧 {t("Blockers & stale")} <span className="num">{stats.attention}</span>
            </button>
          </div>

          <div className="scrum-seg" role="group">
            <button type="button" className={originFilter === "all" ? "on" : ""} onClick={() => setOriginFilter("all")}>
              {t("All origins")}
            </button>
            <button
              type="button"
              className={originFilter === "internal" ? "on" : ""}
              onClick={() => setOriginFilter("internal")}
            >
              {t("Internal")} <span className="num">{stats.internal}</span>
            </button>
            <button
              type="button"
              className={originFilter === "external" ? "on" : ""}
              onClick={() => setOriginFilter("external")}
            >
              {t("External")} <span className="num">{stats.external}</span>
            </button>
          </div>
        </div>

        <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          {data.can_edit && stats.alignable > 0 && (
            <button
              type="button"
              className="scrum-action-pill tone-accent"
              disabled={alignTrackedStatuses.isPending}
              onClick={() =>
                alignTrackedStatuses.mutate(
                  { remove_closed: false },
                  {
                    onSuccess: (res) => {
                      if (res.updated > 0) {
                        const syncHint =
                          data.scrum_source && data.feishu_app_configured
                            ? data.auto_sync_feishu
                              ? t("Auto write-back to Feishu in 5s")
                              : t("Click 'Write back to Feishu' to sync to the Feishu table")
                            : undefined;
                        toast({
                          title: `${t("Table statuses aligned with system state")} (${res.updated})`,
                          body: syncHint,
                          icon: "check",
                        });
                        sync.scheduleAutoPush(activeDate);
                      } else {
                        toast({
                          title: t("All table statuses are already aligned"),
                          icon: "check",
                        });
                      }
                    },
                  },
                )
              }
            >
              <Icon name="sparkles" size={12} />
              <span>{t("Align table statuses")}</span>
              <strong className="num">{stats.alignable}</strong>
            </button>
          )}
          {data.can_edit && stats.removable > 0 && (
            <button
              type="button"
              className="scrum-action-pill tone-ok"
              disabled={alignTrackedStatuses.isPending}
              onClick={() =>
                alignTrackedStatuses.mutate(
                  { remove_closed: true },
                  {
                    onSuccess: (res) => {
                      if (res.removed > 0) {
                        const syncHint =
                          data.scrum_source && data.feishu_app_configured
                            ? data.auto_sync_feishu
                              ? t("Auto write-back to Feishu in 5s")
                              : t("Click 'Write back to Feishu' to sync to the Feishu table")
                            : undefined;
                        toast({
                          title: `${t("Merged/closed rows removed")} (${res.removed})`,
                          body: syncHint,
                          icon: "check",
                        });
                        sync.scheduleAutoPush(activeDate);
                      } else {
                        toast({
                          title: t("No merged or closed rows to remove"),
                          icon: "check",
                        });
                      }
                    },
                  },
                )
              }
            >
              <span>🧹 {t("Remove merged/closed")}</span>
              <strong className="num">{stats.removable}</strong>
            </button>
          )}
          {unlistedHighPrio.length > 0 && (
            <button
              type="button"
              className={`scrum-action-pill tone-warn${showUnlisted ? " is-open" : ""}`}
              onClick={() => setShowUnlisted((v) => !v)}
            >
              <span>💡 +{unlistedHighPrio.length} {t("unlisted high-priority PRs")}</span>
            </button>
          )}

          {mainlines.length > 0 && (
            <select
              className="scrum-select-sm"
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
            className="scrum-select-sm"
            value={sortMode}
            onChange={(e) => setSortMode(e.target.value as typeof sortMode)}
          >
            <option value="priority">{t("Sort: Priority")}</option>
            <option value="doc">{t("Feishu order")}</option>
            <option value="alerts">{t("Sort: Alerts first")}</option>
            <option value="mainline">{t("Sort: Mainline")}</option>
            <option value="age">{t("Sort: Oldest first")}</option>
          </select>
          <button
            type="button"
            className="ghost sm"
            onClick={() => setViewLayout(viewLayout === "grouped" ? "flat" : "grouped")}
            title={viewLayout === "grouped" ? t("Flat list") : t("Group by status")}
          >
            {viewLayout === "grouped" ? t("Group by status") : t("Flat list")}
          </button>
          <label className="scrum-auto-check">
            <input type="checkbox" checked={openOnly} onChange={(e) => setOpenOnly(e.target.checked)} />
            <span>{t("Open only")}</span>
          </label>
          <input
            type="search"
            className="scrum-search-sm"
            value={prSearch}
            onChange={(e) => setPrSearch(e.target.value)}
            placeholder={t("Search PR #, summary, owner, comments…")}
          />
        </div>
      </div>

      {/* Collapsible Unlisted High-Priority PRs Drawer */}
      {showUnlisted && unlistedHighPrio.length > 0 && (
        <div className="scrum-unlisted-drawer">
          <div className="small muted" style={{ marginBottom: 8 }}>
            {t("High-priority / critical-path Open PRs not yet in your Scrum table")}
          </div>
          <div className="stack" style={{ gap: 8 }}>
            {unlistedHighPrio.map((u) => (
              <div key={u.number} className="scrum-unlisted-row">
                <div className="stack tax-grow" style={{ gap: 3, minWidth: 0 }}>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                    <Link to={prPath(repo, u.number)} className="scrum-pr-num">
                      #{u.number}
                    </Link>
                    {u.tier && <span className={`pill tier tier-${u.tier.toLowerCase()}`}>{u.tier}</span>}
                    <span className={`scrum-origin-text ${u.is_internal ? "is-internal" : "is-external"}`}>
                      {u.is_internal ? t("Internal") : t("External")}
                    </span>
                    {u.reasons.map((r) => (
                      <span key={r} className="pill status-warn">{r}</span>
                    ))}
                    <Link to={prPath(repo, u.number)} className="scrum-pr-title">
                      {u.title}
                    </Link>
                  </div>
                  {u.ai_summary && <div className="scrum-ai-summary">{u.ai_summary}</div>}
                </div>
                {data.can_edit && (
                  <button type="button" className="sm" onClick={() => handleAddUnlistedPr(u)}>
                    <Icon name="plus" size={12} />
                    {t("Add to table")}
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Linear-Style Status-Grouped PR Tables (or Flat List) */}
      {filteredPrs.length === 0 ? (
        <div className="card small muted" style={{ padding: "24px 18px", textAlign: "center" }}>
          {t("No matching focus PRs yet. Pin any open PR above or align PRs to a mainline.")}
        </div>
      ) : viewLayout === "flat" ? (
        <div className="scrum-stage-card">{renderTable(filteredPrs)}</div>
      ) : (
        <div className="stack" style={{ gap: 14 }}>
          {statusGroups.map((grp) => {
            const isCollapsed =
              collapsedStages[grp.key] !== undefined
                ? collapsedStages[grp.key]
                : grp.defaultCollapsed;
            return (
              <section key={grp.key} className="scrum-stage-card">
                <div
                  className="scrum-stage-head"
                  onClick={() =>
                    setCollapsedStages((prev) => ({ ...prev, [grp.key]: !isCollapsed }))
                  }
                >
                  <Icon name={isCollapsed ? "chevronRight" : "chevronDown"} size={14} />
                  <span className={`scrum-stage-dot tone-${grp.tone}`} />
                  <strong className="scrum-stage-name">{grp.label}</strong>
                  <span className="scrum-count-badge num">{grp.items.length}</span>
                </div>
                {!isCollapsed && renderTable(grp.items)}
              </section>
            );
          })}
        </div>
      )}
    </div>
  );
}

function ScrumPrRow({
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
  const currentStatus = (pr.doc_status ?? "").trim();
  const opts =
    currentStatus && !statusOptions.includes(currentStatus)
      ? [currentStatus, ...statusOptions]
      : statusOptions;

  const headline =
    pr.title && pr.title !== `PR #${pr.number}`
      ? pr.title
      : (pr.summary ?? "").trim() || pr.title;
  const aiSummary = (pr.ai_summary ?? "").trim();
  const docSummary = (pr.summary ?? "").trim();
  const bodySummary =
    aiSummary || (docSummary && docSummary !== headline ? docSummary : "");

  const ownerDisplay = (pr.owner_text ?? "").trim() || pr.author;
  const reviewerDisplay =
    (pr.reviewer_text ?? "").trim() || pr.assignees.map((a) => a.login).join(", ");
  const liveTone = liveStatusDotTone(pr);
  const diffTooltip =
    pr.additions || pr.deletions
      ? `+${pr.additions ?? 0} / -${pr.deletions ?? 0}${pr.files_count ? ` · ${pr.files_count} files` : ""}`
      : undefined;
  // Show only high-signal blocker/risk alerts in Col 1 (status drift is already actionable in Col 3)
  const riskAlerts = (pr.alerts ?? []).filter(
    (a) => a.tone === "bad" || a.code === "stale",
  );

  const isOpenPr = (pr.state || "open").toLowerCase() === "open";
  return (
    <tr
      className={`scrum-row${pr.dirty ? " is-dirty" : ""}${!isOpenPr ? " is-closed" : ""}`}
    >
      {/* Col 1: PR # + Native Tier + Quiet Meta */}
      <td>
        <div className="stack" style={{ gap: 5 }}>
          <div className="row" style={{ gap: 6, alignItems: "center", flexWrap: "nowrap" }}>
            <Link to={prPath(repo, pr.number)} className="scrum-pr-num">
              #{pr.number}
            </Link>
            {pr.tier ? (
              <span
                className={`pill tier tier-${pr.tier.toLowerCase()} scrum-tier-sm`}
                title={
                  pr.priority_score !== null && pr.priority_score !== undefined
                    ? `Score ${pr.priority_score}`
                    : undefined
                }
              >
                {pr.tier}
              </span>
            ) : null}
            {pr.dirty && <span className="scrum-dirty-dot" title={t("Pending Feishu sync")} />}
          </div>

          <div className="scrum-pr-meta">
            <span className={`scrum-origin-text ${pr.is_internal ? "is-internal" : "is-external"}`}>
              {pr.is_internal ? t("Internal") : t("External")}
            </span>
            {pr.age_hours > 0 && <span className="num">· {fmtAge(pr.age_hours)}</span>}
            {pr.size_bucket && (
              <span className="num" title={diffTooltip}>
                · {pr.size_bucket}
              </span>
            )}
          </div>

          {riskAlerts.length > 0 && (
            <div className="row" style={{ gap: 4, flexWrap: "wrap" }}>
              {riskAlerts.slice(0, 2).map((al) => (
                <span key={al.code} className={`scrum-risk-tag tone-${al.tone}`}>
                  {al.label}
                </span>
              ))}
            </div>
          )}
        </div>
      </td>

      {/* Col 2: Clean Title + Full AI Summary + Calm Mainline Line */}
      <td>
        <div className="stack" style={{ gap: 6 }}>
          <Link to={prPath(repo, pr.number)} className="scrum-pr-title">
            {headline}
          </Link>

          {bodySummary && <div className="scrum-ai-summary">{bodySummary}</div>}

          {pr.mainline && (
            <div className="scrum-ml-line">
              <span className={`cat-dot cat-dot-${pr.mainline.mainline_color}`} />
              <span className="scrum-ml-name">{pr.mainline.mainline_title}</span>
              {pr.mainline.alignment === "critical_path" && (
                <span className="scrum-align-crit">★ {t("Critical path")}</span>
              )}
              {pr.mainline.deliverable_title && (
                <span className="muted">· {pr.mainline.deliverable_title}</span>
              )}
            </div>
          )}
        </div>
      </td>

      {/* Col 3: Feishu Table Status + Calm Live System Status + Inline Align */}
      <td>
        <div className="stack" style={{ gap: 6 }}>
          {canEdit && opts.length > 0 ? (
            <select
              className={`scrum-status-select tone-${docStatusTone(currentStatus)}`}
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
            <span className={`scrum-status-readonly tone-${docStatusTone(currentStatus)}`}>
              {currentStatus}
            </span>
          ) : (
            <span className="small muted">—</span>
          )}

          <div className="scrum-live-line">
            <span className={`scrum-stage-dot tone-${liveTone}`} />
            <span className="muted">{t("System")}:</span>
            <span className={`scrum-live-val tone-${liveTone}`}>{pr.status_label}</span>
          </div>

          {canEdit && pr.suggested_action === "update_status" && pr.suggested_doc_status && (
            <button
              type="button"
              className="scrum-inline-align"
              onClick={() => onChangeStatus(pr.suggested_doc_status!)}
              title={pr.suggested_reason || undefined}
            >
              ↳ {t("Align to")} {pr.suggested_doc_status}
            </button>
          )}
          {canEdit && pr.suggested_action === "remove" && (
            <button
              type="button"
              className="scrum-inline-align is-remove"
              onClick={onRemove}
              title={pr.suggested_reason || undefined}
            >
              ↳ {pr.suggested_reason || t("Remove row")} · {t("Remove row")}
            </button>
          )}
        </div>
      </td>

      {/* Col 4: Owner / Reviewer */}
      <td>
        {isEditingPeople ? (
          <div className="stack" style={{ gap: 5 }}>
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
            <div className="scrum-person-row">
              <span className="scrum-person-label">{t("Owner label")}</span>
              <span className="scrum-person-val">{ownerDisplay || "—"}</span>
            </div>
            <div className="scrum-person-row">
              <span className="scrum-person-label">{t("Reviewer label")}</span>
              <span
                className={`scrum-person-val${reviewerDisplay ? "" : isOpenPr ? " is-unassigned" : " muted"}`}
              >
                {reviewerDisplay || (isOpenPr ? t("Unassigned") : "—")}
              </span>
            </div>
          </div>
        )}
      </td>

      {/* Col 5: Progress Comments */}
      <td>
        {isEditingNote ? (
          <div className="stack" style={{ gap: 6 }}>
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

      {canEdit && (
        <td className="scrum-td-remove">
          <button
            type="button"
            className="ghost sm row-action"
            onClick={onRemove}
            title={t("Remove row")}
          >
            <Icon name="x" size={13} />
          </button>
        </td>
      )}
    </tr>
  );
}

// ---- Tab 2: Daily Scrum Progress & AI Standup Brief --------------------------------------------

export function DailyScrumTab({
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
  const data = scrumQuery.data;
  const mainlines = mainlinesData.roadmap?.mainlines ?? [];
  const sync = useScrumFeishuSync(repo, data);

  const [dayDraft, setDayDraft] = useState<ScrumDay | null>(null);
  const [editingRelease, setEditingRelease] = useState(false);
  const [relForm, setRelForm] = useState<ReleaseInfo>({
    version: "",
    theme: "",
    release_manager: "",
    code_freeze_date: null,
    release_date: null,
    milestones: [],
  });
  const [relMsText, setRelMsText] = useState("");

  // Daily progress view state
  const [scrumLens, setScrumLens] = useState<"auto" | "new" | "blockers" | "todos" | "all">("auto");
  const [ownerFilter, setOwnerFilter] = useState<string>("all");
  const [scrumSearch, setScrumSearch] = useState<string>("");
  const [showAddForm, setShowAddForm] = useState(false);
  const [newMainlineId, setNewMainlineId] = useState<string>("");
  const [newSubtopic, setNewSubtopic] = useState<string>("");
  const [newKind, setNewKind] = useState<ScrumEntryKind>("progress");
  const [newText, setNewText] = useState<string>("");
  const [newOwner, setNewOwner] = useState<string>("");
  const [editingEntryId, setEditingEntryId] = useState<string | null>(null);
  const [editEntryDraft, setEditEntryDraft] = useState<ScrumEntry | null>(null);
  const [topicExpanded, setTopicExpanded] = useState<Record<string, boolean>>({});
  const [topicFullHistory, setTopicFullHistory] = useState<Record<string, boolean>>({});
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});

  const lastServerStamp = useRef<string>("");
  useEffect(() => {
    if (!data?.day) return;
    const stamp = `${data.selected_date}:${data.day.updated_at ?? ""}:${data.day.entries.length}`;
    if (stamp !== lastServerStamp.current) {
      lastServerStamp.current = stamp;
      setDayDraft(data.day);
    }
  }, [data?.day, data?.selected_date]);

  useEffect(() => {
    if (!editingRelease && data?.release) {
      setRelForm(data.release);
      setRelMsText((data.release.milestones ?? []).join("\n"));
    }
  }, [data?.release, editingRelease]);

  const saveDay = useAct(
    (payload: { date: string; summary: string; entries: ScrumEntry[] }) =>
      api.put<{ ok: boolean; day: ScrumDay }>(
        `/api/repos/${repo}/scrum/day/${encodeURIComponent(payload.date)}`,
        { summary: payload.summary, entries: payload.entries },
      ),
    [["scrum", repo]],
  );

  const saveRelease = useAct(
    (release: ReleaseInfo) =>
      api.put<{ ok: boolean; release: ReleaseInfo }>(`/api/repos/${repo}/scrum/release`, { release }),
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

  const generateAiDigest = useAct(
    (payload: { date: string; force: boolean }) =>
      api.post<{ ok: boolean; cached: boolean; digest: ScrumAiDigest }>(
        `/api/repos/${repo}/scrum/day/${encodeURIComponent(payload.date)}/ai-digest`,
        { force: payload.force },
      ),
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

  const activeDay: ScrumDay | null = dayDraft ?? data?.day ?? null;
  const dayEntries = activeDay?.entries ?? [];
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
  const effectiveLens: "new" | "blockers" | "todos" | "all" =
    scrumLens === "auto" ? (hasPrevDayDiff ? "new" : "all") : scrumLens;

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

  const ownerOptions = useMemo(() => {
    const counts = new Map<string, number>();
    for (const g of groupedScrum) {
      for (const tc of g.topics) {
        for (const o of tc.owners) counts.set(o, (counts.get(o) ?? 0) + 1);
      }
    }
    return Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [groupedScrum]);

  const visibleGroups = useMemo(() => {
    const q = scrumSearch.trim().toLowerCase();
    return groupedScrum
      .map((g) => {
        const topics = g.topics
          .map((tc) => {
            if (ownerFilter !== "all" && !tc.owners.includes(ownerFilter)) return null;
            const showFull = !!topicFullHistory[tc.key];
            let shownEntries = tc.entries;
            if (effectiveLens === "new" && !showFull) {
              shownEntries = tc.entries.filter((e) => newEntryIdSet.has(e.id));
              if (shownEntries.length === 0 && tc.headerEntry && newEntryIdSet.has(tc.headerEntry.id)) {
                shownEntries = [tc.headerEntry];
              }
            } else if (effectiveLens === "blockers" && !showFull) {
              shownEntries = tc.entries.filter((e) => e.kind === "blocker");
              if (shownEntries.length === 0 && tc.headerEntry?.kind === "blocker") {
                shownEntries = [tc.headerEntry];
              }
            } else if (effectiveLens === "todos" && !showFull) {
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
  }, [groupedScrum, effectiveLens, ownerFilter, scrumSearch, newEntryIdSet, topicFullHistory]);

  const totalTopics = useMemo(
    () => groupedScrum.reduce((a, g) => a + g.topics.length, 0),
    [groupedScrum],
  );

  if (scrumQuery.isLoading && !data) {
    return (
      <div className="card">
        <Skeleton rows={8} />
      </div>
    );
  }
  if (scrumQuery.error) return <ErrorBox error={scrumQuery.error} />;
  if (!data || !activeDay) return null;

  const activeDate = selectedDate || data.selected_date;
  const todoTotal = dayEntries.filter((e) => e.kind === "todo").length;
  const todoDone = dayEntries.filter((e) => e.kind === "todo" && e.done).length;
  const blockerCount = dayEntries.filter((e) => e.kind === "blocker").length;
  const relDays = daysUntil(data.release.release_date);
  const digest = data.ai_digest ?? null;

  const persistDay = (next: ScrumDay, toastMsg?: string) => {
    setDayDraft(next);
    saveDay.mutate(
      { date: next.date, summary: next.summary, entries: next.entries },
      {
        onSuccess: (res) => {
          lastServerStamp.current = `${res.day.date}:${res.day.updated_at ?? ""}:${res.day.entries.length}`;
          setDayDraft(res.day);
          if (toastMsg) toast({ title: toastMsg, icon: "check" });
          sync.scheduleAutoPush(next.date);
        },
      },
    );
  };

  const handleSaveRelease = () => {
    const clean: ReleaseInfo = {
      version: relForm.version.trim(),
      theme: relForm.theme.trim(),
      release_manager: relForm.release_manager.trim().replace(/^@/, ""),
      code_freeze_date: relForm.code_freeze_date?.trim() || null,
      release_date: relForm.release_date?.trim() || null,
      milestones: relMsText
        .split("\n")
        .map((s) => s.trim())
        .filter(Boolean)
        .slice(0, 12),
    };
    saveRelease.mutate(clean, {
      onSuccess: () => {
        setEditingRelease(false);
        toast({ title: t("Release info saved"), icon: "check" });
        sync.scheduleAutoPush(activeDate);
      },
    });
  };

  const handleAddEntry = () => {
    const txt = newText.trim();
    if (!txt) return;
    const ml = mainlines.find((m) => m.id === newMainlineId);
    const entry: ScrumEntry = {
      id: makeLocalId("sc"),
      mainline_id: ml ? ml.id : null,
      mainline_title: ml ? ml.title : "",
      subtopic: newSubtopic.trim(),
      text: txt,
      kind: newKind,
      done: false,
      owners: newOwner.trim() ? [newOwner.trim().replace(/^@/, "")] : [],
      pr_numbers: extractPrNumbersFromText(txt),
    };
    setNewText("");
    setNewSubtopic("");
    persistDay({ ...activeDay, entries: [...activeDay.entries, entry] }, t("Scrum entry added"));
  };

  const commitEditEntry = () => {
    if (!editEntryDraft || !editEntryDraft.text.trim()) return;
    const ml = mainlines.find((m) => m.id === editEntryDraft.mainline_id);
    const clean: ScrumEntry = {
      ...editEntryDraft,
      mainline_title: ml ? ml.title : editEntryDraft.mainline_title,
      text: editEntryDraft.text.trim(),
      subtopic: editEntryDraft.subtopic.trim(),
      pr_numbers: Array.from(
        new Set([...editEntryDraft.pr_numbers, ...extractPrNumbersFromText(editEntryDraft.text)]),
      ),
    };
    setEditingEntryId(null);
    setEditEntryDraft(null);
    persistDay(
      { ...activeDay, entries: activeDay.entries.map((e) => (e.id === clean.id ? clean : e)) },
      t("Entry updated"),
    );
  };

  return (
    <div className="stack" style={{ gap: 16 }}>
      {/* Single Compact Header: Date Picker + Release Meta + Feishu Sync */}
      <div className="scrum-top-bar">
        <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          <input
            type="date"
            className="scrum-date-sm"
            value={activeDate}
            onChange={(e) => e.target.value && onSelectDate(e.target.value)}
          />
          <div className="scrum-seg" role="group">
            {data.available_dates.slice(0, 6).map((d) => (
              <button
                key={d}
                type="button"
                className={d === activeDate ? "on" : ""}
                onClick={() => onSelectDate(d)}
              >
                {d === data.today ? `${t("Today")} ${d.slice(5)}` : d.slice(5)}
              </button>
            ))}
          </div>
          {(data.release.version || data.release.release_manager || data.release.release_date) && (
            <span className="small muted row" style={{ gap: 6, marginLeft: 4 }}>
              {data.release.version && <span className="pill status-ok">{data.release.version}</span>}
              {data.release.release_manager && <span>RM @{data.release.release_manager}</span>}
              {data.release.release_date && (
                <span>
                  {data.release.release_date}
                  {relDays !== null && ` (${relDays >= 0 ? `T-${relDays}d` : `${Math.abs(relDays)}d`})`}
                </span>
              )}
            </span>
          )}
          {data.can_edit && (
            <button
              type="button"
              className="ghost sm"
              onClick={() => setEditingRelease((v) => !v)}
              title={t("Edit release")}
            >
              <Icon name="pencil" size={12} />
            </button>
          )}
        </div>

        <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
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
                    if (res.added > 0) sync.scheduleAutoPush(activeDate);
                  },
                })
              }
            >
              <Icon name="sparkles" size={12} />
              {generateDraft.isPending ? t("Generating…") : t("Generate draft")}
            </button>
          )}
          {data.scrum_source && data.feishu_app_configured ? (
            <>
              <button
                type="button"
                className="sm"
                disabled={sync.pullFeishu.isPending}
                onClick={() =>
                  sync.handlePull(activeDate, false, () => {
                    lastServerStamp.current = "";
                  })
                }
              >
                <Icon name="download" size={12} />
                {sync.pullFeishu.isPending ? t("Pulling…") : t("Pull Feishu")}
              </button>
              {data.can_edit && (
                <button
                  type="button"
                  className={`sm ${sync.feishuDirty ? "primary" : ""}`}
                  disabled={sync.pushFeishu.isPending}
                  onClick={() => sync.handleManualPush(activeDate, false)}
                >
                  <Icon name="upload" size={12} />
                  {sync.pushFeishu.isPending
                    ? t("Syncing…")
                    : sync.feishuDirty
                      ? t("Write back to Feishu *")
                      : t("Write back to Feishu")}
                </button>
              )}
            </>
          ) : (
            <button type="button" className="ghost sm" onClick={() => onSwitchTab("feishu")}>
              <Icon name="file" size={12} />
              {t("Connect Feishu Scrum doc")}
            </button>
          )}
        </div>
      </div>

      {/* Inline Release Editor (only when editing) */}
      {editingRelease && (
        <section className="card stack" style={{ gap: 10 }}>
          <div className="row" style={{ justifyContent: "space-between" }}>
            <strong>{t("Edit Release & Milestones")}</strong>
            <div className="row" style={{ gap: 6 }}>
              <button type="button" className="primary sm" disabled={saveRelease.isPending} onClick={handleSaveRelease}>
                {saveRelease.isPending ? t("Saving…") : t("Save")}
              </button>
              <button type="button" className="ghost sm" onClick={() => setEditingRelease(false)}>
                {t("Cancel")}
              </button>
            </div>
          </div>
          <div className="ml-editor-grid">
            <label className="field">
              <span>{t("Version")}</span>
              <input value={relForm.version} onChange={(e) => setRelForm({ ...relForm, version: e.target.value })} placeholder="v0.5" />
            </label>
            <label className="field">
              <span>{t("Release Manager")}</span>
              <input value={relForm.release_manager} onChange={(e) => setRelForm({ ...relForm, release_manager: e.target.value })} />
            </label>
            <label className="field">
              <span>{t("Code Freeze")}</span>
              <input type="date" value={relForm.code_freeze_date ?? ""} onChange={(e) => setRelForm({ ...relForm, code_freeze_date: e.target.value || null })} />
            </label>
            <label className="field">
              <span>{t("Release Date")}</span>
              <input type="date" value={relForm.release_date ?? ""} onChange={(e) => setRelForm({ ...relForm, release_date: e.target.value || null })} />
            </label>
          </div>
          <label className="field">
            <span>{t("Release Theme")}</span>
            <input value={relForm.theme} onChange={(e) => setRelForm({ ...relForm, theme: e.target.value })} />
          </label>
          <label className="field">
            <span>{t("Key Milestones (one per line)")}</span>
            <textarea rows={2} value={relMsText} onChange={(e) => setRelMsText(e.target.value)} />
          </label>
        </section>
      )}

      {sync.conflictInfo && (
        <ConflictNotice
          conflictInfo={sync.conflictInfo}
          onPull={() =>
            sync.handlePull(activeDate, true, () => {
              lastServerStamp.current = "";
            })
          }
          onForce={() => sync.handleManualPush(activeDate, true)}
          onDismiss={() => sync.setConflictInfo(null)}
        />
      )}
      <ErrorBox error={saveDay.error || generateDraft.error || generateAiDigest.error || sync.pushFeishu.error || sync.pullFeishu.error} />

      {/* Card 1: Executive AI Standup Brief */}
      <section className="card scrum-brief-card">
        <div className="scrum-brief-head">
          <div className="row" style={{ gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <span className="scrum-brief-badge">
              <Icon name="sparkles" size={13} />
              {t("AI Standup Brief")}
            </span>
            <span className="small muted">
              {activeDate}
              {dayDiff?.prev_date ? ` (${t("vs")} ${dayDiff.prev_date.slice(5)})` : ""}
              {digest?.stale ? ` · ${t("Digest outdated")}` : ""}
            </span>
          </div>
          <button
            type="button"
            className={`sm ${digest ? "" : "agent"}`}
            disabled={generateAiDigest.isPending || dayEntries.length === 0}
            onClick={() =>
              generateAiDigest.mutate(
                { date: activeDate, force: !!digest },
                {
                  onSuccess: () => toast({ title: t("AI Standup Brief"), icon: "sparkles" }),
                },
              )
            }
          >
            <Icon name="sparkles" size={12} />
            {generateAiDigest.isPending
              ? t("Generating AI Brief…")
              : digest
                ? t("Regenerate AI Brief")
                : t("Generate AI Brief")}
          </button>
        </div>

        {digest ? (
          <div className="stack" style={{ gap: 14 }}>
            {digest.headline && <p className="scrum-brief-headline">{digest.headline}</p>}
            <div className="scrum-brief-grid">
              <div className="stack" style={{ gap: 8 }}>
                <div className="scrum-brief-col-title">{t("Key Progress")}</div>
                {digest.highlights.map((item, idx) => (
                  <div key={idx} className="scrum-brief-item">
                    <span className="scrum-brief-bullet is-ok" />
                    <div className="stack tax-grow" style={{ gap: 3, minWidth: 0 }}>
                      <div className="scrum-brief-text">
                        {item.topic && <strong style={{ marginRight: 6 }}>{item.topic}</strong>}
                        <span>{item.summary}</span>
                      </div>
                      <div className="row small muted" style={{ gap: 6 }}>
                        {item.mainline && <span>{item.mainline}</span>}
                        {item.owner && <span>@{item.owner.replace(/^@/, "")}</span>}
                        {item.pr_numbers.map((n) => (
                          <Link key={n} to={prPath(repo, n)} className="scrum-pr-num">
                            #{n}
                          </Link>
                        ))}
                      </div>
                    </div>
                  </div>
                ))}
              </div>

              {(digest.blockers.length > 0 || digest.decisions.length > 0) && (
                <div className="stack" style={{ gap: 12 }}>
                  {digest.blockers.length > 0 && (
                    <div className="stack" style={{ gap: 8 }}>
                      <div className="scrum-brief-col-title is-bad">{t("Risks & Blockers")}</div>
                      {digest.blockers.map((item, idx) => (
                        <div key={idx} className="scrum-brief-item">
                          <span className="scrum-brief-bullet is-bad" />
                          <div className="stack tax-grow" style={{ gap: 3, minWidth: 0 }}>
                            <div className="scrum-brief-text">
                              {item.topic && <strong style={{ marginRight: 6 }}>{item.topic}</strong>}
                              <span>{item.summary}</span>
                            </div>
                            <div className="row small muted" style={{ gap: 6 }}>
                              {item.owner && <span>@{item.owner.replace(/^@/, "")}</span>}
                              {item.pr_numbers.map((n) => (
                                <Link key={n} to={prPath(repo, n)} className="scrum-pr-num">
                                  #{n}
                                </Link>
                              ))}
                            </div>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                  {digest.decisions.length > 0 && (
                    <div className="stack" style={{ gap: 6 }}>
                      <div className="scrum-brief-col-title is-warn">{t("Decisions & Follow-ups")}</div>
                      {digest.decisions.map((d, idx) => (
                        <div key={idx} className="scrum-brief-item">
                          <span className="scrum-brief-bullet is-warn" />
                          <div className="scrum-brief-text">{d}</div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        ) : (
          <div className="scrum-brief-empty">
            <div className="scrum-kpi-row">
              {dayDiff?.prev_date && (
                <span>
                  <strong className="num">{dayDiff.new_count}</strong> {t("New today")}
                </span>
              )}
              <span>
                <strong className="num">{blockerCount}</strong> {t("Blockers")}
              </span>
              <span>
                <strong className="num">{todoTotal - todoDone}/{todoTotal}</strong> {t("Open TODOs")}
              </span>
              <span>
                <strong className="num">{totalTopics}</strong> {t("workstreams")}
              </span>
            </div>
            <span className="small muted">
              {t("Click Generate AI Brief to distill today's updates into a 30-second standup summary.")}
            </span>
          </div>
        )}
      </section>

      {/* Single Calm Filter Bar for Daily Progress Cards */}
      <div className="scrum-filter-bar">
        <div className="scrum-seg" role="group">
          {dayDiff?.prev_date && (
            <button
              type="button"
              className={effectiveLens === "new" ? "on" : ""}
              onClick={() => setScrumLens("new")}
            >
              ✨ {t("New today")} <span className="num">{dayDiff.new_count}</span>
            </button>
          )}
          <button
            type="button"
            className={effectiveLens === "blockers" ? "on" : ""}
            onClick={() => setScrumLens(effectiveLens === "blockers" ? "all" : "blockers")}
          >
            🔴 {t("Blockers")} <span className="num">{blockerCount}</span>
          </button>
          <button
            type="button"
            className={effectiveLens === "todos" ? "on" : ""}
            onClick={() => setScrumLens(effectiveLens === "todos" ? "all" : "todos")}
          >
            ☑ {t("Open TODOs")} <span className="num">{todoTotal - todoDone}</span>
          </button>
          <button
            type="button"
            className={effectiveLens === "all" ? "on" : ""}
            onClick={() => setScrumLens("all")}
          >
            {t("All records")} <span className="num">{dayEntries.length}</span>
          </button>
        </div>

        <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          {ownerOptions.length > 0 && (
            <select
              className="scrum-select-sm"
              value={ownerFilter}
              onChange={(e) => setOwnerFilter(e.target.value)}
            >
              <option value="all">{t("All members")}</option>
              {ownerOptions.map(([lg, cnt]) => (
                <option key={lg} value={lg}>
                  @{lg} ({cnt})
                </option>
              ))}
            </select>
          )}
          <input
            type="search"
            className="scrum-search-sm"
            value={scrumSearch}
            onChange={(e) => setScrumSearch(e.target.value)}
            placeholder={t("Search Scrum progress…")}
          />
          {effectiveLens === "all" && totalTopics > 0 && (
            <button
              type="button"
              className="ghost sm"
              onClick={() => {
                const anyOpen = visibleGroups.some((g) => g.topics.some((tc) => !!topicExpanded[tc.key]));
                const next: Record<string, boolean> = {};
                for (const g of visibleGroups) for (const tc of g.topics) next[tc.key] = !anyOpen;
                setTopicExpanded(next);
              }}
            >
              {visibleGroups.some((g) => g.topics.some((tc) => !!topicExpanded[tc.key]))
                ? t("Collapse all")
                : t("Expand all")}
            </button>
          )}
          {data.can_edit && (
            <button
              type="button"
              className={`sm ${showAddForm ? "" : "primary"}`}
              onClick={() => setShowAddForm((v) => !v)}
            >
              <Icon name={showAddForm ? "x" : "plus"} size={12} />
              {showAddForm ? t("Cancel") : t("Add progress")}
            </button>
          )}
        </div>
      </div>

      {/* On-demand Add Entry Bar */}
      {data.can_edit && showAddForm && (
        <div className="card scrum-add-bar">
          <select value={newMainlineId} onChange={(e) => setNewMainlineId(e.target.value)} style={{ maxWidth: 210 }}>
            <option value="">{t("General / no mainline")}</option>
            {mainlines.map((m) => (
              <option key={m.id} value={m.id}>
                [{m.priority}] {m.title}
              </option>
            ))}
          </select>
          <select value={newKind} onChange={(e) => setNewKind(e.target.value as ScrumEntryKind)} style={{ width: 96 }}>
            <option value="progress">{t("Progress")}</option>
            <option value="todo">TODO</option>
            <option value="blocker">{t("Blocker")}</option>
            <option value="milestone">{t("Milestone")}</option>
          </select>
          <input value={newSubtopic} onChange={(e) => setNewSubtopic(e.target.value)} placeholder={t("Subtopic (optional)")} style={{ width: 150 }} />
          <input
            className="tax-grow"
            value={newText}
            onChange={(e) => setNewText(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && handleAddEntry()}
            placeholder={t("Write today's progress, metrics, or TODO (type #1234 to auto-link PR)…")}
          />
          <input list={`scrum-members-${repo}`} value={newOwner} onChange={(e) => setNewOwner(e.target.value)} placeholder="@owner" style={{ width: 120 }} />
          <datalist id={`scrum-members-${repo}`}>
            {data.members.map((m) => (
              <option key={m.login} value={m.login}>
                {m.name ? `${m.login} (${m.name})` : m.login}
              </option>
            ))}
          </datalist>
          <button type="button" className="primary sm" disabled={!newText.trim() || saveDay.isPending} onClick={handleAddEntry}>
            <Icon name="plus" size={12} />
            {t("Add")}
          </button>
        </div>
      )}

      {/* Clean Mainline Sections -> Elevated Workstream Topic Cards */}
      {visibleGroups.length === 0 ? (
        <div className="card small muted" style={{ padding: "24px 18px", textAlign: "center" }}>
          {effectiveLens === "new" && dayEntries.length > 0
            ? t("No new updates compared to previous Scrum. Switch to All records to browse full history.")
            : t("No Scrum updates for this date yet. Add an entry above, click Generate draft, or Pull from Feishu.")}
        </div>
      ) : (
        <div className="stack" style={{ gap: 20 }}>
          {visibleGroups.map((grp) => {
            const grpClosed = !!collapsedGroups[grp.key];
            const grpNew = grp.topics.reduce((a, tc) => a + tc.newCount, 0);
            const grpBlockers = grp.topics.reduce((a, tc) => a + tc.blockerCount, 0);
            return (
              <section key={grp.key} className="stack" style={{ gap: 10 }}>
                <div
                  className="scrum-ml-section-head"
                  onClick={() => setCollapsedGroups((prev) => ({ ...prev, [grp.key]: !grpClosed }))}
                >
                  <Icon name={grpClosed ? "chevronRight" : "chevronDown"} size={14} />
                  {grp.ml && <span className={`cat-dot cat-dot-${grp.ml.color}`} />}
                  <h2 className="scrum-ml-section-title">{grp.title}</h2>
                  {grpNew > 0 && dayDiff?.prev_date && (
                    <span className="pill status-ok">+{grpNew}</span>
                  )}
                  {grpBlockers > 0 && (
                    <span className="pill status-bad">🔴 {grpBlockers}</span>
                  )}
                  <span className="small muted num right">
                    {grp.topics.length} {t("workstreams")}
                  </span>
                </div>

                {!grpClosed && (
                  <div className="stack" style={{ gap: 10 }}>
                    {grp.topics.map((tc) => {
                      const defaultOpen = effectiveLens !== "all" || !!scrumSearch.trim();
                      const isOpen =
                        topicExpanded[tc.key] !== undefined ? topicExpanded[tc.key] : defaultOpen;
                      const hiddenCount = tc.entries.length - tc.shownEntries.length;

                      return (
                        <article
                          key={tc.key}
                          className={`scrum-topic-card${tc.blockerCount > 0 ? " has-blocker" : tc.newCount > 0 && dayDiff?.prev_date ? " has-new" : ""}`}
                        >
                          <div
                            className="scrum-topic-head"
                            onClick={() =>
                              setTopicExpanded((prev) => ({ ...prev, [tc.key]: !isOpen }))
                            }
                          >
                            <Icon name={isOpen ? "chevronDown" : "chevronRight"} size={13} />
                            <div className="stack tax-grow" style={{ gap: 3, minWidth: 0 }}>
                              <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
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
                                    className="scrum-pr-num"
                                    onClick={(e) => e.stopPropagation()}
                                  >
                                    #{n}
                                  </Link>
                                ))}
                              </div>
                              {!isOpen && tc.previewText && (
                                <div className="scrum-topic-preview">{tc.previewText}</div>
                              )}
                            </div>

                            <div className="row" style={{ gap: 6, alignItems: "center", flexShrink: 0 }}>
                              {tc.newCount > 0 && dayDiff?.prev_date && (
                                <span className="pill status-ok">+{tc.newCount}</span>
                              )}
                              {tc.blockerCount > 0 && (
                                <span className="pill status-bad">🔴 {tc.blockerCount}</span>
                              )}
                              {tc.todoTotal > 0 && (
                                <span className="small muted num">
                                  ☑ {tc.todoDone}/{tc.todoTotal}
                                </span>
                              )}
                              <span className="scrum-count-badge num">{tc.entries.length}</span>
                            </div>
                          </div>

                          {isOpen && (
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
                                            setEditEntryDraft({ ...editEntryDraft, mainline_id: e.target.value || null })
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
                                            setEditEntryDraft({ ...editEntryDraft, kind: e.target.value as ScrumEntryKind })
                                          }
                                        >
                                          <option value="progress">{t("Progress")}</option>
                                          <option value="todo">TODO</option>
                                          <option value="blocker">{t("Blocker")}</option>
                                          <option value="milestone">{t("Milestone")}</option>
                                        </select>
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
                                        onChange={(e) => setEditEntryDraft({ ...editEntryDraft, text: e.target.value })}
                                      />
                                      <div className="row" style={{ gap: 6 }}>
                                        <button type="button" className="primary sm" onClick={commitEditEntry}>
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
                                    className={`scrum-entry${entry.kind === "blocker" ? " is-blocker" : ""}${entry.done ? " is-done" : ""}${isNewItem ? " is-new" : ""}`}
                                    style={relIndent > 0 ? { paddingLeft: 16 + relIndent * 20 } : undefined}
                                  >
                                    {entry.kind === "todo" ? (
                                      <input
                                        type="checkbox"
                                        checked={entry.done}
                                        disabled={!data.can_edit}
                                        onChange={() =>
                                          persistDay({
                                            ...activeDay,
                                            entries: activeDay.entries.map((e) =>
                                              e.id === entry.id ? { ...e, done: !e.done } : e,
                                            ),
                                          })
                                        }
                                        style={{ marginTop: 3 }}
                                      />
                                    ) : (
                                      <span className={`scrum-entry-dot kind-${entry.kind}`} />
                                    )}
                                    <div className="stack tax-grow" style={{ gap: 4, minWidth: 0 }}>
                                      <div className="scrum-entry-text">
                                        {isNewItem && <span className="scrum-new-tag">{t("NEW")}</span>}
                                        {entry.kind === "blocker" && (
                                          <span className="scrum-risk-tag tone-bad" style={{ marginRight: 6 }}>
                                            {t("Blocker")}
                                          </span>
                                        )}
                                        <span className={entry.done ? "scrum-done-text" : ""}>{entry.text}</span>
                                      </div>
                                      {(entry.pr_numbers.length > 0 || entry.owners.length > 0) && (
                                        <div className="row small muted" style={{ gap: 8 }}>
                                          {entry.pr_numbers.map((n) => (
                                            <Link key={n} to={prPath(repo, n)} className="scrum-pr-num">
                                              PR #{n}
                                            </Link>
                                          ))}
                                          {entry.owners.map((lg) => (
                                            <Person key={lg} login={lg} />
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
                                          onClick={() =>
                                            persistDay({
                                              ...activeDay,
                                              entries: activeDay.entries.filter((e) => e.id !== entry.id),
                                            })
                                          }
                                        >
                                          <Icon name="x" size={12} />
                                        </button>
                                      </div>
                                    )}
                                  </div>
                                );
                              })}

                              {(hiddenCount > 0 || tc.showFull || data.can_edit) && (
                                <div className="scrum-topic-foot">
                                  {(hiddenCount > 0 || tc.showFull) && effectiveLens !== "all" && (
                                    <button
                                      type="button"
                                      className="scrum-foot-link"
                                      onClick={() =>
                                        setTopicFullHistory((prev) => ({
                                          ...prev,
                                          [tc.key]: !tc.showFull,
                                        }))
                                      }
                                    >
                                      {tc.showFull
                                        ? t("Show new only")
                                        : `${t("Show full history")} (+${hiddenCount})`}
                                    </button>
                                  )}
                                  {data.can_edit && (
                                    <button
                                      type="button"
                                      className="scrum-foot-link right"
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
                        </article>
                      );
                    })}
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

// ---- Workstream Topic Card Builder -------------------------------------------------------------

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

// ---- Tab 3: Mainline Timeline Strip & Quick Progress Drawer ------------------------------------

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

      {openForm && (
        <div className="ml-quick-update-box stack" style={{ gap: 8 }}>
          <div className="ml-editor-grid">
            <label className="field">
              <span>{t("Start date")}</span>
              <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
            </label>
            <label className="field">
              <span>{t("Target date")}</span>
              <input type="date" value={targetDate} onChange={(e) => setTargetDate(e.target.value)} />
            </label>
            <label className="field">
              <span>{t("Status")}</span>
              <select value={status} onChange={(e) => setStatus(e.target.value as Mainline["status"])}>
                <option value="active">{t("active")}</option>
                <option value="planning">{t("planning")}</option>
                <option value="paused">{t("paused")}</option>
                <option value="completed">{t("completed")}</option>
              </select>
            </label>
            <label className="field">
              <span>{t("Progress %")} ({t("auto")}: {computedPct}%)</span>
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

          <label className="field">
            <span>{t("Log a progress update")}</span>
            <textarea
              rows={2}
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
              placeholder={t("Record key milestone progress, decisions, or blockers (mention #PR to link)…")}
            />
          </label>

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
