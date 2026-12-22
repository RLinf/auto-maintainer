// Agent accounts: signing an agent CLI in from the dashboard (for the service, by its
// owner; for oneself, by anyone), and each person's own agents: their own sign-in or
// one of their own model APIs, used only for the work they ask for.

import { AgentOptionsForm, setCount } from "./agentOptions";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import {
  api,
  type AccountStrategy,
  type AgentChoices,
  type AgentLogin,
  type AgentQuota,
  type MyAgent,
  type MyProvider,
  type ServiceAccountSlot,
  type ServiceAccountStatus,
  type SettingsAgent,
  type SettingsProvider,
  type SignInOption,
} from "./api";
import { copyText } from "./clipboard";
import { Empty, ErrorBox, Section, Status, useAct } from "./components";
import { useT } from "./i18n";
import { Icon } from "./icons";
import { useAgentsData } from "./pages/Agents";
import { Skeleton, useToast } from "./ui";
import { agentName } from "./prActions";
import { ApiForm, ApiSummary, KeyState, modelsFor, PROTOCOLS } from "./providerForm";
import { AgentsUsageSection } from "./usage";

/** Inline text input for a model name when the CLI does not list its models:
 * saves on Enter or blur when changed, and Escape reverts. */
export function ModelInput({
  value,
  placeholder,
  ariaLabel,
  title,
  disabled,
  onSave,
}: {
  value: string | null | undefined;
  placeholder: string;
  ariaLabel: string;
  title?: string;
  disabled: boolean;
  onSave: (next: string | null) => void;
}) {
  const [draft, setDraft] = useState(value ?? "");
  const skipBlur = useRef(false);
  useEffect(() => setDraft(value ?? ""), [value]);
  const commit = (raw: string) => {
    const next = raw.trim() || null;
    if (next !== (value || null)) onSave(next);
  };
  return (
    <input
      className="model-input"
      value={draft}
      disabled={disabled}
      placeholder={placeholder}
      aria-label={ariaLabel}
      title={title}
      autoComplete="off"
      spellCheck={false}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={(e) => {
        if (skipBlur.current) {
          skipBlur.current = false;
          return;
        }
        commit(e.currentTarget.value);
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          skipBlur.current = true;
          commit(e.currentTarget.value);
          e.currentTarget.blur();
        } else if (e.key === "Escape") {
          skipBlur.current = true;
          setDraft(value ?? "");
          e.currentTarget.blur();
        }
      }}
    />
  );
}

/** A sign-in in progress: the page to open, the code to enter there or a box for the
 * code the page shows, until the CLI says it is signed in. */
export function SignInFlow({ login, onEnd }: { login: AgentLogin; onEnd: () => void }) {
  const t = useT();
  const client = useQueryClient();
  const [code, setCode] = useState("");
  const q = useQuery({
    queryKey: ["agent-login", login.id],
    queryFn: () => api.get<AgentLogin>(`/api/agent-logins/${login.id}`),
    initialData: login,
    refetchInterval: (query) => (["starting", "waiting"].includes(query.state.data?.state ?? "") ? 1500 : false),
  });
  const s = q.data ?? login;
  const send = useAct(() => api.post<AgentLogin>(`/api/agent-logins/${login.id}/code`, { code }), [["agent-login", login.id]]);
  const cancel = useAct(() => api.del<AgentLogin>(`/api/agent-logins/${login.id}`), [["agent-login", login.id]]);
  const ended = !["starting", "waiting"].includes(s.state);
  useEffect(() => {
    if (ended) {
      void client.invalidateQueries({ queryKey: ["my-agents"] });
      void client.invalidateQueries({ queryKey: ["service-sign-ins"] });
      void client.invalidateQueries({ queryKey: ["service-accounts-status"] });
      void client.invalidateQueries({ queryKey: ["agents-usage"] });
      void client.invalidateQueries({ queryKey: ["settings"] });
    }
  }, [ended, client]);
  return (
    <div className="card stack" style={{ gap: 8, padding: 12, background: "var(--surface-2)" }}>
      {s.state === "done" ? (
        <span className="row" style={{ gap: 6 }}>
          <Status value="executed" label={t("Signed in")} />
          <button className="ghost sm" onClick={onEnd}>
            {t("Close")}
          </button>
        </span>
      ) : s.state === "failed" || s.state === "cancelled" ? (
        <span className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <Status value="failed" label={s.state === "failed" ? t("Sign-in failed") : t("Cancelled")} />
          {s.message && <span className="small muted">{s.message}</span>}
          <button className="ghost sm" onClick={onEnd}>
            {t("Close")}
          </button>
        </span>
      ) : !s.url ? (
        <span className="small muted">{t("Starting the sign-in…")}</span>
      ) : (
        <>
          <span className="small">
            1.{" "}
            <a href={s.url} target="_blank" rel="noreferrer noopener">
              {t("Open the sign-in page")} <Icon name="external" size={12} />
            </a>{" "}
            {t("and sign in to the account to use.")}
          </span>
          {s.code && (
            <span className="small row" style={{ gap: 8 }}>
              2. {t("Enter this code there:")}
              <code style={{ fontSize: 16, letterSpacing: 2 }}>{s.code}</code>
              <button className="ghost sm" onClick={() => void copyText(s.code)} title={t("Copy")}>
                <Icon name="check" size={13} />
              </button>
            </span>
          )}
          {s.needs_code && (
            <form
              className="row form-row"
              style={{ gap: 6 }}
              onSubmit={(e) => {
                e.preventDefault();
                if (code.trim()) send.mutate(undefined, { onSuccess: () => setCode("") });
              }}
            >
              <span className="small">2. {t("Paste the code the page shows:")}</span>
              <input value={code} onChange={(e) => setCode(e.target.value)} autoComplete="off" spellCheck={false} className="grow-input" />
              <button className="primary sm" disabled={!code.trim() || send.isPending}>
                {t("Send")}
              </button>
            </form>
          )}
          {!s.code && !s.needs_code && s.message && <span className="small muted">{s.message}</span>}
          <span>
            <button className="ghost sm" onClick={() => cancel.mutate(undefined)}>
              {t("Cancel")}
            </button>
          </span>
        </>
      )}
      <ErrorBox error={send.error || cancel.error} />
    </div>
  );
}

