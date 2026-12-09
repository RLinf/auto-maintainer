# Copyright 2026 The RLinf Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Two-way Feishu Bot webhook (`/webhooks/feishu`), secure first-chat GitHub
identity binding (`/feishu/bind/{token}`), and Feishu group member auto-sync.

Once a Feishu user is bound to their GitHub identity, chatting with the bot
(either in 1-on-1 DM or via @mention in a group chat) has full parity with the
Web dashboard's "Ask the agent" (`web/chat.py`):
- Persists multi-turn conversation history in a real `ChatThread`
- Can inspect live records (`am-read`), memory, queue, and service settings
- Can execute permission-checked actions (`assign`, `schedule_merge`,
  `exclude_reviewer`, `preference`, `lesson`, `evaluate`, `review`, `change`,
  `governance`) and propose approval-gated actions (`run_ci`, `configure`,
  `improve`, `add_repo`, `label`, `comment`, `rerun`, `close`, ...)
- Strictly enforces the user's real GitHub permissions and `ConfigGate`; never
  bypasses approvals for self-improvement or settings changes.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import re
import secrets
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from ..domain.access import Grant
from ..domain.agents import AgentTask, TaskKind
from ..domain.dispatch import MemberDispatchProfile
from ..domain.ids import new_id
from ..domain.records import AuditEntry, ChatMessage, ChatThread
from ..domain.secrets import redact_secrets
from ..playbooks.dispatch_plan import load_digest_config
from ..playbooks.person_notes import load_notes, notes_block
from ..playbooks.prompts import schema_hint, untrusted
from ..service import Service
from .api import access_of, service_of, visible_repos
from .auth import SESSION_COOKIE, User, current_user
from .chat import (
    QUEUE_WORDS,
    SETTINGS_WORDS,
    ChatAnswer,
    _format_history_message,
    _guide,
    _settings_block,
    apply_chat_proposals,
    keep_session,
    run_chat_with_escalation,
    turn_route,
)
from .records import open_door, reading_line

log = logging.getLogger(__name__)

_MENTION_RE = re.compile(r"@_user_\d+\s*")
_SEEN_MAX = 500
_BIND_KEY = "feishu_bind:{token}"
_BIND_TTL_SECONDS = 15 * 60
_BIND_CMD_RE = re.compile(
    r"^(?:/?bind|绑定|关联)\s+@?([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))\s*$",
    re.IGNORECASE,
)
_SAFE_THREAD_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _strip_mentions(text: str) -> str:
    return _MENTION_RE.sub("", text or "").strip()


def _safe_thread_id(chat_type: str, chat_id: str, login: str) -> str:
    raw = (
        f"feishu_p2p_{chat_id or login}"
        if chat_type == "p2p"
        else f"feishu_grp_{chat_id or 'chat'}_{login}"
    )
    cleaned = _SAFE_THREAD_RE.sub("_", raw).strip("_")
    return cleaned[:120] or f"feishu_{login[:60]}"


def _reply_card(
    title: str,
    markdown: str,
    *,
    template: str = "blue",
    dashboard_url: str = "",
    dashboard_label: str = "",
    zh: bool = True,
) -> dict[str, Any]:
    body = markdown.strip()
    if dashboard_url:
        label = dashboard_label or ("打开控制台" if zh else "Open Dashboard")
        link = f"[{label}]({dashboard_url})"
        body = f"{body}\n\n{link}" if body else link
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": [{"tag": "markdown", "content": body or "(empty)"}],
    }


