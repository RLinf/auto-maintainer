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

"""Proactive Feishu DM notifications for important service lifecycle events.

Runs in the ``io`` pool with zero agent calls and honors each recipient's
personal ``FeishuUserPrefs`` (Settings -> Feishu):
- PR review / follow-up / fix / conflict-merge / reproduction / CI root-cause finished or failed
- Self-improvement completed (PR opened with link) or failed
- Running agent asked a question waiting for a person
- Important system notices: scheduled PR merged, action failed, missing GitHub scopes
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, ClassVar, Literal

from ..domain.actions import ActionKind
from ..domain.ci_notify import (
    ci_notify_key,
    is_flaky_or_retry_merge_alert,
    is_held_fork_stalled_alert,
)
from ..domain.events import Event, EventKind
from ..domain.feishu_prefs import (
    FeishuUserPrefs,
    allows_notification,
    build_proactive_card,
    feishu_chat_url,
    feishu_mention,
    feishu_pr_url,
    feishu_user_prefs_key,
    parse_feishu_user_prefs,
    pref_is_zh,
)
from ..domain.ports import Store
from ..domain.records import JobStatus
from ..domain.secrets import redact_secrets
from .base import Playbook, PlaybookContext, PlaybookResult
from .dispatch_plan import load_digest_config, resolve_feishu_group_target

log = logging.getLogger(__name__)

_MERGE_PROBLEM_EVENTS = frozenset({"merge.failed", "merge.stalled", "merge.blocked"})
GROUP_MERGE_ALERT_COOLDOWN_SECONDS = 2 * 3600


def _group_merge_alert_key(repo: str, number: int) -> str:
    return f"feishu-group-merge-alert:{repo}#{number}"


_REVIEW_WORK_PLAYBOOKS = frozenset(
    {
        "review",
        "followup",
        "fix",
        "fix_ci",
        "merge_base",
        "reproduce",
        "ci_root_cause",
    }
)

_PLAYBOOK_LABEL_ZH: dict[str, str] = {
    "review": "PR 评审",
    "followup": "PR 跟进评审",
    "fix": "PR 智能体修复",
    "fix_ci": "PR CI 修复",
    "merge_base": "基准分支合并/解冲突",
    "reproduce": "测试机复现",
    "ci_root_cause": "CI 根因分析",
    "self_improve": "系统自我改进",
}

_PLAYBOOK_LABEL_EN: dict[str, str] = {
    "review": "PR review",
    "followup": "PR follow-up review",
    "fix": "PR agent fix",
    "fix_ci": "PR CI fix",
    "merge_base": "Base merge / conflict resolution",
    "reproduce": "Lab reproduction",
    "ci_root_cause": "CI root-cause analysis",
    "self_improve": "Self-improvement",
}


async def load_user_feishu_prefs(store: Store, login: str) -> FeishuUserPrefs:
    raw = await store.get_state(feishu_user_prefs_key(login))
    return parse_feishu_user_prefs(raw)


async def resolve_user_feishu_target(
    store: Store,
    login: str,
    *,
    repo_hint: str | None = None,
    today_iso: str = "",
) -> tuple[str, bool]:
    """Return ``(feishu_open_id_or_email, is_ooo)`` for ``login`` across active repos."""
    low = (login or "").strip().lower()
    if not low:
        return "", False
    repos: list[str] = []
    if repo_hint:
        repos.append(repo_hint)
    for rec in await store.list_repos():
        if rec.active and rec.repo not in repos:
            repos.append(rec.repo)

    target = ""
    is_ooo = False
    for repo in repos:
        for prof in await store.list_member_dispatch(repo):
            if prof.login.lower() != low:
                continue
            val = (prof.feishu_open_id or "").strip()
            if val.lower().startswith("ou_") or (val and not target):
                target = val
            if today_iso and prof.ooo_until and prof.ooo_until >= today_iso:
                is_ooo = True
    return target, is_ooo


async def _send_to_users(
    ctx: PlaybookContext,
    logins: list[str],
    category: Literal[
        "review_done",
        "self_improve",
        "agent_question",
        "ci_alerts",
        "assign",
        "daily_reminder",
        "system_alerts",
    ],
    build_card: Any,
    *,
    repo_hint: str | None = None,
) -> list[str]:
    """Send a localized Feishu DM to each eligible, bound user who enabled ``category``."""
    if ctx.feishu is None:
        return []
    st = await ctx.feishu.status()
    if not st.get("app_configured"):
        return []

    today_iso = ctx.clock.now().date().isoformat()
    sent_to: list[str] = []
    seen_logins: set[str] = set()
    seen_targets: set[str] = set()
    for raw in logins:
        lg = (raw or "").strip()
        if not lg or lg.lower() in seen_logins:
            continue
        seen_logins.add(lg.lower())
        target, is_ooo = await resolve_user_feishu_target(
            ctx.store, lg, repo_hint=repo_hint, today_iso=today_iso
        )
        if not target or target in seen_targets:
            continue
        prefs = await load_user_feishu_prefs(ctx.store, lg)
        if not allows_notification(prefs, category, is_ooo=is_ooo):
            continue
        zh = pref_is_zh(prefs)
        card = build_card(lg, zh)
        try:
            if await ctx.feishu.send_user_card(target, card):
                seen_targets.add(target)
                sent_to.append(lg)
        except Exception:
            log.warning("proactive Feishu DM failed for %s", lg, exc_info=True)
    return sent_to


def _job_requesters(job: Any) -> list[str]:
    out: list[str] = []
    for ev in reversed(job.events or []):
        payload = ev.get("payload") if isinstance(ev, dict) else None
        if not isinstance(payload, dict):
            continue
        for key in ("by", "requested_by", "approved_by"):
            val = str(payload.get(key) or "").strip()
            if val and val not in out:
                out.append(val)
    return out


class FeishuProactiveNotify(Playbook):
    """Proactively DMs bound users on Feishu for key lifecycle events."""

    name = "feishu_notify"
    triggers: ClassVar = (
        EventKind.JOB_FINISHED,
        EventKind.ACTION_EXECUTED,
        EventKind.ACTION_FAILED,
        EventKind.QUESTION_ASKED,
        EventKind.SCOPE_NEEDED,
    )
    pool = "io"
    needs_profile = False

    def accepts(self, event: Event, profile: Any | None) -> bool:
        del profile
        if event.kind == EventKind.JOB_FINISHED:
            pb = str(event.payload.get("playbook") or "")
            return pb in _REVIEW_WORK_PLAYBOOKS or pb == "self_improve"
        if event.kind == EventKind.ACTION_EXECUTED:
            kind = str(event.payload.get("kind") or "")
            return kind in (
                str(ActionKind.CODE_PR),
                str(ActionKind.PR_MERGE),
                str(ActionKind.NOTIFY),
            )
        return event.kind in (
            EventKind.ACTION_FAILED,
            EventKind.QUESTION_ASKED,
            EventKind.SCOPE_NEEDED,
        )

    def key(self, event: Event) -> str:
        return f"feishu_notify:{event.kind}:{event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        if ctx.feishu is None:
            return PlaybookResult(result={"skipped": "feishu disabled"})
        base_url = str(getattr(ctx.service, "base_url", "") or "").rstrip("/")

        if event.kind == EventKind.JOB_FINISHED:
            return await self._on_job_finished(ctx, event, base_url)
        if event.kind == EventKind.ACTION_EXECUTED:
            return await self._on_action_executed(ctx, event, base_url)
        if event.kind == EventKind.ACTION_FAILED:
            return await self._on_action_failed(ctx, event, base_url)
        if event.kind == EventKind.QUESTION_ASKED:
            return await self._on_question_asked(ctx, event, base_url)
        if event.kind == EventKind.SCOPE_NEEDED:
            return await self._on_scope_needed(ctx, event, base_url)
        return PlaybookResult(result={"skipped": "unhandled"})

    async def _on_job_finished(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        job_id = str(event.payload.get("job") or "").strip()
        if not job_id:
            return PlaybookResult(result={"skipped": "no job id"})
        job = await ctx.store.get_job(job_id)
        if job is None:
            return PlaybookResult(result={"skipped": "job not found"})

        pb = job.playbook
        if job.status == JobStatus.CANCELLED:
            return PlaybookResult(result={"skipped": "job cancelled"})
        ok = job.status == JobStatus.DONE
        requesters = _job_requesters(job)

        # Self-improvement: successful code.pr is notified on ACTION_EXECUTED (with the PR URL).
        # Here we notify on failure or no-op completion so the requester never waits in the dark.
        if pb == "self_improve":
            res_dict = job.result if isinstance(job.result, dict) else {}
            if ok and res_dict.get("done") is not False:
                return PlaybookResult(result={"skipped": "code.pr handles success"})
            recipients = list(requesters)
            owner = str(getattr(ctx.service, "owner", "") or "").strip()
            if owner and owner not in recipients:
                recipients.append(owner)
            err, _ = redact_secrets(str(job.error or "No code changes were produced."))
            req_text = ""
            for ev in reversed(job.events or []):
                p = ev.get("payload") if isinstance(ev, dict) else None
                if isinstance(p, dict) and p.get("request"):
                    req_text = str(p["request"]).splitlines()[0][:80]
                    break
            thread_id = ""
            for ev in reversed(job.events or []):
                p = ev.get("payload") if isinstance(ev, dict) else None
                if isinstance(p, dict) and p.get("thread_id"):
                    thread_id = str(p["thread_id"])
                    break
            link = (
                feishu_chat_url(base_url, thread_id)
                if (base_url and thread_id)
                else f"{base_url}/service"
                if base_url
                else ""
            )

            def _build_si(_lg: str, zh: bool) -> dict[str, Any]:
                if zh:
                    md = (
                        f"**需求：** {req_text or '系统自我改进'}\n"
                        f"**结果：** 未能生成 PR — {err[:400]}"
                    )
                    return build_proactive_card(
                        title="⚠️ 自我改进未能完成",
                        markdown=md,
                        template="orange",
                        link_url=link,
                        link_label="查看详情与对话",
                    )
                md = (
                    f"**Request:** {req_text or 'Self-improvement'}\n"
                    f"**Outcome:** Did not open a PR — {err[:400]}"
                )
                return build_proactive_card(
                    title="⚠️ Self-improvement did not finish",
                    markdown=md,
                    template="orange",
                    link_url=link,
                    link_label="View details",
                )

            sent = await _send_to_users(ctx, recipients, "self_improve", _build_si)
            return PlaybookResult(result={"sent": sent})

        # Review / Follow-up / Fix / Merge-base / Reproduce / CI root-cause
        # Never announce completion when the playbook skipped or handed off
        # (for example, `review` delegating new commits to `followup` while
        # `followup` is still running).
        res_dict = job.result if isinstance(job.result, dict) else {}
        if ok and (res_dict.get("skipped") or res_dict.get("handed_to")):
            return PlaybookResult(result={"skipped": "job skipped or handed off"})
        refused_reason = str(res_dict.get("refused") or "").strip() if ok else ""
        if refused_reason:
            ok = False

        recipients = list(requesters)
        pr_title = ""
        pr_author = ""
        if job.repo and job.number is not None:
            for a in await ctx.store.list_assignees(job.repo, job.number):
                if a.login not in recipients:
                    recipients.append(a.login)
            snap = await ctx.store.get_snapshot(job.repo, job.number)
            if snap is not None:
                pr_title = snap.title
                pr_author = snap.author
        if not recipients:
            return PlaybookResult(result={"skipped": "no recipients"})

        author_oid = ""
        if pr_author:
            author_oid, _ = await resolve_user_feishu_target(
                ctx.store, pr_author, repo_hint=job.repo
            )

        pr_link = (
            feishu_pr_url(base_url, job.repo, job.number)
            if (base_url and job.repo and job.number is not None)
            else base_url
        )
        inbox_link = f"{base_url}/inbox" if base_url else ""
        err_txt, _ = (
            redact_secrets(refused_reason or str(job.error or ""))
            if not ok
            else ("", False)
        )

        def _build_review(_lg: str, zh: bool) -> dict[str, Any]:
            label = (
                _PLAYBOOK_LABEL_ZH.get(pb, pb) if zh else _PLAYBOOK_LABEL_EN.get(pb, pb)
            )
            ref = (
                f"{job.repo}#{job.number}"
                if job.repo and job.number
                else (job.repo or "")
            )
            ref_md = f"[{ref}]({pr_link})" if (pr_link and ref) else f"**{ref}**"
            author_md = ""
            if pr_author:
                who = feishu_mention(author_oid, f"@{pr_author}")
                author_md = f" · 作者 {who}" if zh else f" · by {who}"
            if ok:
                if zh:
                    md = (
                        f"**{label}** 已完成：{ref_md}"
                        + (f" — {pr_title[:80]}" if pr_title else "")
                        + author_md
                        + "\n\n评审草稿或结果已就绪，可前往 PR 页面查看并确认发布。"
                    )
                    return build_proactive_card(
                        title=f"✅ {label}完成 · {ref}".strip(" ·"),
                        markdown=md,
                        template="green",
                        link_url=pr_link,
                        link_label="查看 PR 与草稿",
                        secondary_url=inbox_link,
                        secondary_label="前往审批页",
                    )
                md = (
                    f"**{label}** finished for {ref_md}"
                    + (f" — {pr_title[:80]}" if pr_title else "")
                    + author_md
                    + "\n\nThe draft or result is ready to inspect on the PR page."
                )
                return build_proactive_card(
                    title=f"✅ {label} done · {ref}".strip(" ·"),
                    markdown=md,
                    template="green",
                    link_url=pr_link,
                    link_label="Open PR",
                    secondary_url=inbox_link,
                    secondary_label="Open Approvals",
                )
            if zh:
                md = (
                    f"**{label}** 执行失败：{ref_md}"
                    + (f" — {pr_title[:80]}" if pr_title else "")
                    + author_md
                    + f"\n\n**原因：** {err_txt[:400] or '未知错误'}"
                )
                return build_proactive_card(
                    title=f"⚠️ {label}失败 · {ref}".strip(" ·"),
                    markdown=md,
                    template="red",
                    link_url=pr_link,
                    link_label="查看详情",
                )
            md = (
                f"**{label}** failed for {ref_md}"
                + (f" — {pr_title[:80]}" if pr_title else "")
                + author_md
                + f"\n\n**Error:** {err_txt[:400] or 'unknown error'}"
            )
            return build_proactive_card(
                title=f"⚠️ {label} failed · {ref}".strip(" ·"),
                markdown=md,
                template="red",
                link_url=pr_link,
                link_label="View details",
            )

        sent = await _send_to_users(
            ctx, recipients, "review_done", _build_review, repo_hint=job.repo
        )
        return PlaybookResult(result={"sent": sent})

    async def _on_action_executed(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        action_id = str(event.payload.get("action_id") or "").strip()
        kind = str(event.payload.get("kind") or "")
        rec = await ctx.store.get_action(action_id) if action_id else None
        raw_ref = event.payload.get("ref") or (rec.external_ref if rec else None)
        pr_url = ""
        ref_label = ""
        if isinstance(raw_ref, dict):
            url_val = str(raw_ref.get("url") or "").strip()
            if url_val.startswith("http"):
                pr_url = url_val
            pr_num = raw_ref.get("pr")
            ref_label = url_val or (f"#{pr_num}" if pr_num else "")
        elif isinstance(raw_ref, str):
            s = raw_ref.strip()
            if s.startswith("http"):
                pr_url = s
            ref_label = s

        if kind == str(ActionKind.CODE_PR):
            recipients: list[str] = []
            title = ""
            branch = ""
            if rec is not None:
                for who in (
                    rec.action.provenance.requested_by,
                    rec.action.draft_for,
                    rec.action.payload.get("requested_by"),
                    rec.action.payload.get("approved_by"),
                    rec.post_as,
                ):
                    if who:
                        recipients.append(str(who))
                title = str(rec.action.payload.get("title") or "")
                branch = str(rec.action.payload.get("branch") or "")
                if rec.action.provenance.job_id:
                    job = await ctx.store.get_job(rec.action.provenance.job_id)
                    if job is not None:
                        recipients.extend(_job_requesters(job))
            owner = str(getattr(ctx.service, "owner", "") or "").strip()
            if owner:
                recipients.append(owner)

            service_url = f"{base_url}/service" if base_url else ""

            def _build_pr(_lg: str, zh: bool) -> dict[str, Any]:
                if zh:
                    lines = [
                        f"自我改进已通过全部检查并成功开启 PR：**{title or ref_label or '新 PR'}**"
                    ]
                    if branch:
                        lines.append(f"**分支：** `{branch}`")
                    if pr_url:
                        lines.append(f"**PR 链接：** {pr_url}")
                    elif ref_label:
                        lines.append(f"**PR：** {ref_label}")
                    return build_proactive_card(
                        title="🚀 自我改进完成 · 已开启 PR",
                        markdown="\n".join(lines),
                        template="green",
                        link_url=pr_url or service_url,
                        link_label="打开 GitHub PR" if pr_url else "前往服务页",
                        secondary_url=service_url if pr_url else "",
                        secondary_label="前往服务页合并 / 部署" if pr_url else "",
                    )
                lines = [
                    f"Self-improvement passed all checks and opened a PR: **{title or ref_label or 'New PR'}**"
                ]
                if branch:
                    lines.append(f"**Branch:** `{branch}`")
                if pr_url:
                    lines.append(f"**PR:** {pr_url}")
                return build_proactive_card(
                    title="🚀 Self-improvement PR Opened",
                    markdown="\n".join(lines),
                    template="green",
                    link_url=pr_url or service_url,
                    link_label="Open GitHub PR" if pr_url else "Open Service",
                    secondary_url=service_url if pr_url else "",
                    secondary_label="Merge / Deploy on Service" if pr_url else "",
                )

            sent = await _send_to_users(ctx, recipients, "self_improve", _build_pr)
            return PlaybookResult(result={"sent": sent})

        if kind == str(ActionKind.PR_MERGE):
            recipients = []
            if rec is not None:
                for who in (
                    rec.post_as,
                    rec.action.provenance.requested_by,
                    rec.action.draft_for,
                ):
                    if who:
                        recipients.append(who)
            if event.repo and event.number is not None:
                for a in await ctx.store.list_assignees(event.repo, event.number):
                    if a.role == "owner":
                        recipients.append(a.login)
            pr_link = (
                feishu_pr_url(base_url, event.repo, event.number)
                if (base_url and event.repo and event.number is not None)
                else base_url
            )
            pr_ref = (
                f"{event.repo}#{event.number}"
                if event.repo and event.number is not None
                else (event.repo or "")
            )
            pr_md = (
                f"[{pr_ref}]({pr_link})" if (pr_link and pr_ref) else f"**{pr_ref}**"
            )

            def _build_merge(_lg: str, zh: bool) -> dict[str, Any]:
                if zh:
                    return build_proactive_card(
                        title=f"🎉 PR 已自动合入 · {pr_ref}",
                        markdown=f"{pr_md} 已通过合并门禁并成功合入主分支。",
                        template="green",
                        link_url=pr_link,
                        link_label="查看 PR",
                    )
                return build_proactive_card(
                    title=f"🎉 PR Merged · {pr_ref}",
                    markdown=f"{pr_md} passed the merge gate and has been merged.",
                    template="green",
                    link_url=pr_link,
                    link_label="Open PR",
                )

            sent = await _send_to_users(
                ctx,
                recipients,
                "system_alerts",
                _build_merge,
                repo_hint=event.repo,
            )
            return PlaybookResult(result={"sent": sent})

        if kind == str(ActionKind.NOTIFY):
            if rec is None:
                return PlaybookResult(result={"skipped": "notify action not found"})
            nevent = str(rec.action.payload.get("event") or "").strip()
            if nevent not in _MERGE_PROBLEM_EVENTS:
                return PlaybookResult(result={"skipped": f"notify {nevent}"})
            repo = rec.action.repo or event.repo or ""
            number = (
                rec.action.number if rec.action.number is not None else event.number
            )
            if not repo or number is None:
                return PlaybookResult(result={"skipped": "notify missing pr"})
            raw_text = str(rec.action.payload.get("text") or "").strip()
            text, _ = redact_secrets(raw_text)
            arm = await ctx.store.get_arm(repo, number)
            snap = await ctx.store.get_snapshot(repo, number)
            pr_title = snap.title if snap is not None else ""
            pr_author = snap.author if snap is not None else ""
            scheduler = arm.armed_by if arm is not None else ""

            recipients = []
            for who in (scheduler, pr_author):
                if who and who not in recipients:
                    recipients.append(who)
            for a in await ctx.store.list_assignees(repo, number):
                if a.role == "owner" and a.login not in recipients:
                    recipients.append(a.login)

            author_oid = (
                (
                    await resolve_user_feishu_target(
                        ctx.store, pr_author, repo_hint=repo
                    )
                )[0]
                if pr_author
                else ""
            )
            sched_oid = (
                (
                    await resolve_user_feishu_target(
                        ctx.store, scheduler, repo_hint=repo
                    )
                )[0]
                if scheduler
                else ""
            )
            pr_link = feishu_pr_url(base_url, repo, number) if base_url else ""
            merge_link = f"{base_url}/merge" if base_url else ""
            pr_ref = f"{repo}#{number}"
            pr_md = f"[{pr_ref}]({pr_link})" if pr_link else f"**{pr_ref}**"

            def _build_sched_issue(_lg: str, zh: bool) -> dict[str, Any]:
                kind_zh = {
                    "merge.failed": "调度执行失败（进入失败通道）",
                    "merge.stalled": "调度 CI 停滞需介入",
                    "merge.blocked": "调度合入受阻",
                }.get(nevent, "调度运行异常")
                kind_en = {
                    "merge.failed": "Scheduled merge failed",
                    "merge.stalled": "Scheduled CI stalled",
                    "merge.blocked": "Scheduled merge blocked",
                }.get(nevent, "Merge schedule issue")
                people: list[str] = []
                if pr_author:
                    who = feishu_mention(author_oid, f"@{pr_author}")
                    people.append(f"作者 {who}" if zh else f"Author {who}")
                if scheduler and scheduler.lower() != pr_author.lower():
                    who = feishu_mention(sched_oid, f"@{scheduler}")
                    people.append(f"调度人 {who}" if zh else f"Scheduled by {who}")
                who_line = (" · ".join(people) + "\n") if people else ""
                if zh:
                    md = (
                        f"**{kind_zh}：** {pr_md}"
                        + (f" — {pr_title[:80]}" if pr_title else "")
                        + f"\n{who_line}**详情：** {text[:500]}"
                    )
                    return build_proactive_card(
                        title=f"🚨 调度异常 · {pr_ref}",
                        markdown=md,
                        template="red" if nevent == "merge.failed" else "orange",
                        link_url=pr_link or merge_link,
                        link_label="查看 PR" if pr_link else "打开合并调度",
                        secondary_url=merge_link if pr_link else "",
                        secondary_label="合并调度队列" if pr_link else "",
                    )
                md = (
                    f"**{kind_en}:** {pr_md}"
                    + (f" — {pr_title[:80]}" if pr_title else "")
                    + f"\n{who_line}**Details:** {text[:500]}"
                )
                return build_proactive_card(
                    title=f"🚨 Merge Schedule Issue · {pr_ref}",
                    markdown=md,
                    template="red" if nevent == "merge.failed" else "orange",
                    link_url=pr_link or merge_link,
                    link_label="Open PR" if pr_link else "Open Merge Schedule",
                    secondary_url=merge_link if pr_link else "",
                    secondary_label="Merge Schedule" if pr_link else "",
                )

            sent = await _send_to_users(
                ctx,
                recipients,
                "ci_alerts",
                _build_sched_issue,
                repo_hint=repo,
            )
            group_sent = False
            group_skipped = ""
            st = await ctx.feishu.status()
            dcfg = await load_digest_config(ctx.store, repo)
            if dcfg.get("ci_dm_alerts", True) and dcfg.get("ci_group_alerts", True):
                group_dest = await resolve_feishu_group_target(
                    ctx.store, repo, st, cfg=dcfg
                )
                if group_dest is not None:
                    head_sha = (rec.action.head_sha or "").strip()
                    pr_obs = [
                        o
                        for o in (
                            await ctx.store.list_ci_observations(
                                repo=repo, sha=head_sha or None
                            )
                        )
                        if o.number == number
                    ]
                    if is_flaky_or_retry_merge_alert(nevent, raw_text, pr_obs):
                        group_skipped = "flaky_or_retry"
                    elif is_held_fork_stalled_alert(nevent, raw_text):
                        ci_state = await ctx.store.get_state(
                            ci_notify_key(repo, number)
                        )
                        prev_app = (
                            str(ci_state.get("approval_key") or "")
                            if isinstance(ci_state, dict)
                            else ""
                        )
                        if head_sha and prev_app.startswith(f"{head_sha}:"):
                            group_skipped = "duplicate_fork_approval"
                    if not group_skipped:
                        now = ctx.clock.now()
                        gkey = _group_merge_alert_key(repo, number)
                        prev = await ctx.store.get_state(gkey)
                        if isinstance(prev, dict):
                            prev_sha = str(prev.get("sha") or "")
                            prev_ev = str(prev.get("event") or "")
                            prev_ts_raw = str(prev.get("sent_at") or "")
                            if head_sha and prev_sha == head_sha and prev_ev == nevent:
                                group_skipped = "duplicate_sha"
                            elif prev_ts_raw:
                                try:
                                    prev_dt = datetime.fromisoformat(prev_ts_raw)
                                    elapsed = (now - prev_dt).total_seconds()
                                    if (
                                        0
                                        <= elapsed
                                        < GROUP_MERGE_ALERT_COOLDOWN_SECONDS
                                    ):
                                        group_skipped = "cooldown"
                                except ValueError:
                                    pass
                        if not group_skipped:
                            zh_grp = (
                                str(dcfg.get("language") or "zh")
                                .lower()
                                .startswith("zh")
                            )
                            try:
                                group_sent = bool(
                                    await ctx.feishu.send_card(
                                        _build_sched_issue("", zh_grp),
                                        chat_id=group_dest or None,
                                    )
                                )
                                if group_sent:
                                    await ctx.store.set_state(
                                        gkey,
                                        {
                                            "sha": head_sha,
                                            "event": nevent,
                                            "sent_at": now.isoformat(),
                                        },
                                    )
                            except Exception:
                                log.warning(
                                    "Feishu group send for %s on %s failed",
                                    nevent,
                                    pr_ref,
                                    exc_info=True,
                                )
            res_payload: dict[str, Any] = {"sent": sent, "group_sent": group_sent}
            if group_skipped:
                res_payload["group_skipped"] = group_skipped
            return PlaybookResult(result=res_payload)

        return PlaybookResult(result={"skipped": f"action {kind}"})

    async def _on_action_failed(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        action_id = str(event.payload.get("action_id") or "").strip()
        rec = await ctx.store.get_action(action_id) if action_id else None
        if rec is None:
            return PlaybookResult(result={"skipped": "action not found"})
        recipients: list[str] = []
        for who in (
            rec.post_as,
            rec.action.provenance.requested_by,
            rec.action.draft_for,
        ):
            if who:
                recipients.append(who)
        owner = str(getattr(ctx.service, "owner", "") or "").strip()
        if not recipients and owner:
            recipients.append(owner)
        err, _ = redact_secrets(str(rec.error or "execution failed"))
        ref = (
            f"{rec.action.repo}#{rec.action.number}"
            if rec.action.repo and rec.action.number is not None
            else (rec.action.repo or "service")
        )
        link = (
            feishu_pr_url(base_url, rec.action.repo, rec.action.number)
            if (base_url and rec.action.repo and rec.action.number is not None)
            else f"{base_url}/inbox"
            if base_url
            else ""
        )
        ref_md = f"[{ref}]({link})" if (link and ref) else f"**{ref}**"

        def _build_fail(_lg: str, zh: bool) -> dict[str, Any]:
            if zh:
                return build_proactive_card(
                    title=f"⚠️ 操作执行失败 · {ref}",
                    markdown=f"**对象：** {ref_md}\n**动作：** `{rec.action.kind}`\n**原因：** {err[:400]}",
                    template="red",
                    link_url=link,
                    link_label="查看详情",
                )
            return build_proactive_card(
                title=f"⚠️ Action Failed · {ref}",
                markdown=f"**Target:** {ref_md}\n**Action:** `{rec.action.kind}`\n**Error:** {err[:400]}",
                template="red",
                link_url=link,
                link_label="View details",
            )

        sent = await _send_to_users(
            ctx,
            recipients,
            "system_alerts",
            _build_fail,
            repo_hint=rec.action.repo,
        )
        return PlaybookResult(result={"sent": sent})

    async def _on_question_asked(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        asked_for = str(event.payload.get("asked_for") or "").strip()
        title = str(event.payload.get("title") or "").strip()
        recipients: list[str] = [asked_for] if asked_for else []
        if not recipients and event.repo and ctx.governance is not None:
            recipients = sorted(await ctx.governance.maintainers_of(event.repo))
        if not recipients:
            owner = str(getattr(ctx.service, "owner", "") or "").strip()
            if owner:
                recipients = [owner]
        q_link = f"{base_url}/questions" if base_url else ""
        pr_link = (
            feishu_pr_url(base_url, event.repo, event.number)
            if (base_url and event.repo and event.number is not None)
            else ""
        )
        ref = (
            f"{event.repo}#{event.number}"
            if event.repo and event.number is not None
            else (event.repo or "service")
        )
        ref_md = f"[{ref}]({pr_link})" if pr_link else f"**{ref}**"

        def _build_q(_lg: str, zh: bool) -> dict[str, Any]:
            if zh:
                return build_proactive_card(
                    title=f"❓ 智能体等待你的回复 · {ref}",
                    markdown=f"**对象：** {ref_md}\n**问题：** {title or '智能体正在等待你的确认'}\n\n请前往「智能体提问」回复，回复后任务将继续执行。",
                    template="orange",
                    link_url=q_link,
                    link_label="前往回复问题",
                    secondary_url=pr_link,
                    secondary_label="查看 PR" if pr_link else "",
                )
            return build_proactive_card(
                title=f"❓ Agent Question Waiting · {ref}",
                markdown=f"**Target:** {ref_md}\n**Question:** {title or 'An agent is waiting for your answer.'}\n\nAnswer on the Questions page so the job can continue.",
                template="orange",
                link_url=q_link,
                link_label="Answer Question",
                secondary_url=pr_link,
                secondary_label="Open PR" if pr_link else "",
            )

        sent = await _send_to_users(
            ctx,
            recipients,
            "agent_question",
            _build_q,
            repo_hint=event.repo,
        )
        return PlaybookResult(result={"sent": sent})

    async def _on_scope_needed(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        owner = str(getattr(ctx.service, "owner", "") or "").strip()
        if not owner:
            return PlaybookResult(result={"skipped": "no owner"})
        scopes = [str(s) for s in event.payload.get("scopes") or []]
        scope_str = ", ".join(scopes) or "unknown"
        link = f"{base_url}/settings?tab=system" if base_url else ""

        def _build_scope(_lg: str, zh: bool) -> dict[str, Any]:
            if zh:
                return build_proactive_card(
                    title="🔑 服务需要补充 GitHub 权限范围",
                    markdown=f"仓库 `{event.repo or 'service'}` 的操作需要额外的 GitHub OAuth 权限：**`{scope_str}`**。\n\n请前往控制台完成一次授权确认。",
                    template="orange",
                    link_url=link,
                    link_label="前往设置页授权",
                )
            return build_proactive_card(
                title="🔑 Additional GitHub Scope Needed",
                markdown=f"An action on `{event.repo or 'service'}` needs GitHub scope(s): **`{scope_str}`**.",
                template="orange",
                link_url=link,
                link_label="Open Settings",
            )

        sent = await _send_to_users(
            ctx, [owner], "system_alerts", _build_scope, repo_hint=event.repo
        )
        return PlaybookResult(result={"sent": sent})
