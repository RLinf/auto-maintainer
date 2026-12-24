// Queries shared by several pages, so the header, the home page, the palette and the
// pages read one cache entry each and the live event stream refreshes them all.

import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { openJob } from "./openJob";
import { serviceNeedsPoll } from "./prActions";
import {
  api,
  hasInflightWrites,
  type AgentQuestion,
  type Me,
  type MemoryChange,
  type PrRow,
  type ProposalWithAction,
  type QualityStart,
  type RepoRow,
  type ServiceView,
  type SettingsView,
} from "./api";

/** Whether this page load has asked for its repositories yet: the first ask reads
 * again whatever the person was refused (``GET /api/me?recheck=1``). */
let loaded = false;

export function useMe() {
  const queryClient = useQueryClient();
  const me = useQuery({
    queryKey: ["me"],
    queryFn: () => {
      const first = !loaded;
      loaded = true;
      return api.get<Me>(first ? "/api/me?recheck=1" : "/api/me");
    },
    // Signed out, or the host is not set up: checking again when the tab regains focus
    // would redraw the sign-in or setup page from scratch, losing a code in progress.
    refetchOnWindowFocus: (query) => query.state.data !== undefined,
    // A read of their access is under way: ask again shortly for what it found.
    refetchInterval: (query) => (query.state.data?.rechecking ? 3000 : false),
  });
  // A repository they were just given (or lost) changes what every page shows.
  const repos = me.data?.repos.join("\n");
  const seen = useRef(repos);
  useEffect(() => {
    if (repos === undefined) return;
    if (seen.current !== undefined && seen.current !== repos) {
      void queryClient.invalidateQueries({ predicate: (q) => q.queryKey[0] !== "me" });
    }
    seen.current = repos;
  }, [repos, queryClient]);
  return me;
}

/** The script this tab loaded, by name (``/assets/index-<hash>.js``); none under the
 * dev server, which has no build. */
const OWN_BUILD =
  typeof document === "undefined"
    ? null
    : (Array.from(document.querySelectorAll<HTMLScriptElement>("script[src]"))
        .map((s) => s.src.match(/\/assets\/(index-[\w-]+\.js)/)?.[1])
        .find(Boolean) ?? null);

const RELOAD_BUILD_KEY = "am.reloaded_build";

if (typeof window !== "undefined" && OWN_BUILD) {
  try {
    if (window.sessionStorage.getItem(RELOAD_BUILD_KEY) === OWN_BUILD) {
      window.sessionStorage.removeItem(RELOAD_BUILD_KEY);
    }
  } catch {
    // ignore storage errors
  }
}

const dirtyEditors = new WeakSet<Element>();
let editorTrackingInstalled = false;

function ensureEditorTracking(): void {
  if (editorTrackingInstalled || typeof document === "undefined") return;
  editorTrackingInstalled = true;
  document.addEventListener(
    "input",
    (e) => {
      const target = e.target;
      if (!(target instanceof HTMLElement)) return;
      if (target instanceof HTMLTextAreaElement) {
        if (target.value.trim().length > 0) dirtyEditors.add(target);
        else dirtyEditors.delete(target);
      } else if (target.isContentEditable) {
        if ((target.textContent || "").trim().length > 0) dirtyEditors.add(target);
        else dirtyEditors.delete(target);
      }
    },
    true,
  );
  document.addEventListener(
    "submit",
    (e) => {
      const form = e.target;
      if (!(form instanceof HTMLFormElement)) return;
      form.querySelectorAll("textarea, [contenteditable='true']").forEach((el) => dirtyEditors.delete(el));
    },
    true,
  );
}

function isUserBusyEditing(client: QueryClient): boolean {
  if (hasInflightWrites() || client.isMutating() > 0) return true;
  const active = document.activeElement;
  if (active instanceof HTMLElement) {
    if (active.isContentEditable) return true;
    const tag = active.tagName;
    if (tag === "TEXTAREA" || tag === "SELECT") return true;
    if (tag === "INPUT") {
      const type = ((active as HTMLInputElement).type || "text").toLowerCase();
      if (!["checkbox", "radio", "button", "submit", "reset", "file"].includes(type)) return true;
    }
  }
  if (document.querySelector("dialog[open], [role='dialog'][aria-modal='true']")) return true;
  for (const el of document.querySelectorAll("textarea")) {
    if (dirtyEditors.has(el) && el.value.trim().length > 0) return true;
  }
  for (const el of document.querySelectorAll("[contenteditable='true']")) {
    if (dirtyEditors.has(el) && (el.textContent || "").trim().length > 0) return true;
  }
  return false;
}