async def sync_feishu_chat_members(
    service: Service,
    repo: str,
    chat_id: str,
    *,
    actor: str = "system",
) -> dict[str, Any]:
    """Match recognizable Feishu group members to known repository GitHub logins.

    Only binds unambiguous matches (exact email prefix, exact login, or unique
    alias/UserRecord display name) for members who do not already have a Feishu
    ``open_id`` (``ou_...``) bound.
    """
    if service.a.feishu is None:
        return {
            "matched": [],
            "already_bound": 0,
            "unmatched": [],
            "total_members": 0,
        }
    cid = (chat_id or "").strip()
    if not cid:
        return {
            "matched": [],
            "already_bound": 0,
            "unmatched": [],
            "total_members": 0,
        }

    # Collect known GitHub logins and unambiguous display names for this repo
    known_logins: dict[str, str] = {}
    name_candidates: dict[str, set[str]] = {}

    def _register(login: str, display_name: str = "") -> None:
        lg = (login or "").strip()
        if not lg:
            return
        known_logins.setdefault(lg.lower(), lg)
        dn = (display_name or "").strip().lower()
        if dn:
            name_candidates.setdefault(dn, set()).add(known_logins[lg.lower()])

    if service.governance is not None:
        try:
            gov = await service.governance.load(repo)
            if gov is not None:
                for role in gov.governance.roles:
                    for m in role.members:
                        _register(m.login)
        except Exception:
            pass
    existing_profiles = await service.store.list_member_dispatch(repo)
    prof_by_low: dict[str, MemberDispatchProfile] = {}
    bound_oids: dict[str, str] = {}
    bound_emails: dict[str, str] = {}
    for prof in existing_profiles:
        _register(prof.login)
        prof_by_low[prof.login.lower()] = prof
        b = (prof.feishu_open_id or "").strip()
        if b.lower().startswith("ou_"):
            bound_oids[b.lower()] = prof.login
        elif "@" in b:
            bound_emails[b.lower()] = prof.login

    for a in await service.store.list_assignees(repo):
        _register(a.login)
    for pr in await service.store.list_snapshots(repo, open_only=False):
        _register(pr.author)
    for alias in await service.store.list_aliases():
        if alias.login.lower() in known_logins:
            _register(alias.login, alias.alias)
    for urec in await service.store.list_users():
        if urec.login.lower() in known_logins or repo in urec.permissions:
            _register(urec.login, urec.name)

    unique_names = {
        dn: next(iter(lgs)) for dn, lgs in name_candidates.items() if len(lgs) == 1
    }

    members = await service.a.feishu.list_chat_members(cid)
    matched: list[dict[str, str]] = []
    unmatched: list[dict[str, str]] = []
    already_bound = 0

    for mem in members:
        oid = str(mem.get("open_id") or "").strip()
        name = str(mem.get("name") or "").strip()
        if not oid:
            continue
        if oid.lower() in bound_oids:
            already_bound += 1
            continue

        info = await service.a.feishu.get_user_info(oid)
        email = str(info.get("email") or "").strip().lower()
        full_name = str(info.get("name") or name).strip()

        target_login: str | None = None
        via = ""
        if email and email in bound_emails:
            target_login = bound_emails[email]
            via = "email"
        elif email and email.split("@", 1)[0] in known_logins:
            target_login = known_logins[email.split("@", 1)[0]]
            via = "email_prefix"
        elif full_name and full_name.lower() in known_logins:
            target_login = known_logins[full_name.lower()]
            via = "login"
        elif full_name and full_name.lower() in unique_names:
            target_login = unique_names[full_name.lower()]
            via = "display_name"

        if not target_login:
            unmatched.append({"open_id": oid, "name": full_name or oid})
            continue

        cur = prof_by_low.get(target_login.lower())
        if cur is not None and (cur.feishu_open_id or "").lower().startswith("ou_"):
            already_bound += 1
            continue

        updated = (
            cur.model_copy(update={"feishu_open_id": oid})
            if cur is not None
            else MemberDispatchProfile(
                repo=repo, login=target_login, feishu_open_id=oid
            )
        )
        await service.store.save_member_dispatch(updated)
        prof_by_low[target_login.lower()] = updated
        bound_oids[oid.lower()] = target_login
        matched.append(
            {
                "login": target_login,
                "open_id": oid,
                "name": full_name,
                "via": via,
            }
        )

    if matched:
        await service.store.add_audit(
            AuditEntry(
                kind="dispatch",
                repo=repo,
                actor=actor,
                summary=f"synced {len(matched)} Feishu group member(s): "
                + ", ".join(f"@{m['login']}" for m in matched[:8]),
                data={"chat_id": cid, "matched": matched},
            )
        )
    return {
        "matched": matched,
        "already_bound": already_bound,
        "unmatched": unmatched,
        "total_members": len(members),
    }


async def resolve_feishu_sender(
    service: Service, open_id: str
) -> tuple[str | None, str, str]:
    """Resolve a Feishu ``open_id`` to a GitHub login via MemberDispatchProfile bindings.

    Matches either direct ``open_id`` (``ou_...``) or the user's Feishu email fetched
    from ``feishu.get_user_info(open_id)``. Returns ``(github_login, email, display_name)``.
    """
    oid = (open_id or "").strip()
    if not oid:
        return None, "", ""
    email = ""
    display_name = ""
    if service.a.feishu is not None:
        info = await service.a.feishu.get_user_info(oid)
        email = str(info.get("email") or "").strip().lower()
        display_name = str(info.get("name") or "").strip()

    targets = {oid.lower()}
    if email:
        targets.add(email)

    for rec in await service.store.list_repos():
        if not rec.active:
            continue
        for prof in await service.store.list_member_dispatch(rec.repo):
            bound = (prof.feishu_open_id or "").strip().lower()
            if bound and bound in targets:
                return prof.login, email, display_name
    return None, email, display_name