/** A button that starts a CLI's sign-in, with a choice of what to sign in to when
 * the CLI offers several (pi: a Claude, ChatGPT, or Copilot subscription). */
function StartSignIn({ url, options, signed, title, onStarted }: { url: string; options: SignInOption[]; signed: boolean | null | undefined; title?: string; onStarted: (l: AgentLogin) => void }) {
  const t = useT();
  const [option, setOption] = useState(options[0]?.id ?? "");
  const start = useAct(() => api.post<AgentLogin>(url, options.length ? { option } : {}), []);
  return (
    <span className="row" style={{ gap: 4 }}>
      {options.length > 0 && (
        <select value={option} onChange={(e) => setOption(e.target.value)} aria-label={t("Sign in to")} title={t("Sign in to")}>
          {options.map((o) => (
            <option key={o.id} value={o.id}>
              {o.label}
            </option>
          ))}
        </select>
      )}
      <button className="sm" disabled={start.isPending} onClick={() => start.mutate(undefined, { onSuccess: onStarted })} title={title}>
        <Icon name="key" size={13} />
        {signed ? t("Sign in again") : t("Sign in")}
      </button>
      <ErrorBox error={start.error} />
    </span>
  );
}

/** Whether an agent CLI is signed in for the service, and a sign-in for its owner. A
 * CLI with no sign-in (dsh) only says whether it has a model API key. */
export function ServiceSignIn({ name, options = [], canSignIn, canChange }: { name: string; options?: SignInOption[]; canSignIn: boolean; canChange: boolean }) {
  const t = useT();
  const status = useQuery({ queryKey: ["service-sign-ins"], queryFn: () => api.get<Record<string, boolean | null>>("/api/settings/agents/sign-ins"), staleTime: 30_000 });
  const [login, setLogin] = useState<AgentLogin | null>(null);
  const signed = status.data?.[name];
  if (login) return <SignInFlow login={login} onEnd={() => setLogin(null)} />;
  if (signed === undefined || signed === null) return null;
  if (!canSignIn)
    return signed ? (
      <Status value="executed" label={t("Has a model API key")} />
    ) : (
      <span title={t("This CLI has no sign-in: it runs only on a model API. Choose one for it under Model providers.")}>
        <Status value="pending" label={t("Needs a model API")} />
      </span>
    );
  return (
    <span className="row" style={{ gap: 6 }}>
      {signed ? <Status value="executed" label={t("Signed in")} /> : <Status value="pending" label={t("Not signed in")} />}
      {canChange && <StartSignIn url={`/api/settings/agents/${name}/sign-in`} options={options} signed={signed} title={t("Sign this agent in for the service")} onStarted={setLogin} />}
    </span>
  );
}

function nextBackupId(accounts: ServiceAccountSlot[]): string {
  const used = new Set(accounts.map((a) => a.id));
  for (let i = 1; i <= 99; i++) {
    const candidate = `backup-${i}`;
    if (!used.has(candidate)) return candidate;
  }
  return `backup-${accounts.length + 1}`;
}

function formatResetTime(iso: string): string {
  try {
    return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  } catch {
    return iso;
  }
}

function CompactQuota({ quota }: { quota: AgentQuota | null | undefined }) {
  const t = useT();
  if (!quota || !quota.buckets.length) {
    return <span className="small muted">{quota?.note || t("No quota info yet")}</span>;
  }
  return (
    <span className="row" style={{ gap: 6, flexWrap: "wrap" }}>
      {quota.buckets.map((b, idx) => {
        const left = b.remaining;
        const pct = left == null ? "?" : `${Math.round(left * 100)}%`;
        const color = left == null ? "var(--muted)" : left > 0.5 ? "var(--ok)" : left > 0.15 ? "var(--warn)" : "var(--bad)";
        const label = b.group ? `${b.group}${b.name ? ` · ${b.name}` : ""}` : b.name;
        const reset = b.resets_at ? formatResetTime(b.resets_at) : b.resets;
        return (
          <span
            key={`${b.group}:${b.name}:${idx}`}
            className="pill small"
            style={{ borderColor: color, color }}
            title={reset ? `${label}: ${pct} (${t("Until")} ${reset})` : `${label}: ${pct}`}
          >
            {label ? `${label}: ` : ""}
            {pct}
          </span>
        );
      })}
    </span>
  );
}