export function reloadForNewBuild(targetBuild?: string | null): void {
  try {
    if (targetBuild) window.sessionStorage.setItem(RELOAD_BUILD_KEY, targetBuild);
    else window.sessionStorage.removeItem(RELOAD_BUILD_KEY);
  } catch {
    // ignore storage errors
  }
  window.location.reload();
}

/** Detect when the server serves a newer dashboard build and auto-reload as soon as
 * the user is not actively editing or submitting a write request. Uses a per-build
 * sessionStorage guard so a stale upstream cache can never trigger a reload loop. */
export function useAutoReloadNewBuild(pathname: string): {
  newBuild: string | null;
  deferred: boolean;
} {
  const client = useQueryClient();
  const [deferred, setDeferred] = useState(false);
  const served = useQuery({
    queryKey: ["version"],
    queryFn: () => api.get<{ build: string | null }>("/api/version"),
    enabled: !!OWN_BUILD,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
  const build = served.data?.build ?? null;
  const newBuild = !!OWN_BUILD && !!build && build !== OWN_BUILD ? build : null;

  useEffect(() => {
    ensureEditorTracking();
  }, []);

  useEffect(() => {
    if (!newBuild) {
      setDeferred(false);
      return;
    }
    const alreadyTried = (() => {
      try {
        return window.sessionStorage.getItem(RELOAD_BUILD_KEY) === newBuild;
      } catch {
        return false;
      }
    })();
    if (alreadyTried) {
      setDeferred(false);
      return;
    }

    let timer: number | null = null;
    const attempt = () => {
      if (isUserBusyEditing(client)) {
        setDeferred(true);
        return;
      }
      reloadForNewBuild(newBuild);
    };

    const scheduleAttempt = (delayMs: number) => {
      if (timer !== null) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = null;
        attempt();
      }, delayMs);
    };

    attempt();
    const onFocusOut = () => scheduleAttempt(400);
    const onVisibility = () => scheduleAttempt(150);
    const poll = window.setInterval(attempt, 2000);
    document.addEventListener("focusout", onFocusOut, true);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      if (timer !== null) window.clearTimeout(timer);
      window.clearInterval(poll);
      document.removeEventListener("focusout", onFocusOut, true);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [newBuild, pathname, client]);

  return { newBuild, deferred };
}

export interface ProposalSummary {
  id: string;
  action_id: string;
  repo: string;
  state: string;
  created_at: string;
  requester?: string | null;
  can_decide?: boolean;
  waits_on_me?: boolean;
  can_edit?: boolean;
}

export function useProposalSummary(enabled = true) {
  return useQuery({
    queryKey: ["proposals", "pending", "summary"],
    queryFn: () => api.get<ProposalSummary[]>("/api/proposals?summary=1"),
    enabled,
  });
}

export function useProposals(enabled = true) {
  return useQuery({
    queryKey: ["proposals", "pending"],
    queryFn: () => api.get<ProposalWithAction[]>("/api/proposals"),
    enabled,
  });
}

export function useFailedFixProposals(enabled = true) {
  return useQuery({
    queryKey: ["proposals", "failed", "pr.fix"],
    queryFn: () => api.get<ProposalWithAction[]>("/api/proposals?state=failed&kind=pr.fix"),
    enabled,
  });
}

export function useQuestions(state: "pending" | "answered" | "expired" | "cancelled" = "pending", enabled = true) {
  return useQuery({
    queryKey: ["questions", state],
    queryFn: () => api.get<AgentQuestion[]>(`/api/questions?state=${state}`),
    enabled,
  });
}

/** Every open PR the user can see; pages filter and sort on the client. */
export function usePrs(enabled = true) {
  return useQuery({ queryKey: ["prs", "all"], queryFn: () => api.get<PrRow[]>("/api/prs"), enabled });
}

export function useRepos(enabled = true) {
  return useQuery({ queryKey: ["repos"], queryFn: () => api.get<RepoRow[]>("/api/repos"), enabled });
}

export function useMemoryChanges(enabled = true) {
  return useQuery({
    queryKey: ["memory", "changes"],
    queryFn: () => api.get<MemoryChange[]>("/api/memory/changes"),
    enabled,
  });
}

/** How often ``useService`` polls while a self-improvement PR has running CI or
 * pending mergeability, since ``code_repo`` is not polled by the repository poller. */
export const SERVICE_POLL_MS = 15_000;

export function useService(enabled = true) {
  return useQuery({
    queryKey: ["service"],
    queryFn: () => api.get<ServiceView>("/api/service"),
    enabled,
    refetchInterval: (query) => (serviceNeedsPoll(query.state.data?.prs) ? SERVICE_POLL_MS : false),
  });
}

export function useSettings(enabled = true) {
  return useQuery({ queryKey: ["settings"], queryFn: () => api.get<SettingsView>("/api/settings"), enabled });
}

export const REVIEW_STATES: Record<string, string> = {
  NEW_REVIEW: "Needs review",
  FOLLOWUP_REVIEW: "Needs follow-up",
  APPROVED_NEW_COMMITS: "New commits after approval",
  UP_TO_DATE: "Reviewed",
  SELF_PR: "Maintainer's own",
  DRAFT: "Draft",
  CLOSED: "Closed",
};

export const REVIEW_ORDER = ["NEW_REVIEW", "FOLLOWUP_REVIEW", "APPROVED_NEW_COMMITS", "UP_TO_DATE", "SELF_PR", "DRAFT", "CLOSED"];

export const TIER_ORDER = ["P0", "P1", "P2", "P3"];

/** How high a PR ranks: its tier first (an override sets the tier, not the score),
 * then its score within the tier; higher is more urgent. Unscored PRs rank last. */
export function priorityRank(p: { tier: string | null; total: number | null }): number {
  const i = p.tier ? TIER_ORDER.indexOf(p.tier) : -1;
  return (i < 0 ? 0 : TIER_ORDER.length - i) * 1000 + (p.total ?? -1);
}

export function prKey(p: { repo: string; number: number }) {
  return `${p.repo}#${p.number}`;
}

export interface EvaluationStart {
  repo: string;
  number: number;
  run: "evaluate" | "joined" | "skip";
  event?: string;
  reason?: string;
}

/** Score PRs' priority again, every dimension, with the repository's lessons as they are now. */
export function useReevaluate() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (prs: { repo: string; number: number }[]) => api.post<EvaluationStart[]>("/api/evaluations", { prs }),
    // The scoring jobs exist once the request returns: show their progress at once.
    onSuccess: () => void client.invalidateQueries({ queryKey: ["work"] }),
  });
}