async def _create_bind_token(
    service: Service,
    *,
    open_id: str,
    claimed_login: str,
    email: str,
    name: str,
    chat_id: str,
    message_id: str,
    zh: bool,
) -> str:
    token = secrets.token_urlsafe(24)
    now = time.time()
    await service.store.set_state(
        _BIND_KEY.format(token=token),
        {
            "open_id": open_id,
            "claimed_login": claimed_login,
            "email": email,
            "name": name,
            "chat_id": chat_id,
            "message_id": message_id,
            "zh": zh,
            "created_at": now,
            "expires_at": now + _BIND_TTL_SECONDS,
        },
    )
    return token


async def _infer_repo(
    service: Service, repos: list[str], chat_id: str, text: str
) -> str | None:
    """Pick the most relevant repository for a Feishu message."""
    if not repos:
        return None
    low_text = (text or "").lower()
    for r in repos:
        if r.lower() in low_text or r.split("/")[-1].lower() in low_text:
            return r
    if chat_id:
        for r in repos:
            cfg = await load_digest_config(service.store, r)
            if str(cfg.get("chat_id") or "").strip() == chat_id:
                return r
    return repos[0]


async def _get_or_create_feishu_thread(
    service: Service,
    *,
    user: User,
    chat_type: str,
    chat_id: str,
    repo: str | None,
    zh: bool,
) -> ChatThread:
    tid = _safe_thread_id(chat_type, chat_id, user.login)
    existing = await service.store.get_thread(tid)
    if existing is not None:
        if repo and not existing.repo:
            existing.repo = repo
            await service.store.save_thread(existing)
        return existing
    title = (
        f"飞书{'私聊' if chat_type == 'p2p' else '群聊'} · {repo or 'auto-maintainer'}"
        if zh
        else f"Feishu {'DM' if chat_type == 'p2p' else 'group'} · {repo or 'auto-maintainer'}"
    )
    thread = ChatThread(
        id=tid,
        owner=user.login,
        repo=repo,
        title=title,
    )
    await service.store.save_thread(thread)
    return thread