/** Ordered priority pool of service accounts for one agent on Settings -> Agents. */
export function ServiceAccountPoolSection({
  agent,
  providers,
  canChange,
}: {
  agent: SettingsAgent;
  providers: SettingsProvider[];
  canChange: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const client = useQueryClient();
  const slots: ServiceAccountSlot[] = agent.accounts?.length
    ? agent.accounts
    : [
        {
          id: "default",
          priority: 1,
          label: "",
          enabled: true,
          is_default: true,
          provider: agent.provider,
          model: agent.model,
          quick_model: agent.quick_model,
          effort: agent.effort,
          min_remaining: null,
          effective_min_remaining: agent.account_min_remaining ?? 0.05,
          active: false,
          breaker: null,
        },
      ];
  const strategy: AccountStrategy = agent.account_strategy ?? "priority";
  const reservePct = Math.round((agent.account_min_remaining ?? 0.05) * 100);
  const [open, setOpen] = useState(slots.length > 1);
  const [adding, setAdding] = useState(false);
  const [newId, setNewId] = useState(() => nextBackupId(slots));
  const [newLabel, setNewLabel] = useState("");
  const [newProvider, setNewProvider] = useState("");
  const [newModel, setNewModel] = useState("");
  const [newReserve, setNewReserve] = useState("");
  const [reserveDraft, setReserveDraft] = useState(String(reservePct));
  const [activeLogins, setActiveLogins] = useState<Record<string, AgentLogin>>({});
  const [refreshingId, setRefreshingId] = useState<string | null>(null);

  useEffect(() => setReserveDraft(String(reservePct)), [reservePct]);
  useEffect(() => {
    if (slots.length > 1) setOpen(true);
  }, [slots.length]);

  const statusQ = useQuery({
    queryKey: ["service-accounts-status"],
    queryFn: () => api.get<Record<string, Record<string, ServiceAccountStatus>>>("/api/settings/agents/accounts-status"),
    staleTime: 20_000,
    enabled: open,
  });
  const agentStatuses = statusQ.data?.[agent.name] ?? {};

  const compatibleProviders = providers.filter((p) => agent.providers_supported.includes(p.protocol));

  const savePool = useAct(
    (payload: {
      accounts: Array<{
        id: string;
        label: string;
        enabled: boolean;
        provider: string | null;
        model: string | null;
        quick_model: string | null;
        effort: string | null;
        min_remaining: number | null;
      }>;
      account_strategy?: AccountStrategy;
      account_min_remaining?: number;
    }) => api.put<{ approved: boolean }>(`/api/settings/agents/${agent.name}/accounts`, payload),
    [["settings"], ["service-accounts-status"], ["service-sign-ins"], ["agents-usage"], ["agents"]],
  );

  const resetBreaker = useAct(
    (accountId: string) => api.post(`/api/settings/agents/${agent.name}/accounts/${accountId}/reset-breaker`, {}),
    [["settings"], ["service-accounts-status"], ["agents-usage"], ["agents"]],
  );

  const signOutAccount = useAct(
    (accountId: string) => api.post(`/api/settings/agents/${agent.name}/accounts/${accountId}/sign-out`, {}),
    [["settings"], ["service-accounts-status"], ["service-sign-ins"], ["agents-usage"]],
  );

  const serialize = (list: ServiceAccountSlot[]) =>
    list.map((s) => ({
      id: s.id,
      label: s.label,
      enabled: s.enabled,
      provider: s.provider,
      model: s.model,
      quick_model: s.quick_model,
      effort: s.effort,
      min_remaining: s.min_remaining,
    }));

  const commitSlots = (
    next: ServiceAccountSlot[],
    opts?: { strategy?: AccountStrategy; minRemaining?: number; message?: string },
  ) => {
    savePool.mutate(
      {
        accounts: serialize(next),
        ...(opts?.strategy ? { account_strategy: opts.strategy } : {}),
        ...(opts?.minRemaining !== undefined ? { account_min_remaining: opts.minRemaining } : {}),
      },
      {
        onSuccess: (res) => {
          toast({
            title: res.approved ? t(opts?.message || "Account pool updated") : t("Change proposed"),
            icon: res.approved ? "check" : "inbox",
          });
        },
      },
    );
  };

  const move = (idx: number, delta: -1 | 1) => {
    const target = idx + delta;
    if (target < 0 || target >= slots.length) return;
    const next = [...slots];
    const [item] = next.splice(idx, 1);
    next.splice(target, 0, item);
    commitSlots(next);
  };

  const toggleEnabled = (idx: number) => {
    const next = slots.map((s, i) => (i === idx ? { ...s, enabled: !s.enabled } : s));
    commitSlots(next);
  };

  const removeSlot = (idx: number) => {
    const target = slots[idx];
    if (!target || target.is_default) return;
    const next = slots.filter((_, i) => i !== idx);
    commitSlots(next, { message: "Backup account removed" });
  };

  const addBackup = (e: React.FormEvent) => {
    e.preventDefault();
    const id = newId.trim().toLowerCase();
    if (!id) return;
    const parsedReserve = newReserve.trim() ? Math.min(99, Math.max(0, Number(newReserve))) / 100 : null;
    const next: ServiceAccountSlot[] = [
      ...slots,
      {
        id,
        priority: slots.length + 1,
        label: newLabel.trim(),
        enabled: true,
        is_default: false,
        provider: newProvider || null,
        model: newModel.trim() || null,
        quick_model: null,
        effort: null,
        min_remaining: parsedReserve !== null && !Number.isNaN(parsedReserve) ? parsedReserve : null,
        effective_min_remaining: parsedReserve ?? (agent.account_min_remaining ?? 0.05),
        active: false,
        breaker: null,
      },
    ];
    savePool.mutate(
      { accounts: serialize(next) },
      {
        onSuccess: (res) => {
          setAdding(false);
          setNewLabel("");
          setNewProvider("");
          setNewModel("");
          setNewReserve("");
          setNewId(nextBackupId(next));
          toast({
            title: res.approved ? t("Backup account added") : t("Change proposed"),
            icon: res.approved ? "check" : "inbox",
          });
        },
      },
    );
  };

  const refreshQuota = async (accountId: string) => {
    setRefreshingId(accountId);
    try {
      await api.get(
        `/api/settings/agents/accounts-status?fresh=true&agent=${encodeURIComponent(agent.name)}&account=${encodeURIComponent(accountId)}`,
      );
      await client.invalidateQueries({ queryKey: ["service-accounts-status"] });
      await client.invalidateQueries({ queryKey: ["agents-usage"] });
      toast({ title: t("Quota refreshed"), icon: "check" });
    } finally {
      setRefreshingId(null);
    }
  };

  const strategyLabel =
    strategy === "sticky"
      ? t("Sticky rotation")
      : strategy === "round_robin"
        ? t("Round-robin")
        : t("Priority (auto-return)");

  return (
    <div className="stack" style={{ width: "100%", gap: 8, marginTop: 4 }}>
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <button
          type="button"
          className="ghost sm"
          onClick={() => setOpen((prev) => !prev)}
          style={{ paddingLeft: 4 }}
        >
          <Icon name={open ? "chevronDown" : "chevronRight"} size={14} />
          <span>{t("Service account pool")}</span>
          <span className="pill small">
            {slots.length} {t("accounts")}
          </span>
        </button>
        {slots.length > 1 && (
          <>
            <span className="pill small">{strategyLabel}</span>
            <span className="pill small">
              {t("Reserve quota")}: {reservePct}%
            </span>
          </>
        )}
      </div>

      {open && (
        <div
          className="card stack"
          style={{ gap: 10, padding: 12, background: "var(--surface-2)" }}
        >
          <div className="row" style={{ gap: 10, flexWrap: "wrap", alignItems: "center" }}>
            <label className="row small" style={{ gap: 6 }}>
              <span className="muted">{t("Failover order")}:</span>
              <select
                value={strategy}
                disabled={!canChange || savePool.isPending}
                onChange={(e) => commitSlots(slots, { strategy: e.target.value as AccountStrategy })}
              >
                <option value="priority">{t("Priority (auto-return)")}</option>
                <option value="sticky">{t("Sticky rotation")}</option>
                <option value="round_robin">{t("Round-robin")}</option>
              </select>
            </label>
            <label
              className="row small"
              style={{ gap: 6 }}
              title={t("Reserve threshold (% left before switching to next account)")}
            >
              <span className="muted">{t("Reserve %")}:</span>
              <input
                type="number"
                min={0}
                max={99}
                step={1}
                value={reserveDraft}
                disabled={!canChange || savePool.isPending}
                style={{ width: 64 }}
                onChange={(e) => setReserveDraft(e.target.value)}
                onBlur={() => {
                  const n = Number(reserveDraft);
                  if (!Number.isNaN(n)) {
                    const clamped = Math.min(99, Math.max(0, Math.round(n)));
                    if (clamped !== reservePct) {
                      commitSlots(slots, { minRemaining: clamped / 100 });
                    }
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.currentTarget.blur();
                  }
                }}
              />
              <span className="muted">%</span>
            </label>
            <span className="spacer" />
            {canChange && !adding && (
              <button
                type="button"
                className="primary sm"
                onClick={() => {
                  setNewId(nextBackupId(slots));
                  setAdding(true);
                }}
              >
                <Icon name="plus" size={13} />
                {t("Add backup account")}
              </button>
            )}
          </div>

          <span className="small muted">
            {t(
              "Backup CLI accounts stay isolated on this host and are tried in priority order when higher-priority accounts hit quota, auth errors, or the reserve threshold.",
            )}
          </span>

          {adding && (
            <form
              className="card stack"
              style={{ gap: 8, padding: 10, background: "var(--surface)" }}
              onSubmit={addBackup}
            >
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <label className="stack small" style={{ gap: 2, flex: "1 1 0", minWidth: 0 }}>
                  <span className="muted">{t("Account ID")}</span>
                  <input
                    value={newId}
                    onChange={(e) => setNewId(e.target.value)}
                    placeholder="backup-1"
                    title={t("Lowercase letters, digits, and hyphens (e.g. backup-1)")}
                    required
                    spellCheck={false}
                    autoComplete="off"
                  />
                </label>
                <label className="stack small" style={{ gap: 2, flex: "2 1 0", minWidth: 0 }}>
                  <span className="muted">{t("Display label")}</span>
                  <input
                    value={newLabel}
                    onChange={(e) => setNewLabel(e.target.value)}
                    placeholder={t("Optional note (e.g. Team Pro #2)")}
                  />
                </label>
                <label className="stack small" style={{ gap: 2, flex: "1 1 0", minWidth: 0 }}>
                  <span className="muted">{t("Account type")}</span>
                  <select value={newProvider} onChange={(e) => setNewProvider(e.target.value)}>
                    <option value="">{t("CLI sign-in")}</option>
                    {compatibleProviders.map((p) => (
                      <option key={p.id} value={p.id}>
                        {t("Provider")}: {p.name || p.id}
                      </option>
                    ))}
                  </select>
                </label>
                {newProvider && (
                  <label className="stack small" style={{ gap: 2, flex: "1 1 0", minWidth: 0 }}>
                    <span className="muted">{t("Model")}</span>
                    <input
                      value={newModel}
                      onChange={(e) => setNewModel(e.target.value)}
                      placeholder={t("Default")}
                      spellCheck={false}
                    />
                  </label>
                )}
                <label className="stack small" style={{ gap: 2, width: 88 }}>
                  <span className="muted">{t("Reserve %")}</span>
                  <input
                    type="number"
                    min={0}
                    max={99}
                    value={newReserve}
                    onChange={(e) => setNewReserve(e.target.value)}
                    placeholder={String(reservePct)}
                  />
                </label>
              </div>
              <div className="row" style={{ gap: 6 }}>
                <button type="submit" className="primary sm" disabled={!newId.trim() || savePool.isPending}>
                  {t("Save")}
                </button>
                <button type="button" className="ghost sm" onClick={() => setAdding(false)}>
                  {t("Cancel")}
                </button>
              </div>
            </form>
          )}

          <div className="stack" style={{ gap: 8 }}>
            {slots.map((slot, idx) => {
              const st = agentStatuses[slot.id];
              const breaker = st?.breaker ?? slot.breaker;
              const isActive = st?.active ?? slot.active;
              const login = activeLogins[slot.id] ?? st?.login ?? null;
              const provider = slot.provider ? providers.find((p) => p.id === slot.provider) : null;
              const effReserve = Math.round(slot.effective_min_remaining * 100);
              return (
                <div
                  key={slot.id}
                  className="card stack"
                  style={{
                    gap: 8,
                    padding: 10,
                    background: "var(--surface)",
                    opacity: slot.enabled ? 1 : 0.65,
                  }}
                >
                  <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                    <span className="pill small mono">#{idx + 1}</span>
                    <span style={{ fontWeight: 600 }}>
                      {slot.label || (slot.is_default ? t("Default host account") : slot.id)}
                    </span>
                    <span className="small mono muted">{slot.id}</span>
                    {provider ? (
                      <span className="pill small">
                        {t("Provider")}: {provider.name || provider.id}
                        {slot.model ? ` (${slot.model})` : ""}
                      </span>
                    ) : (
                      <span className="pill small">{t("CLI sign-in")}</span>
                    )}
                    {slot.min_remaining != null && (
                      <span className="pill small">
                        {t("Reserve quota")}: {effReserve}%
                      </span>
                    )}
                    {!slot.enabled && <Status value="cancelled" label={t("Off")} />}
                    {slot.enabled && isActive && <Status value="executed" label={t("Active")} />}
                    {slot.enabled && !slot.provider && st?.signed_in === true && (
                      <Status value="executed" label={t("Signed in")} />
                    )}
                    {slot.enabled && !slot.provider && st?.signed_in === false && (
                      <Status value="pending" label={t("Not signed in")} />
                    )}
                    {breaker && (
                      <span
                        className="row"
                        style={{ gap: 4 }}
                        title={`${breaker.reason} (${t("Until")} ${formatResetTime(breaker.open_until)})`}
                      >
                        <Status
                          value="failed"
                          label={`${t("Cooling down")}: ${breaker.reason} (${t("Until")} ${formatResetTime(breaker.open_until)})`}
                        />
                        {canChange && (
                          <button
                            type="button"
                            className="ghost sm"
                            disabled={resetBreaker.isPending}
                            onClick={() =>
                              resetBreaker.mutate(slot.id, {
                                onSuccess: () => toast({ title: t("Breaker reset"), icon: "check" }),
                              })
                            }
                          >
                            {t("Reset breaker")}
                          </button>
                        )}
                      </span>
                    )}
                    {!breaker && st?.below_reserve && (
                      <span className="pill status-warn small" title={st.below_reserve}>
                        {t("Reserved")} (≤{effReserve}%)
                      </span>
                    )}
                    <span className="spacer" />
                    {canChange && (
                      <span className="row" style={{ gap: 4 }}>
                        <button
                          type="button"
                          className="ghost sm"
                          disabled={idx === 0 || savePool.isPending}
                          title={t("Move up")}
                          onClick={() => move(idx, -1)}
                        >
                          ↑
                        </button>
                        <button
                          type="button"
                          className="ghost sm"
                          disabled={idx === slots.length - 1 || savePool.isPending}
                          title={t("Move down")}
                          onClick={() => move(idx, 1)}
                        >
                          ↓
                        </button>
                        <button
                          type="button"
                          className="ghost sm"
                          disabled={savePool.isPending}
                          title={slot.enabled ? t("Disable account") : t("Enable account")}
                          onClick={() => toggleEnabled(idx)}
                        >
                          {slot.enabled ? t("Disable") : t("Enable")}
                        </button>
                        {!slot.is_default && (
                          <button
                            type="button"
                            className="ghost sm"
                            disabled={savePool.isPending}
                            title={t("Remove account")}
                            onClick={() => removeSlot(idx)}
                          >
                            <Icon name="x" size={13} />
                          </button>
                        )}
                      </span>
                    )}
                  </div>

                  {!slot.provider && (
                    <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                      <CompactQuota quota={st?.quota} />
                      <button
                        type="button"
                        className="ghost sm"
                        disabled={refreshingId === slot.id}
                        title={t("Refresh quota")}
                        onClick={() => void refreshQuota(slot.id)}
                      >
                        <Icon name="refresh" size={13} />
                      </button>
                      <span className="spacer" />
                      {canChange && agent.can_sign_in && (
                        <StartSignIn
                          url={`/api/settings/agents/${agent.name}/accounts/${slot.id}/sign-in`}
                          options={agent.sign_in_options}
                          signed={st?.signed_in}
                          title={t("Sign this agent in for the service")}
                          onStarted={(l) => setActiveLogins((prev) => ({ ...prev, [slot.id]: l }))}
                        />
                      )}
                      {canChange && !slot.is_default && st?.signed_in === true && (
                        <button
                          type="button"
                          className="ghost sm"
                          disabled={signOutAccount.isPending}
                          onClick={() =>
                            signOutAccount.mutate(slot.id, {
                              onSuccess: () => toast({ title: t("Signed out"), icon: "check" }),
                            })
                          }
                        >
                          {t("Sign out")}
                        </button>
                      )}
                    </div>
                  )}

                  {login && (
                    <SignInFlow
                      login={login}
                      onEnd={() =>
                        setActiveLogins((prev) => {
                          const copy = { ...prev };
                          delete copy[slot.id];
                          return copy;
                        })
                      }
                    />
                  )}
                </div>
              );
            })}
          </div>
          <ErrorBox error={savePool.error || resetBreaker.error || signOutAccount.error || statusQ.error} />
        </div>
      )}
    </div>
  );
}

interface MyAgents {
  personal: boolean;
  agents: MyAgent[];
  providers: MyProvider[];
  default: { agent: string; own: boolean } | null;
  service_default: string | null;
}

function useMine() {
  return useQuery({ queryKey: ["my-agents"], queryFn: () => api.get<MyAgents>("/api/me/agents") });
}

/** The agents installed here, as the signed-in person runs them for the work they ask
 * for: on the service's accounts, or on their own sign-in or one of their own model
 * APIs, with the model and reasoning level they choose. */
export function MyAgentsSection() {
  const t = useT();
  const q = useMine();
  const health = useAgentsData();
  const byName = new Map((health.data?.health ?? []).map((h) => [h.name, h]));
  return (
    <>
      <Section title={t("My agents")} hint={t("Run what you ask for on your own agent accounts instead of the service's. Nobody else's work uses them, and your keys never leave this host.")}>
        {q.isLoading ? (
          <Skeleton rows={3} />
        ) : q.error || !q.data ? (
          <ErrorBox error={q.error} />
        ) : q.data.agents.length === 0 ? (
          <Empty icon="cpu">{t("No agents on this host yet.")}</Empty>
        ) : (
          <div className="list">
            {q.data.agents.map((a) => (
              <MyAgentRow key={a.name} agent={a} apis={q.data.providers} choices={byName.get(a.name)?.choices ?? a.choices} personal={q.data.personal} />
            ))}
          </div>
        )}
      </Section>
      <AgentsUsageSection mine />
    </>
  );
}

/** The agent what the person asks for runs on when they pick none: any agent here
 * on the service's account (those not signed in for the service are shown but
 * cannot be chosen), or one they run on their own account; by default, their own
 * agents first and then the service's default. */
export function MyDefaultChoice() {
  const t = useT();
  const q = useMine();
  const set = useAct((body: { agent: string | null; own: boolean }) => api.put("/api/me/agents-default", body), [["my-agents"], ["settings"]]);
  if (!q.data) return q.error ? <ErrorBox error={q.error} /> : <Skeleton rows={1} />;
  const data = q.data;
  const mine = data.agents.filter((a) => a.setup.use_own);
  const value = data.default ? `${data.default.own ? "own" : "service"}:${data.default.agent}` : "";
  const service = agentName(data.service_default) || t("none");
  return (
    <div className="agent-choice">
      <label className="agent-choice-label" htmlFor="my-default-agent">
        {t("What I ask for runs on")}
      </label>
      <select
        id="my-default-agent"
        value={value}
        disabled={set.isPending}
        onChange={(e) => {
          const [account, ...name] = e.target.value.split(":");
          set.mutate(e.target.value ? { agent: name.join(":"), own: account === "own" } : { agent: null, own: false });
        }}
      >
        <option value="">{mine.length ? `${t("my own agents, then")} ${service}` : `${service} (${t("the service's default")})`}</option>
        <optgroup label={t("On the service's account")}>
          {data.agents.map((a) => (
            <option key={`service:${a.name}`} value={`service:${a.name}`} disabled={a.service_usable === false && value !== `service:${a.name}`}>
              {a.service_usable === false ? `${agentName(a.name)} (${t("not signed in for the service")})` : agentName(a.name)}
            </option>
          ))}
        </optgroup>
        {mine.length > 0 && (
          <optgroup label={t("On my own account")}>
            {mine.map((a) => (
              <option key={`own:${a.name}`} value={`own:${a.name}`}>
                {agentName(a.name)}
              </option>
            ))}
          </optgroup>
        )}
      </select>
      <span className="small muted">{t("What you ask for runs on it when you pick no agent; when it cannot run, the service's other agents take over. Your own accounts run only what you ask for.")}</span>
      <ErrorBox error={set.error} />
    </div>
  );
}

/** The person's own model APIs: only their own agents use them, for what they ask. */
export function MyApisSection() {
  const t = useT();
  const q = useMine();
  const [adding, setAdding] = useState(false);
  if (q.data && !q.data.personal) return null;
  return (
    <Section
      title={t("My model APIs")}
      hint={t("Yours alone: only your own agents use them, for the work you ask for, and your keys stay on this host.")}
      aside={
        !adding && (
          <button className="primary sm" onClick={() => setAdding(true)}>
            <Icon name="plus" size={14} />
            {t("Add model API")}
          </button>
        )
      }
    >
      {adding && <ApiForm base="/api/me/providers" hasKey={false} service={false} onDone={() => setAdding(false)} />}
      {q.isLoading ? (
        <Skeleton rows={2} />
      ) : q.error || !q.data ? (
        <ErrorBox error={q.error} />
      ) : q.data.providers.length === 0 && !adding ? (
        <Empty icon="globe">{t("No model APIs of your own. Add one, then choose it for an agent under My agents.")}</Empty>
      ) : (
        <div className="list">
          {q.data.providers.map((p) => (
            <MyApiRow key={p.id} p={p} />
          ))}
        </div>
      )}
    </Section>
  );
}

function MyApiRow({ p }: { p: MyProvider }) {
  const t = useT();
  const [editing, setEditing] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const remove = useAct(() => api.del(`/api/me/providers/${p.id}`), [["my-agents"], ["settings"]]);
  if (editing) {
    return (
      <div className="list-row" style={{ display: "block", padding: "12px 0" }}>
        <ApiForm base="/api/me/providers" initial={p} hasKey={p.has_key} service={false} onDone={() => setEditing(false)} />
      </div>
    );
  }
  return (
    <div className="list-row" style={{ flexDirection: "column", alignItems: "stretch", gap: 8, padding: "14px 4px" }}>
      <div className="row" style={{ flexWrap: "wrap" }}>
        <Icon name="globe" />
        <strong>{p.name || p.id}</strong>
        <span className="mono muted">{p.id}</span>
        <span className="pill status-muted">{PROTOCOLS[p.protocol] ?? p.protocol}</span>
        <KeyState set={p.has_key} />
        <span className="spacer" />
        <button className="sm" onClick={() => setEditing(true)}>
          {t("Edit")}
        </button>
        {confirm ? (
          <button className="danger sm" disabled={remove.isPending} onClick={() => remove.mutate(undefined)}>
            {t("Remove it")}
          </button>
        ) : (
          <button className="ghost sm" onClick={() => setConfirm(true)} title={p.used_by.length ? t("Your agents on it go back to their own sign-in") : undefined}>
            {t("Remove")}
          </button>
        )}
      </div>
      <ApiSummary
        row={p}
        extra={
          <>
            <dt>{t("Used by")}</dt>
            <dd>{p.used_by.length ? p.used_by.join(", ") : <span className="muted">{t("none of your agents yet")}</span>}</dd>
          </>
        }
      />
      <ErrorBox error={remove.error} />
    </div>
  );
}

type Setup = MyAgent["setup"];

function MyAgentRow({
  agent: a,
  apis,
  choices,
  personal,
}: {
  agent: MyAgent;
  apis: MyProvider[];
  choices: AgentChoices | null | undefined;
  personal: boolean;
}) {
  const t = useT();
  const [login, setLogin] = useState<AgentLogin | null>(a.login);
  const keys = [["my-agents"], ["settings"]];
  const save = useAct((body: Omit<Setup, "agent">) => api.put<MyAgent>(`/api/me/agents/${a.name}`, body), keys);
  const signOut = useAct(() => api.post<MyAgent>(`/api/me/agents/${a.name}/sign-out`), keys);
  const s = a.setup;
  const usable = apis.filter((p) => modelsFor(p, a.adapter).length > 0 || p.id === s.provider);
  const current = s.use_own ? apis.find((p) => p.id === s.provider) : undefined;
  const providerModels = current ? modelsFor(current, a.adapter) : [];
  const serviceProviderModels = !s.use_own ? a.service_provider_models ?? null : null;
  const cliModels = choices?.models ?? [];
  const nameOf = (id: string | null | undefined) => (id ? cliModels.find((m) => m.id === id)?.name || id : null);
  const cliModel = nameOf(choices?.default_model);
  const canPickModel = a.adapter !== "generic";
  const spec = current
    ? current.models.find((m) => m.id === (s.model ?? providerModels[0]?.id))
    : serviceProviderModels
      ? serviceProviderModels.find((m) => m.id === (s.model ?? a.service_model ?? serviceProviderModels[0]?.id))
      : undefined;
  const efforts =
    current || serviceProviderModels
      ? spec?.reasoning.length
        ? spec.reasoning
        : spec?.tested_at
          ? []
          : (choices?.efforts ?? [])
      : (choices?.efforts ?? []);
  const choice = !s.use_own ? "" : s.provider ? `api:${s.provider}` : "sign-in";
  const disabled = !personal || save.isPending;
  const defaultEffortLabel = current
    ? `${t("Thinking")}: ${t("default")}`
    : !s.use_own && a.service_effort
      ? `${t("Thinking")}: ${a.service_effort} (${t("service default")})`
      : choices?.default_effort
        ? `${t("Thinking")}: ${choices.default_effort} (${t("default")})`
        : `${t("Thinking")}: ${!s.use_own ? t("service default") : t("default")}`;
  const defaultCliModelLabel = !s.use_own
    ? a.service_model
      ? `${nameOf(a.service_model)} (${t("service default")})`
      : cliModel
        ? `${cliModel} (${t("the CLI's default")})`
        : t("service default")
    : cliModel
      ? `${cliModel} (${t("the CLI's default")})`
      : t("the CLI's default");
  const choose = (value: string) =>
    save.mutate(
      value === ""
        ? { use_own: false, provider: null, model: null, effort: null }
        : value === "sign-in"
          ? { use_own: true, provider: null, model: null, effort: null }
          : { use_own: true, provider: value.slice(4), model: null, effort: null },
    );
  return (
    <div className="list-row" style={{ alignItems: "flex-start", flexDirection: "column", gap: 8 }}>
      <span className="row" style={{ gap: 8, flexWrap: "wrap", width: "100%" }}>
        <span className="mono" style={{ fontSize: 13.5 }}>
          {a.name}
        </span>
        {a.can_sign_in && a.signed_in && <Status value="executed" label={t("You are signed in")} />}
        {a.isolated && !a.can_sign_in && usable.length === 0 && (
          <span
            className="small muted"
            title={
              a.protocols.length > 0
                ? `${t("This CLI has no sign-in: it runs only on a model API. To run it on your own, add one under My model APIs that speaks")} ${a.protocols.map((p) => PROTOCOLS[p as keyof typeof PROTOCOLS] ?? p).join(` ${t("or")} `)}.`
                : t("This CLI has no sign-in the dashboard can run and takes no custom model API, so it runs on the service's account.")
            }
          >
            {a.protocols.length > 0 ? t("needs a model API of yours") : t("the service's account only")}
          </span>
        )}
        <span className="right row model-controls" style={{ gap: 4 }}>
          <select
            value={choice}
            disabled={!a.isolated || disabled}
            aria-label={`${a.name}: ${t("Your requests run on")}`}
            title={a.isolated ? t("What runs the work you ask for") : t("Agents run on the host here, where every run could read every person's sign-in, so personal accounts are off")}
            onChange={(e) => choose(e.target.value)}
          >
            <option value="">{t("the service's account")}</option>
            {(a.can_sign_in || choice === "sign-in") && (
              <option value="sign-in" disabled={!a.signed_in && choice !== "sign-in"}>
                {a.signed_in ? t("my own sign-in") : `${t("my own sign-in")} (${t("sign in first")})`}
              </option>
            )}
            {usable.map((p) => (
              <option key={p.id} value={`api:${p.id}`}>
                {`${t("my API")}: ${p.name || p.id}`}
              </option>
            ))}
          </select>
          {current ? (
            <select
              value={s.model ?? ""}
              disabled={disabled}
              aria-label={`${a.name}: ${t("Model")}`}
              onChange={(e) => save.mutate({ use_own: true, provider: s.provider, model: e.target.value || null, effort: null })}
            >
              <option value="">{providerModels[0] ? `${providerModels[0].id} (${t("the first")})` : t("the first")}</option>
              {providerModels.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.id}
                </option>
              ))}
              {s.model && !providerModels.some((m) => m.id === s.model) && <option value={s.model}>{s.model}</option>}
            </select>
          ) : serviceProviderModels ? (
            <select
              value={s.model ?? ""}
              disabled={disabled}
              aria-label={`${a.name}: ${t("Model")}`}
              onChange={(e) => save.mutate({ use_own: false, provider: null, model: e.target.value || null, effort: null })}
            >
              <option value="">{a.service_model ? `${a.service_model} (${t("service default")})` : t("service default")}</option>
              {serviceProviderModels.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.id}
                </option>
              ))}
              {s.model && !serviceProviderModels.some((m) => m.id === s.model) && <option value={s.model}>{s.model}</option>}
            </select>
          ) : cliModels.length > 0 ? (
            <select
              value={s.model ?? ""}
              disabled={disabled}
              aria-label={`${a.name}: ${t("Model")}`}
              onChange={(e) => save.mutate({ use_own: s.use_own, provider: null, model: e.target.value || null, effort: s.effort })}
            >
              <option value="">{defaultCliModelLabel}</option>
              {cliModels.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name || m.id}
                </option>
              ))}
              {s.model && !cliModels.some((m) => m.id === s.model) && <option value={s.model}>{s.model}</option>}
            </select>
          ) : canPickModel ? (
            <ModelInput
              value={s.model}
              disabled={disabled}
              ariaLabel={`${a.name}: ${t("Model")}`}
              placeholder={`${t("Model")}: ${defaultCliModelLabel}`}
              title={t("Model name for this CLI; leave empty for the default. Press Enter to save.")}
              onSave={(next) => save.mutate({ use_own: s.use_own, provider: null, model: next, effort: s.effort })}
            />
          ) : null}
          {(efforts.length > 0 || s.effort) && (
            <select
              value={s.effort ?? ""}
              disabled={disabled}
              aria-label={`${a.name}: ${t("Thinking")}`}
              onChange={(e) => save.mutate({ use_own: s.use_own, provider: s.use_own ? s.provider : null, model: s.model, effort: e.target.value || null })}
            >
              <option value="">{defaultEffortLabel}</option>
              {efforts.map((e) => (
                <option key={e} value={e}>
                  {t("Thinking")}: {e}
                </option>
              ))}
              {s.effort && !efforts.includes(s.effort) && (
                <option value={s.effort}>
                  {t("Thinking")}: {s.effort}
                </option>
              )}
            </select>
          )}
          {a.can_sign_in && !login && <StartSignIn url={`/api/me/agents/${a.name}/sign-in`} options={a.sign_in_options} signed={a.signed_in} onStarted={setLogin} />}
          {a.can_sign_in && a.signed_in && (
            <button className="ghost sm" disabled={signOut.isPending} onClick={() => signOut.mutate(undefined)}>
              <Icon name="logout" size={13} />
              {t("Sign out")}
            </button>
          )}
        </span>
      </span>
      {!a.isolated && <span className="small muted">{t("Agents run on the host here, where every run could read every person's sign-in, so personal accounts are off.")}</span>}
      {login && <SignInFlow login={login} onEnd={() => setLogin(null)} />}
      {a.isolated && a.option_schema.length > 0 && <MyAgentOptions agent={a} />}
      <ErrorBox error={save.error || signOut.error} />
    </div>
  );
}