/** Have an agent score each PR's quality: a reviewed PR from its review, any other
 *  (or every one, with ``quick``) quickly from its diff. */
export function useScoreQuality() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ prs, quick = false }: { prs: { repo: string; number: number }[]; quick?: boolean }) =>
      api.post<QualityStart[]>("/api/quality", { prs, quick }),
    onSuccess: () => void client.invalidateQueries({ queryKey: ["work"] }),
  });
}

/** What to tell the person after asking for quality scores. */
export function qualityToast(out: QualityStart[], t: (s: string) => string) {
  const first = out[0];
  return {
    title: out.length === 1 ? (first?.run === "joined" ? t("Already being scored") : t("Scoring quality")) : `${t("Scoring quality")}: ${out.length}`,
    body: t("An agent judges each PR by the repository's quality guide; the score appears when it finishes."),
    icon: "sparkles" as const,
    action: first?.event ? { label: t("Watch"), onClick: () => openJob(first.event) } : undefined,
  };
}

/** Read PRs from GitHub now: every repository the user sees, or the ones given. */
export function useSyncPrs() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (repos: string[] = []) => api.post<{ started: string[]; running: string[] }>("/api/prs/refresh", { repos }),
    onSuccess: () => {
      // The polls run in the background; look again once the first ones are likely done.
      window.setTimeout(() => void client.invalidateQueries({ queryKey: ["prs"] }), 8000);
    },
  });
}

/** What to tell the person after asking for PRs to be scored again. */
export function evaluationToast(out: EvaluationStart[], t: (s: string) => string) {
  const started = out.filter((o) => o.run === "evaluate");
  const joined = out.filter((o) => o.run === "joined");
  const first = started[0] ?? joined[0];
  if (!first) return { title: t("Priority is off for these repositories"), icon: "check" as const };
  return {
    title: out.length === 1 ? (started.length ? t("Scoring again") : t("Already being scored again")) : `${t("Scoring again")}: ${started.length + joined.length}`,
    body: t("The new priority appears as each agent finishes."),
    icon: "sparkles" as const,
    action: first.event ? { label: t("Watch"), onClick: () => openJob(first.event as string) } : undefined,
  };
}