async def handle_feishu_message(
    service: Service,
    door: Any,
    *,
    message_id: str,
    chat_id: str,
    sender_open_id: str,
    text: str,
    chat_type: str = "p2p",
) -> dict[str, Any]:
    """Process one incoming Feishu bot message, enforce permissions, and reply in Feishu."""
    if service.a.feishu is None:
        return {"ok": False, "reason": "feishu adapter disabled"}

    cleaned, removed = redact_secrets(_strip_mentions(text))
    if not cleaned:
        return {"ok": False, "reason": "empty message"}

    github_login, email, display_name = await resolve_feishu_sender(
        service, sender_open_id
    )
    active_repos = [r.repo for r in await service.store.list_repos() if r.active]
    default_repo = await _infer_repo(service, active_repos, chat_id, cleaned)
    dcfg = (
        await load_digest_config(service.store, default_repo)
        if default_repo
        else {"language": "zh", "reply_language": "auto"}
    )
    lang = str(dcfg.get("language") or "zh")
    rl = str(dcfg.get("reply_language") or "auto").lower()
    zh = (
        rl == "zh"
        or (rl == "auto" and lang.lower().startswith("zh"))
        or bool(re.search(r"[\u4e00-\u9fff]", cleaned))
    )
    base_url = (service.settings.base_url or "").rstrip("/")

    # Unbound Feishu user: offer secure 1-click GitHub identity binding (no spoofing!)
    if not github_login:
        m_bind = _BIND_CMD_RE.match(cleaned)
        claimed = m_bind.group(1) if m_bind else ""
        tok = await _create_bind_token(
            service,
            open_id=sender_open_id,
            claimed_login=claimed,
            email=email,
            name=display_name,
            chat_id=chat_id,
            message_id=message_id,
            zh=zh,
        )
        bind_path = f"/feishu/bind/{tok}"
        bind_url = f"{base_url}{bind_path}" if base_url else bind_path
        if claimed:
            msg = (
                f"收到你关联 GitHub 账号 **@{claimed}** 的请求。为确保权限安全、防止冒充，"
                f"请点击下方一次性链接使用你的 GitHub 账号确认绑定（15 分钟内有效）。\n\n"
                f"绑定完成后，你就可以在飞书单聊或群里直接操作所有你拥有权限的功能（PR 分配、CI/Merge 调度、配置修改、提交改进等）。"
                if zh
                else f"Got your request to bind GitHub account **@{claimed}**. To prevent spoofing, "
                f"click the one-time verification link below while signed in with GitHub (valid for 15 minutes)."
            )
            btn_label = (
                f"一键确认绑定 @{claimed}" if zh else f"Verify & bind @{claimed}"
            )
        else:
            msg = (
                "你好！这是我们第一次对话，我还没有将你的飞书账号与 GitHub 身份关联。\n\n"
                "关联后，你在飞书里（单聊或群聊）将拥有与控制台「询问智能体」完全一致的能力："
                "管理 PR 分配、调度 CI 与 PR Merge、修改你有权限的配置、提出系统改进等。\n\n"
                "**请选择以下任一方式完成安全绑定（15 分钟内有效）：**\n"
                "1. 直接点击下方链接登录确认（推荐、无需手动填 open_id）；\n"
                "2. 或回复 `绑定 你的GitHub用户名`（例如 `绑定 alice`）获取专属确认链接。"
                if zh
                else "Hi! Before I can run permission-checked actions for you, let's securely link your Feishu account to your GitHub identity.\n\n"
                "**Two quick ways (valid for 15 minutes):**\n"
                "1. Click the one-time link below while signed into auto-maintainer;\n"
                "2. Or reply `bind <your-github-login>` (e.g. `bind alice`)."
            )
            btn_label = "一键关联我的 GitHub 身份" if zh else "Link my GitHub identity"
        card = _reply_card(
            "auto-maintainer · 关联 GitHub 身份"
            if zh
            else "auto-maintainer · Link GitHub Identity",
            msg,
            template="orange",
            dashboard_url=bind_url,
            dashboard_label=btn_label,
            zh=zh,
        )
        await _send_reply(service, message_id, chat_id, card)
        return {
            "ok": True,
            "bound": False,
            "bind_token": tok,
            "claimed_login": claimed,
            "reply": msg,
        }

    user = User(login=github_login)
    repos = await visible_repos(service, user)
    target_repo = await _infer_repo(service, repos, chat_id, cleaned)

    # Check Grant.DISCUSS
    can_discuss = (
        (await access_of(service, user, target_repo)).can(Grant.DISCUSS)
        if target_repo
        else await service.access_anywhere(user.login, Grant.DISCUSS)
    )
    if not can_discuss:
        msg = (
            f"@{github_login} 当前角色没有与智能体对话的权限（`discuss`），请联系仓库维护者或管理员开启。"
            if zh
            else f"@{github_login} does not have the `discuss` permission to chat with auto-maintainer."
        )
        card = _reply_card(
            "auto-maintainer · 权限不足"
            if zh
            else "auto-maintainer · Permission Denied",
            msg,
            template="red",
            zh=zh,
        )
        await _send_reply(service, message_id, chat_id, card)
        return {"ok": False, "bound": True, "reason": "no discuss grant"}

    base_route = service.settings.routing.get("chat")
    if base_route is None:
        return {"ok": False, "reason": "no chat route configured"}

    # Persist into a real ChatThread for multi-turn memory + Web dashboard card approval!
    thread = await _get_or_create_feishu_thread(
        service,
        user=user,
        chat_type=chat_type,
        chat_id=chat_id,
        repo=target_repo,
        zh=zh,
    )
    await service.store.add_message(
        ChatMessage(
            thread_id=thread.id,
            role="user",
            author=user.login,
            text=cleaned,
        )
    )
    history = await service.store.list_messages(thread.id)
    recent_history = [m for m in history[-16:] if not m.error]
    recent_user_text = " ".join(m.text for m in recent_history[-3:] if m.role == "user")

    queue_block = ""
    settings_block = ""
    left_out: list[str] = []
    if QUEUE_WORDS.search(recent_user_text):
        queue: list[str] = []
        for name in repos[:10]:
            if not (await access_of(service, user, name)).can(Grant.SEE_SCORES):
                continue
            for ev in (await service.store.list_evaluations(name))[:15]:
                queue.append(
                    f"{name}#{ev.number} [{ev.tier} {ev.total}] {ev.title} — {ev.summary}"
                )
        queue_block = "Review queue (internal):\n" + ("\n".join(queue) or "(empty)")
    else:
        left_out.append("the review queue (`am-read /api/prs`)")

    if SETTINGS_WORDS.search(recent_user_text):
        settings_block = await _settings_block(service, user)
    else:
        left_out.append("the service settings (`am-read /api/settings`)")

    memory_index = await service.knowledge.memory_index(target_repo)

    reply_lang_line = (
        "Reply in Simplified Chinese (简体中文) unless the user explicitly asks for another language."
        if rl == "zh"
        else "Reply in English unless the user explicitly asks for another language."
        if rl == "en"
        else "Reply in the same language the user writes in."
    )
    guide_text = await _guide(service)
    prompt = "\n\n".join(
        part
        for part in [
            f"You are auto-maintainer responding inside Feishu ({'1-on-1 DM' if chat_type == 'p2p' else 'group chat'}) "
            f"to @{user.login} (managed repositories visible to them: {', '.join(repos) or 'none'}; "
            f"default repository for this chat: {target_repo or 'none'}). "
            f"{reply_lang_line} "
            "You have the EXACT same capabilities as the dashboard's 'Ask the agent' assistant, governed by the user's real permissions. "
            "Keep your reply concise and scannable in Feishu Markdown. "
            "Put any requested state change in `proposals`: "
            "assign (add/remove/replace PR or issue assignees — runs at once if permitted), "
            "schedule_merge (arm/unarm/reorder PRs on the Merge Schedule — runs at once if permitted), "
            "exclude_reviewer (exclude/re-enable members in review recommendations — maintainer-gated), "
            "run_ci (schedule/start CI on an open PR and optionally notify Feishu — proposes an approval card), "
            "review / evaluate / change (code change or new PR via agent, never pushed without approval) / governance (edit People record), "
            "configure (draft repository profile or service settings YAML diff for approval), "
            "lesson (repository rule) / preference (personal note), "
            "add_repo (onboard a repository — waits on a request card), "
            "improve (change to auto-maintainer's own code — waits on a request card for approval on the dashboard), "
            "or label / comment / rerun / request_reviewers / nudge / close. "
            "Never invent data: use `am-read /api/...` to inspect PRs, dispatch, merge schedule, mainlines, CI, or settings when needed. "
            "Internal priority scores are private when posting to GitHub.",
            guide_text,
            reading_line(user.login),
            notes_block(await load_notes(service.store, user.login), "conversations"),
            f"Memory index:\n{memory_index or '(empty)'}",
            queue_block,
            settings_block,
            "Not in this message, since the question does not seem to need them: "
            + " and ".join(left_out)
            + "; read them when it does."
            if left_out
            else "",
            untrusted(
                "feishu.history",
                "\n".join(
                    _format_history_message(service, thread.id, m)
                    for m in recent_history
                ),
                20_000,
            ),
            schema_hint(ChatAnswer.model_json_schema()),
        ]
        if part
    )

    workdir = service.settings.scratch_dir / "feishu-chat" / thread.id
    workdir.mkdir(parents=True, exist_ok=True)
    run_id = new_id("feishu")
    route, resume = await turn_route(service, user.login, thread, base_route)
    token, door_env = await open_door(door, user.login)
    try:
        task = AgentTask(
            kind=TaskKind.CHAT,
            prompt=prompt,
            workdir=workdir,
            output_schema=ChatAnswer.model_json_schema(),
            resume_session=resume if thread.session else None,
            job_id=run_id,
            requested_by=user.login,
            records_token=token,
            env=door_env,
        )
        result, esc_meta = await run_chat_with_escalation(
            service,
            task,
            route,
            latest_user_text=cleaned,
            agent_pinned=bool(thread.agent),
        )
    finally:
        door.revoke(token)

    if not result.ok or result.structured is None:
        err, _ = redact_secrets(str(result.error or "agent failed"))
        msg = f"处理消息时出错：{err}" if zh else f"Failed to handle message: {err}"
        await service.store.add_message(
            ChatMessage(
                thread_id=thread.id,
                role="assistant",
                text=msg,
                run_id=run_id,
                error=True,
            )
        )
        card = _reply_card(
            "auto-maintainer", msg, template="red", dashboard_url=base_url, zh=zh
        )
        await _send_reply(service, message_id, chat_id, card)
        return {"ok": False, "bound": True, "thread_id": thread.id, "error": err}

    answer = ChatAnswer.model_validate(result.structured)
    # Fill default repo when omitted for repo-scoped actions
    filled_proposals = []
    for p in answer.proposals:
        if (
            not p.repo
            and target_repo
            and p.kind not in ("improve", "preference", "configure", "add_repo")
        ):
            filled_proposals.append(p.model_copy(update={"repo": target_repo}))
        else:
            filled_proposals.append(p)
    answer = answer.model_copy(update={"proposals": filled_proposals})

    applied = await apply_chat_proposals(
        service,
        user,
        thread.id,
        answer,
        repos,
        agent=thread.agent,
        removed=removed,
    )
    created_proposals = applied["created"]
    changes = applied["changes"]
    jobs = applied["jobs"]
    requests_list = applied["requests"]
    notes = applied["notes"]
    if esc_meta.get("escalated"):
        esc_reason = str(esc_meta.get("reason") or "")
        notes.append(
            f"🧠 已自动升级至深度思考模式（{esc_reason}）"
            if zh
            else f"🧠 Escalated to deep reasoning model ({esc_reason})"
        )
    denied = any("Permission denied" in n for n in notes)

    keep_session(thread, result)
    await service.store.save_thread(thread)

    reply_text = (
        "\n\n".join([answer.reply.strip(), *notes]) if notes else answer.reply.strip()
    )
    await service.store.add_message(
        ChatMessage(
            thread_id=thread.id,
            role="assistant",
            text=reply_text or ("已完成。" if zh else "Done."),
            proposals=created_proposals,
            changes=changes,
            jobs=jobs,
            requests=requests_list,
            run_id=run_id,
        )
    )

    reply_parts = [answer.reply.strip()] if answer.reply.strip() else []
    if notes:
        reply_parts.append("\n".join(f"- {n}" for n in notes))

    thread_url = f"{base_url}/chat?thread={thread.id}" if base_url else ""
    if created_proposals:
        link = f"：[前往确认]({thread_url or f'{base_url}/inbox'})" if base_url else ""
        reply_parts.append(
            f"📋 已生成 **{len(created_proposals)}** 项待审批操作{link}"
            if zh
            else f"📋 Created **{len(created_proposals)}** proposal(s) awaiting approval{link}"
        )
    if changes:
        link = (
            f"：[查看 Diff 并应用]({thread_url or f'{base_url}/memory'})"
            if base_url
            else ""
        )
        reply_parts.append(
            f"⚙️ 已起草 **{len(changes)}** 项配置/规则变更{link}"
            if zh
            else f"⚙️ Drafted **{len(changes)}** settings/lesson change(s){link}"
        )
    if requests_list:
        kinds = ", ".join(r.kind for r in requests_list)
        link = f"：[前往点击批准启动]({thread_url})" if thread_url else ""
        reply_parts.append(
            f"🚀 已创建请求卡片（`{kinds}`）{link}"
            if zh
            else f"🚀 Created request card(s) (`{kinds}`){link}"
        )
    if jobs:
        link = f"：[查看执行进度]({thread_url})" if thread_url else ""
        reply_parts.append(
            f"🔧 已在后台启动 **{len(jobs)}** 项智能体任务{link}"
            if zh
            else f"🔧 Started **{len(jobs)}** background agent job(s){link}"
        )

    full_md = "\n\n".join(reply_parts) or ("已完成。" if zh else "Done.")
    dash = thread_url or (
        f"{base_url}/roadmap?repo={target_repo}&tab=dispatch"
        if (base_url and target_repo)
        else base_url
    )
    dash_label = (
        "在控制台继续对话 / 审批卡片"
        if (thread_url and zh)
        else "Open thread in Dashboard"
        if thread_url
        else ""
    )
    card = _reply_card(
        f"auto-maintainer · {target_repo}" if target_repo else "auto-maintainer",
        full_md,
        template="orange" if denied else "blue",
        dashboard_url=dash,
        dashboard_label=dash_label,
        zh=zh,
    )
    await _send_reply(service, message_id, chat_id, card)
    return {
        "ok": True,
        "bound": True,
        "login": github_login,
        "thread_id": thread.id,
        "proposals": created_proposals,
        "changes": changes,
        "jobs": jobs,
        "requests": [r.model_dump(mode="json") for r in requests_list],
        "notes": notes,
        "reply": full_md,
    }


