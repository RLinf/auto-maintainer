// Conversations: personal threads and shared permission-isolated group rooms.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { agentName } from "../agentPicker";
import { api, type ChatThread } from "../api";
import { Conversation } from "../agent";
import { ErrorBox, relative } from "../components";
import { useMe, useRepos } from "../data";
import { useT } from "../i18n";
import { Icon } from "../icons";
import { Skeleton } from "../ui";

export default function ChatPage() {
  const t = useT();
  const client = useQueryClient();
  const { threadId } = useParams();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const threads = useQuery({
    queryKey: ["chat", "threads"],
    queryFn: () => api.get<ChatThread[]>("/api/chat/threads"),
  });
  const repos = useRepos();
  const me = useMe();
  const canSeeFeishu = me.data?.can_see_feishu !== false;
  const [filter, setFilter] = useState("");
  const [creatingGroup, setCreatingGroup] = useState(false);
  const [groupTitle, setGroupTitle] = useState("");
  const [groupRepo, setGroupRepo] = useState("");
  const [groupFeishuCid, setGroupFeishuCid] = useState("");
  // A conversation started here keeps its view when its thread is created, so its
  // first answer shows as it comes (and can be stopped); New conversation starts afresh.
  const [born, setBorn] = useState<string | null>(null);
  const [fresh, setFresh] = useState(0);

  // Support /chat?thread=<id> deep links (e.g., from Feishu cards)
  useEffect(() => {
    const qThread = searchParams.get("thread");
    if (!threadId && qThread) {
      navigate(`/chat/${qThread}`, { replace: true });
    }
  }, [threadId, searchParams, navigate]);

  const createGroup = useMutation({
    mutationFn: () =>
      api.post<ChatThread>("/api/chat/threads", {
        kind: "group",
        title: groupTitle.trim(),
        repo: groupRepo || null,
        feishu_chat_id: canSeeFeishu ? groupFeishuCid.trim() || null : null,
      }),
    onSuccess: (created) => {
      setCreatingGroup(false);
      setGroupTitle("");
      setGroupFeishuCid("");
      void client.invalidateQueries({ queryKey: ["chat", "threads"] });
      navigate(`/chat/${created.id}`);
    },
  });

  const allSorted = [...(threads.data ?? [])]
    .sort((a, b) => b.created_at.localeCompare(a.created_at))
    .filter((th) =>
      `${th.title} ${th.repo ?? ""} ${th.feishu_chat_id ?? ""}`
        .toLowerCase()
        .includes(filter.toLowerCase()),
    );
  const groupRows = allSorted.filter((th) => th.kind === "group");
  const directRows = allSorted.filter((th) => th.kind !== "group");
  const current = threads.data?.find((th) => th.id === threadId);
  const context = current?.repo
    ? { page: "repository", repo: current.repo, number: null, label: current.repo }
    : { page: "chat", repo: null, number: null, label: t("Conversations") };

  return (
    <div className="chat">
      <aside className="card stack" style={{ padding: 12, gap: 8, alignSelf: "start" }}>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <button
            className="primary sm"
            style={{ flex: "1 1 110px" }}
            onClick={() => {
              setFresh((n) => n + 1);
              setCreatingGroup(false);
              navigate("/chat");
            }}
          >
            <Icon name="plus" size={13} />
            {t("New conversation")}
          </button>
          <button
            type="button"
            className="sm"
            style={{ flex: "1 1 100px" }}
            onClick={() => setCreatingGroup((v) => !v)}
          >
            <Icon name="users" size={13} />
            {t("New group chat")}
          </button>
        </div>

        {creatingGroup && (
          <div className="stack" style={{ gap: 6, padding: "8px 10px", borderRadius: 8, background: "var(--surface-2, rgba(127,127,127,0.08))" }}>
            <input
              placeholder={t("Group chat name (e.g. RLinf Release Room)")}
              value={groupTitle}
              onChange={(e) => setGroupTitle(e.target.value)}
            />
            <select value={groupRepo} onChange={(e) => setGroupRepo(e.target.value)}>
              <option value="">{t("All repositories")}</option>
              {(repos.data ?? []).map((r) => (
                <option key={r.repo} value={r.repo}>
                  {r.repo}
                </option>
              ))}
            </select>
            {canSeeFeishu && (
              <input
                className="mono"
                placeholder={t("Optional Feishu group chat_id (oc_...)")}
                value={groupFeishuCid}
                onChange={(e) => setGroupFeishuCid(e.target.value)}
              />
            )}
            <div className="row" style={{ gap: 6 }}>
              <button
                type="button"
                className="primary sm"
                disabled={createGroup.isPending}
                onClick={() => createGroup.mutate()}
              >
                {createGroup.isPending ? t("Creating…") : t("Create group")}
              </button>
              <button type="button" className="ghost sm" onClick={() => setCreatingGroup(false)}>
                {t("Cancel")}
              </button>
            </div>
            <ErrorBox error={createGroup.error} />
          </div>
        )}

        <label className="search" style={{ minWidth: 0, width: "100%", flex: "none" }}>
          <Icon name="search" />
          <input placeholder={t("Search conversations")} value={filter} onChange={(e) => setFilter(e.target.value)} />
        </label>
        <ErrorBox error={threads.error} />
        <div className="thread-list" style={{ maxHeight: "64vh", overflowY: "auto" }}>
          {threads.isLoading ? (
            <Skeleton rows={4} />
          ) : (
            <>
              {groupRows.length > 0 && (
                <>
                  <div className="small muted" style={{ padding: "4px 6px", fontWeight: 600 }}>
                    {t("Group chats")} ({groupRows.length})
                  </div>
                  {groupRows.map((th) => (
                    <Link key={th.id} to={`/chat/${th.id}`} className={th.id === threadId ? "active" : ""}>
                      <div className="row" style={{ gap: 6, alignItems: "center", flexWrap: "nowrap" }}>
                        <span className="truncate" style={{ fontWeight: 540, flex: 1 }}>
                          {th.title || t("Group chat")}
                        </span>
                        {th.feishu_chat_id && <span className="pill">{t("Feishu")}</span>}
                      </div>
                      <div className="muted small">
                        {th.repo ?? t("all repositories")} · {relative(th.created_at)}
                      </div>
                    </Link>
                  ))}
                  {directRows.length > 0 && (
                    <div className="small muted" style={{ padding: "8px 6px 4px", fontWeight: 600 }}>
                      {t("My conversations")}
                    </div>
                  )}
                </>
              )}
              {directRows.map((th) => (
                <Link key={th.id} to={`/chat/${th.id}`} className={th.id === threadId ? "active" : ""}>
                  <div className="truncate" style={{ fontWeight: 520 }}>
                    {th.title || t("Untitled")}
                  </div>
                  <div className="muted small">
                    {th.repo ?? t("all repositories")}
                    {(th.agent ?? th.runtime) ? ` · ${agentName(th.agent ?? th.runtime)}` : ""} · {relative(th.created_at)}
                  </div>
                </Link>
              ))}
            </>
          )}
          {!threads.isLoading && !allSorted.length && <span className="small muted">{t("No conversations yet.")}</span>}
        </div>
      </aside>
      <section className="card flush convo">
        <Conversation
          key={threadId && threadId !== born ? threadId : `new-${fresh}`}
          threadId={threadId ?? null}
          thread={current ?? null}
          liveRun={current?.live_run ?? null}
          context={context}
          onThread={(id) => {
            setBorn(id);
            navigate(`/chat/${id}`, { replace: true });
          }}
        />
      </section>
    </div>
  );
}
