// Proposals: every action that waits for a maintainer, showing exactly what will be
// posted, editable before approval, with filters, sorting, grouping, collapsing, and bulk approval.

import { useQuery } from "@tanstack/react-query";
import { Fragment, useState } from "react";
import { api, type Me, type PendingRequest, type ProposalWithAction } from "../api";
import { RequestCard, useAgent } from "../agent";
import { CaughtUp, ErrorBox, PageHead, timeOf, useAct } from "../components";
import { useFailedFixProposals, useProposals } from "../data";
import { useT } from "../i18n";
import { Icon } from "../icons";
import { BulkBar, ListToolbar, useList } from "../list";
import { watchAction } from "../events";
import { actionTitle, kindLabel, ProposalCard, PROPOSAL_KEYS, ThreadReplyBatchCard } from "../proposal";
import { collapseProposals, expandProposals, proposalCollapseState, toggleProposalCollapsed } from "../proposalCollapse";
import { groupThreadReplyProposals, threadReplySearchText } from "../proposalThread";
import { Skeleton, Tabs, useTab, useToast } from "../ui";

export { useProposals } from "../data";

export default function InboxPage({ me }: { me: Me }) {
  const t = useT();
  const toast = useToast();
  const agent = useAgent();
  const proposals = useProposals();
  const failed = useFailedFixProposals();
  const rows = proposals.data ?? [];
  const failedRows = failed.data ?? [];
  // What the bell counts: drafts for this person or asked by them, the service's own
  // work, and its code changes for its owner; "All" adds what others asked for, and
  // "Failed" lists failed fix drafts that can be recovered to pending.
  const waiting = rows.filter((p) => p.waits_on_me ?? p.can_decide !== false);
  const tabs = [
    { id: "waiting", label: t("Waiting on me"), count: waiting.length },
    { id: "all", label: t("All"), count: rows.length },
    { id: "failed", label: t("Failed"), count: failedRows.length },
  ];
  const [tab, setTab] = useTab(tabs);
  const source = tab === "failed" ? failedRows : tab === "all" ? rows : waiting;
  const me_ = me.login.toLowerCase();
  const askedBy = (p: ProposalWithAction) => (!p.requester ? t("The service") : p.requester.toLowerCase() === me_ ? t("Me") : p.requester);
  const list = useList<ProposalWithAction>({
    rows: source,
    key: (p) => p.id,
    search: (p) =>
      `${p.repo} ${p.action?.action.kind ?? ""} ${kindLabel(p.action?.action.kind ?? "")} ${p.action?.action.rationale ?? ""} #${p.action?.action.number ?? ""} ${String(p.action?.action.payload.body ?? "")} ${threadReplySearchText(p)} ${p.action?.error ?? ""}`,
    facets: [
      { id: "repo", label: t("Repository"), values: (p) => p.repo },
      { id: "by", label: t("Asked by"), values: askedBy },
      { id: "kind", label: t("Action"), values: (p) => t(kindLabel(p.action?.action.kind ?? "unknown")) },
      { id: "warn", label: t("Warnings"), values: (p) => (p.warnings.length ? t("Has warnings") : t("No warnings")) },
    ],
    sorts: [
      { id: "new", label: t("Created"), value: (p) => timeOf(p.created_at), descFirst: true },
      { id: "repo", label: t("Repository"), value: (p) => p.repo },
      { id: "kind", label: t("Action"), value: (p) => p.action?.action.kind ?? "" },
    ],
    defaultSort: "-new",
    groups: [
      { id: "repo", label: t("Repository"), value: (p) => p.repo },
      { id: "kind", label: t("Action"), value: (p) => t(kindLabel(p.action?.action.kind ?? "unknown")) },
      { id: "pr", label: t("Pull request"), value: (p) => (p.action?.action.number != null ? `${p.repo}#${p.action.action.number}` : p.repo) },
    ],
    pageSize: 25,
  });
  // Changes to the service's code and repositories to add, asked for in conversations.
  const requests = useQuery({ queryKey: ["chat", "requests"], queryFn: () => api.get<PendingRequest[]>("/api/chat/requests") });
  const bulk = useAct(async (ids: string[]) => {
    for (const id of ids) {
      const p = rows.find((r) => r.id === id);
      if (p?.action) watchAction(p.action_id, actionTitle(p.action.action.kind, p.action.action.number, t));
      await api.post(`/api/proposals/${id}/approve`, {});
    }
    return ids.length;
  }, PROPOSAL_KEYS);

  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  const { allCollapsed, allExpanded } = proposalCollapseState(collapsed, list.all);
  const groups = list.grouped ?? [["", list.visible] as [string, ProposalWithAction[]]];
  return (
    <>
      <PageHead
        title={t("Approvals")}
        sub={t("What the service wants to do and needs a person to approve. What you see is exactly what will be posted.")}
        actions={
          <button className="agent" onClick={() => agent.open()}>
            <Icon name="sparkles" />
            {t("Ask about these")}
          </button>
        }
      />
      {(requests.data ?? []).length > 0 && (
        <section className="stack" style={{ gap: 10, marginBottom: 16 }}>
          <strong className="small">{t("Requests from conversations")}</strong>
          {(requests.data ?? []).map((r) => (
            <RequestCard key={r.request.id} threadId={r.thread_id} request={r.request} askedBy={r.asked_by} />
          ))}
        </section>
      )}
      <Tabs tabs={tabs} active={tab} onChange={setTab} tour="inbox-tabs" />
      <ListToolbar
        list={list}
        placeholder={t("Search proposals")}
        beforeGroup={
          <>
            <button type="button" className="ghost" disabled={allCollapsed} onClick={() => setCollapsed((c) => collapseProposals(c, list.all))}>
              <Icon name="chevronRight" size={14} /> {t("Collapse all")}
            </button>
            <button type="button" className="ghost" disabled={allExpanded} onClick={() => setCollapsed((c) => expandProposals(c, list.all))}>
              <Icon name="chevronDown" size={14} /> {t("Expand all")}
            </button>
          </>
        }
      />
      <ErrorBox error={proposals.error || failed.error || bulk.error} />
      {(tab === "failed" ? failed.isLoading : proposals.isLoading) ? (
        <div className="card">
          <Skeleton rows={6} />
        </div>
      ) : !list.count ? (
        <div className="card">
          <CaughtUp>
            {list.filtering
              ? t("Nothing matches these filters.")
              : tab === "failed"
                ? t("No failed fix drafts.")
                : tab === "all"
                  ? t("Nothing waits for a decision.")
                  : t("No proposals wait for you.")}
          </CaughtUp>
        </div>
      ) : (
        <div className="stack">
          {groups.map(([group, items]) => (
            <Fragment key={group}>
              {group && (
                <div className="row" style={{ marginTop: 6 }}>
                  <h2>{group}</h2>
                  <span className="muted small">{items.length}</span>
                  {tab !== "failed" && (
                    <button className="ghost sm right" onClick={() => list.selectAll(items)}>
                      {t("Select all")}
                    </button>
                  )}
                </div>
              )}
              {groupThreadReplyProposals(items).map((entry) => {
                if (entry.kind === "thread_reply_batch") {
                  const batchCollapsed = entry.proposals.every((p) => collapsed.has(p.id));
                  return (
                    <ThreadReplyBatchCard
                      key={entry.key}
                      proposals={entry.proposals}
                      repo={entry.repo}
                      number={entry.number}
                      collapsed={batchCollapsed}
                      onToggleCollapse={() =>
                        setCollapsed((c) => (batchCollapsed ? expandProposals(c, entry.proposals) : collapseProposals(c, entry.proposals)))
                      }
                    />
                  );
                }
                const p = entry.proposal;
                return (
                  <ProposalCard
                    key={p.id}
                    proposal={p}
                    selected={tab === "failed" ? false : list.isSelected(p)}
                    onSelect={tab === "failed" ? undefined : () => list.toggle(p)}
                    collapsed={collapsed.has(p.id)}
                    onToggleCollapse={() => setCollapsed((c) => toggleProposalCollapsed(c, p.id))}
                  />
                );
              })}
            </Fragment>
          ))}
          {!list.grouped && list.pages > 1 && (
            <div className="row" style={{ justifyContent: "center" }}>
              <button className="sm" disabled={list.page === 0} onClick={() => list.setPage(list.page - 1)}>
                {t("Previous")}
              </button>
              <span className="small muted">
                {list.page + 1} / {list.pages}
              </span>
              <button className="sm" disabled={list.page >= list.pages - 1} onClick={() => list.setPage(list.page + 1)}>
                {t("Next")}
              </button>
            </div>
          )}
        </div>
      )}
      <BulkBar count={list.selected.length} onClear={list.clearSelection}>
        <button
          className="primary sm"
          disabled={bulk.isPending}
          onClick={() =>
            bulk.mutate(
              list.selected.filter((p) => p.state === "pending" && p.can_decide !== false).map((p) => p.id),
              {
                onSuccess: (n) => {
                  list.clearSelection();
                  toast({ title: `${n} ${t("proposals approved")}`, icon: "check" });
                },
              },
            )
          }
        >
          <Icon name="check" size={14} />
          {bulk.isPending ? t("Approving…") : `${t("Approve")} ${list.selected.length}`}
        </button>
      </BulkBar>
    </>
  );
}