async def _send_reply(
    service: Service, message_id: str, chat_id: str, card: dict[str, Any]
) -> None:
    if service.a.feishu is None:
        return
    try:
        if message_id and await service.a.feishu.reply_message(message_id, card):
            return
    except Exception:
        log.warning(
            "feishu reply_message failed; falling back to send_card", exc_info=True
        )
    if chat_id:
        try:
            await service.a.feishu.send_card(card, chat_id=chat_id)
        except Exception:
            log.warning("feishu send_card fallback failed", exc_info=True)


def _bind_page(title: str, body_html: str) -> HTMLResponse:
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>{html.escape(title)} · auto-maintainer</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f5f7fb; color: #1f2329; margin: 0; padding: 32px 16px; }}
    .card {{ max-width: 480px; margin: 40px auto; background: #fff; border: 1px solid #e5e6eb; border-radius: 12px; padding: 28px; box-shadow: 0 4px 16px rgba(15,23,42,.06); }}
    h1 {{ font-size: 1.2rem; margin: 0 0 12px; }}
    p {{ font-size: .95rem; line-height: 1.6; color: #4e5969; margin: 0 0 16px; }}
    code {{ background: #f2f3f5; padding: 2px 6px; border-radius: 4px; font-size: .88em; }}
    .btn {{ display: inline-block; background: #4f46e5; color: #fff; border: none; border-radius: 8px; padding: 10px 18px; font-size: .95rem; font-weight: 600; text-decoration: none; cursor: pointer; }}
    .btn:hover {{ background: #4338ca; }}
    .warn {{ background: #fff7ed; border: 1px solid #fed7aa; color: #9a3412; padding: 10px 12px; border-radius: 8px; font-size: .88rem; margin-bottom: 16px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    {body_html}
  </div>
</body>
</html>"""
    return HTMLResponse(page)


def build_router() -> APIRouter:
    r = APIRouter()
    seen_order: deque[str] = deque()
    seen_set: set[str] = set()
    bg_tasks: set[asyncio.Task[Any]] = set()

    def _mark_seen(key: str) -> bool:
        if not key:
            return False
        if key in seen_set:
            return True
        seen_set.add(key)
        seen_order.append(key)
        while len(seen_order) > _SEEN_MAX:
            seen_set.discard(seen_order.popleft())
        return False

    @r.get("/feishu/bind/{token}", response_class=HTMLResponse)
    async def feishu_bind_page(request: Request, token: str) -> HTMLResponse:
        """One-time confirmation page linking a Feishu user to their signed-in GitHub login."""
        service = service_of(request)
        rec = await service.store.get_state(_BIND_KEY.format(token=token))
        if not isinstance(rec, dict) or float(rec.get("expires_at") or 0) < time.time():
            return _bind_page(
                "链接已失效",
                "<p>该飞书身份绑定链接已过期或已被使用。请回到飞书重新向机器人发送任意消息获取新链接。</p>"
                '<a class="btn" href="/">打开控制台</a>',
            )
        sessions = request.app.state.sessions
        sess = sessions.verify(request.cookies.get(SESSION_COOKIE))
        if sess is None:
            return _bind_page(
                "请先登录 GitHub",
                "<p>为了验证你的 GitHub 身份并防止权限冒充，请先在 auto-maintainer 控制台完成 GitHub 登录，然后再刷新本页面点击确认绑定。</p>"
                '<a class="btn" href="/">前往控制台登录</a>',
            )
        login = str(sess.get("login") or "")
        claimed = str(rec.get("claimed_login") or "")
        feishu_name = str(
            rec.get("name") or rec.get("email") or rec.get("open_id") or ""
        )
        warn = ""
        if claimed and claimed.lower() != login.lower():
            warn = (
                f'<div class="warn">提示：你在飞书中填写的是 <code>@{html.escape(claimed)}</code>，'
                f"但当前浏览器登录的 GitHub 账号是 <code>@{html.escape(login)}</code>。"
                f"确认后将绑定到当前登录账号 <code>@{html.escape(login)}</code>。</div>"
            )
        return _bind_page(
            "确认关联飞书与 GitHub 身份",
            f"{warn}"
            f"<p>飞书账号：<code>{html.escape(feishu_name)}</code><br/>"
            f"GitHub 身份：<code>@{html.escape(login)}</code></p>"
            f"<p>确认后，你在飞书单聊或群里向机器人发消息时，将自动按 <code>@{html.escape(login)}</code> "
            "的仓库角色与权限执行操作。</p>"
            f'<form method="post" action="/feishu/bind/{html.escape(token)}">'
            f'<input type="hidden" name="token" value="{html.escape(token)}" />'
            f'<button type="submit" class="btn">确认绑定到 @{html.escape(login)}</button>'
            "</form>",
        )

    @r.post("/feishu/bind/{token}", response_class=HTMLResponse)
    async def feishu_bind_confirm(
        request: Request, token: str, user: User = Depends(current_user)
    ) -> HTMLResponse:
        """Bind the signed-in GitHub user to the Feishu open_id from the one-time token."""
        service = service_of(request)
        key = _BIND_KEY.format(token=token)
        rec = await service.store.get_state(key)
        if not isinstance(rec, dict) or float(rec.get("expires_at") or 0) < time.time():
            raise HTTPException(410, "Feishu binding link expired or already used")
        open_id = str(rec.get("open_id") or "").strip()
        if not open_id:
            raise HTTPException(400, "missing Feishu open_id")
        # Consume token immediately (one-time use)
        await service.store.set_state(key, None)

        repos = await visible_repos(service, user)
        if not repos:
            repos = [r.repo for r in await service.store.list_repos() if r.active]
        bound_repos: list[str] = []
        for repo in repos:
            existing = {
                p.login.lower(): p
                for p in await service.store.list_member_dispatch(repo)
            }
            cur = existing.get(user.login.lower())
            updated = (
                cur.model_copy(update={"feishu_open_id": open_id})
                if cur is not None
                else MemberDispatchProfile(
                    repo=repo, login=user.login, feishu_open_id=open_id
                )
            )
            await service.store.save_member_dispatch(updated)
            bound_repos.append(repo)

        await service.store.add_audit(
            AuditEntry(
                kind="feishu_bind",
                repo=bound_repos[0] if bound_repos else None,
                actor=user.login,
                summary=f"linked Feishu open_id {open_id} to @{user.login} across {len(bound_repos)} repo(s)",
                data={"repos": bound_repos},
            )
        )

        # Notify the user right back in Feishu
        zh = bool(rec.get("zh", True))
        ok_msg = (
            f"✅ 已成功关联你的 GitHub 身份 **@{user.login}**（覆盖 {len(bound_repos)} 个仓库）！\n\n"
            "现在可以直接在这里发消息，让我帮你管理 PR 分配、调度 CI / Merge、修改有权限的配置或提出系统改进。"
            if zh
            else f"✅ Linked your Feishu account to **@{user.login}** across {len(bound_repos)} repo(s)!\n\n"
            "You can now chat right here to manage PRs, schedule CI/merges, update permitted settings, or propose improvements."
        )
        card = _reply_card(
            "auto-maintainer · 绑定成功" if zh else "auto-maintainer · Account Linked",
            ok_msg,
            template="green",
            dashboard_url=(service.settings.base_url or "").rstrip("/"),
            zh=zh,
        )
        if service.a.feishu is not None:
            try:
                await service.a.feishu.send_user_card(open_id, card)
            except Exception:
                await _send_reply(
                    service,
                    str(rec.get("message_id") or ""),
                    str(rec.get("chat_id") or ""),
                    card,
                )

        return _bind_page(
            "绑定成功",
            f"<p>已成功将你的飞书账号关联到 GitHub 身份 <code>@{html.escape(user.login)}</code>。</p>"
            "<p>现在可以回到飞书直接与 auto-maintainer 机器人对话了！</p>"
            '<a class="btn" href="/">返回控制台</a>',
        )

    @r.post("/webhooks/feishu")
    async def feishu_webhook(request: Request) -> dict[str, Any]:
        """Feishu Event Subscription callback (URL verification + im.message.receive_v1)."""
        service = service_of(request)
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(400, "invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "invalid payload")

        if (
            "encrypt" in payload
            and "event" not in payload
            and "challenge" not in payload
        ):
            raise HTTPException(
                400,
                "Encrypted Feishu callbacks are not enabled; disable Encrypt Key in Feishu Event Subscription.",
            )

        # Verify FEISHU_VERIFICATION_TOKEN when configured on the host
        expected = ""
        if service.a.secrets is not None:
            expected = (
                await service.a.secrets.get("FEISHU_VERIFICATION_TOKEN") or ""
            ).strip()
        header = (
            payload.get("header") if isinstance(payload.get("header"), dict) else {}
        )
        got_token = str(header.get("token") or payload.get("token") or "").strip()
        if expected and not hmac.compare_digest(expected, got_token):
            raise HTTPException(403, "invalid Feishu verification token")

        # 1. URL verification handshake
        if payload.get("type") == "url_verification" or "challenge" in payload:
            return {"challenge": str(payload.get("challenge") or "")}

        # 2. Event callback v2.0
        event_type = str(header.get("event_type") or "")
        if event_type != "im.message.receive_v1":
            return {"code": 0, "ignored": event_type or "unknown"}

        event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        if sender.get("sender_type") not in (None, "user"):
            return {"code": 0, "ignored": "non-user"}
        sender_id = (
            sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
        )
        sender_open_id = str(sender_id.get("open_id") or "").strip()

        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        message_id = str(message.get("message_id") or "").strip()
        event_id = str(header.get("event_id") or message_id).strip()
        if _mark_seen(event_id):
            return {"code": 0, "duplicate": True}

        if str(message.get("message_type") or "") != "text":
            return {"code": 0, "ignored": "non-text"}

        chat_id = str(message.get("chat_id") or "").strip()
        chat_type = str(message.get("chat_type") or "p2p").strip()
        mentions = (
            message.get("mentions") if isinstance(message.get("mentions"), list) else []
        )
        try:
            content_obj = json.loads(str(message.get("content") or "{}"))
            raw_text = str(content_obj.get("text") or "")
        except Exception:
            raw_text = ""

        # In group chats, only respond when the bot is @mentioned or prefixed with /am
        if (
            chat_type == "group"
            and not mentions
            and not raw_text.lstrip().lower().startswith(("/am", "am "))
        ):
            return {"code": 0, "ignored": "group message without mention"}

        door = request.app.state.records

        async def _run_bg() -> None:
            try:
                await handle_feishu_message(
                    service,
                    door,
                    message_id=message_id,
                    chat_id=chat_id,
                    sender_open_id=sender_open_id,
                    text=raw_text,
                    chat_type=chat_type,
                )
            except Exception:
                log.warning("feishu bot turn failed for %s", message_id, exc_info=True)

        task = asyncio.create_task(_run_bg())
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return {"code": 0, "accepted": True}

    return r