/** The CLI settings of this person's own account of an agent, over the service's:
 * they reach only the runs of the work this person asks for on their own account. */
function MyAgentOptions({ agent: a }: { agent: MyAgent }) {
  const t = useT();
  const toast = useToast();
  const save = useAct((options: Record<string, unknown>) => api.put<MyAgent>(`/api/me/agents/${a.name}/options`, { options }), [["my-agents"]]);
  const n = setCount(a.setup.options, a.option_schema);
  return (
    <details className="agent-options-box" style={{ width: "100%" }}>
      <summary className="small">
        {t("CLI settings for my account")} · {n ? `${n} ${t("set")}` : t("as the service's")}
      </summary>
      <p className="small muted" style={{ margin: "6px 0 10px" }}>
        {a.setup.use_own
          ? t("Your runs on your own account use them; one you leave unset takes the service's. Nobody else's runs see them.")
          : t("They apply once your requests run on your own account; one you leave unset takes the service's.")}
      </p>
      <AgentOptionsForm
        schema={a.option_schema}
        value={a.setup.options ?? {}}
        inherited={a.service_options}
        canChange
        saving={save.isPending}
        error={save.error}
        onSave={(options) => save.mutate(options, { onSuccess: () => toast({ title: t("Saved"), icon: "check" }) })}
      />
    </details>
  );
}
