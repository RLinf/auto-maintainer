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

from ..domain.actions import ActionKind, ActionStatus, ProposalState
from ..domain.ci_notify import (
    ci_notify_key,
    is_flaky_or_retry_merge_alert,
    is_held_fork_stalled_alert,
)
from ..domain.events import Event, EventKind
from ..domain.feishu_prefs import (
    FEISHU_SELF_IMPROVE_GROUPS_KEY,
    FeishuUserPrefs,
    allows_notification,
    branch_ci_action_buttons,
    build_proactive_card,
    ci_action_buttons,
    feishu_chat_url,
    feishu_mention,
    feishu_pr_url,
    feishu_user_prefs_key,
    merge_problem_buttons,
    parse_feishu_user_prefs,
    pref_is_zh,
    proposal_action_buttons,
    question_action_buttons,
    self_improve_deploy_buttons,
    self_improve_pr_buttons,
)
from ..domain.ports import Store
from ..domain.records import JobStatus
from ..domain.secrets import redact_secrets
from ..domain.service_watch import (
    SERVICE_WATCH_STATE_KEY,
    parse_service_watch_state,
    record_notified_pr,
)
from ..domain.snapshot import PrState
from .base import Playbook, PlaybookContext, PlaybookResult
from .dispatch_plan import load_digest_config, resolve_feishu_group_target

log = logging.getLogger(__name__)

_MERGE_PROBLEM_EVENTS = frozenset({"merge.failed", "merge.stalled", "merge.blocked"})
GROUP_MERGE_ALERT_COOLDOWN_SECONDS = 2 * 3600
_SI_GROUP_MAX = 50


def _group_merge_alert_key(repo: str, number: int) -> str:
    return f"feishu-group-merge-alert:{repo}#{number}"


async def _load_si_group_records(store: Store) -> list[dict[str, Any]]:
    raw = await store.get_state(FEISHU_SELF_IMPROVE_GROUPS_KEY)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


async def _save_si_group_records(store: Store, items: list[dict[str, Any]]) -> None:
    await store.set_state(FEISHU_SELF_IMPROVE_GROUPS_KEY, items[-_SI_GROUP_MAX:])


async def _thread_feishu_group(store: Store, thread_id: str) -> tuple[str, str | None]:
    """Return ``(feishu_chat_id, thread_repo)`` when ``thread_id`` is a Feishu group thread."""
    tid = (thread_id or "").strip()
    if not tid:
        return "", None
    thread = await store.get_thread(tid)
    if thread is None or thread.kind != "group":
        return "", None
    cid = (thread.feishu_chat_id or "").strip()
    return (cid, thread.repo) if cid else ("", None)


async def _group_is_zh(store: Store, repo: str | None, requested_by: str = "") -> bool:
    if repo:
        dcfg = await load_digest_config(store, repo)
        return str(dcfg.get("language") or "zh").lower().startswith("zh")
    if requested_by:
        return pref_is_zh(await load_user_feishu_prefs(store, requested_by))
    return True


async def _send_group_card(
    ctx: PlaybookContext, chat_id: str, card: dict[str, Any]
) -> bool:
    cid = (chat_id or "").strip()
    if not cid or ctx.feishu is None:
        return False
    st = await ctx.feishu.status()
    if not st.get("app_configured"):
        return False
    try:
        return bool(await ctx.feishu.send_card(card, chat_id=cid))
    except Exception:
        log.warning("Feishu group notification to %s failed", cid, exc_info=True)
        return False


def _to_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


async def _find_si_group_origin(
    ctx: PlaybookContext, code_repo: str, pr_number: int | None
) -> tuple[list[dict[str, Any]], int | None]:
    """Find the Feishu group tracking entry for ``(code_repo, pr_number)``, falling back
    to executed ``code.pr`` action records if not yet cached in state."""
    items = await _load_si_group_records(ctx.store)
    if pr_number is None:
        return items, None
    for idx in range(len(items) - 1, -1, -1):
        it = items[idx]
        if _to_int(it.get("pr_number")) != pr_number:
            continue
        if code_repo and it.get("repo") and it.get("repo") != code_repo:
            continue
        if str(it.get("feishu_chat_id") or "").strip():
            return items, idx
    actions = await ctx.store.list_actions(
        repo=code_repo or None,
        kinds=[ActionKind.CODE_PR],
        statuses=[ActionStatus.EXECUTED],
        limit=200,
    )
    for act_rec in actions:
        ext = act_rec.external_ref
        if not isinstance(ext, dict) or _to_int(ext.get("pr")) != pr_number:
            continue
        tid = str(act_rec.action.payload.get("thread_id") or "").strip()
        cid, grp_repo = await _thread_feishu_group(ctx.store, tid)
        if not cid:
            return items, None
        entry: dict[str, Any] = {
            "repo": act_rec.action.repo or code_repo,
            "pr_number": pr_number,
            "pr_url": str(ext.get("url") or "").strip(),
            "title": str(act_rec.action.payload.get("title") or "").strip(),
            "branch": str(act_rec.action.payload.get("branch") or "").strip(),
            "requested_by": str(
                act_rec.action.payload.get("requested_by")
                or act_rec.action.provenance.requested_by
                or ""
            ).strip(),
            "thread_id": tid,
            "group_repo": grp_repo or "",
            "feishu_chat_id": cid,
            "opened_at": act_rec.updated_at.isoformat(),
            "merged_at": None,
            "merge_sha": None,
            "deployed_at": None,
            "deploy_sha": None,
        }
        items.append(entry)
        return items, len(items) - 1
    return items, None


_REVIEW_WORK_PLAYBOOKS = frozenset(
    {
        "review",
        "followup",
        "fix",
        "fix_ci",
        "merge_base",
        "reproduce",
        "ci_root_cause",
        "ci_doctor",
    }
)

_PLAYBOOK_LABEL_ZH: dict[str, str] = {
    "review": "PR 评审",
    "followup": "PR 跟进评审",
    "fix": "PR 智能体修复",
    "fix_ci": "CI 智能体修复",
    "merge_base": "基准分支合并/解冲突",
    "reproduce": "测试机复现",
    "ci_root_cause": "CI 根因分析",
    "ci_doctor": "CI 根因诊断",
    "self_improve": "系统自我改进",
}

_PLAYBOOK_LABEL_EN: dict[str, str] = {
    "review": "PR review",
    "followup": "PR follow-up review",
    "fix": "PR agent fix",
    "fix_ci": "CI agent fix",
    "merge_base": "Base merge / conflict resolution",
    "reproduce": "Lab reproduction",
    "ci_root_cause": "CI root-cause analysis",
    "ci_doctor": "CI diagnosis",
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


_JOB_EXPECTED_KINDS: dict[str, frozenset[str]] = {
    "fix": frozenset({str(ActionKind.PR_FIX)}),
    "fix_ci": frozenset({str(ActionKind.PR_FIX), str(ActionKind.CODE_UPDATE)}),
    "merge_base": frozenset({str(ActionKind.PR_FIX), str(ActionKind.CODE_UPDATE)}),
    "review": frozenset({str(ActionKind.REVIEW_POST), str(ActionKind.REVIEW_UPDATE)}),
    "followup": frozenset({str(ActionKind.REVIEW_POST), str(ActionKind.REVIEW_UPDATE)}),
}


async def _find_job_proposal(
    ctx: PlaybookContext, job: Any
) -> tuple[Any | None, Any | None]:
    """Find the newest pending ``(Proposal, ActionRecord)`` created by ``job``."""
    proposals = await ctx.store.list_proposals(
        state=ProposalState.PENDING, repo=job.repo or None
    )
    if not proposals:
        return None, None
    expected = _JOB_EXPECTED_KINDS.get(str(job.playbook or ""), frozenset())
    fallback: tuple[Any, Any] | None = None
    for prop in sorted(proposals, key=lambda p: p.created_at, reverse=True):
        rec = await ctx.store.get_action(prop.action_id)
        if rec is None:
            continue
        if rec.action.provenance.job_id == job.id:
            return prop, rec
        if (
            fallback is None
            and expected
            and str(rec.action.kind) in expected
            and rec.action.number == job.number
        ):
            fallback = (prop, rec)
    return fallback if fallback is not None else (None, None)


def _format_job_result_summary(pb: str, res_dict: dict[str, Any], *, zh: bool) -> str:
    """Concise, secret-redacted summary for non-proposal job completions."""
    if not res_dict:
        return ""
    if pb in ("ci_root_cause", "ci_doctor"):
        raw_causes = res_dict.get("causes") or res_dict.get("diagnoses")
        if isinstance(raw_causes, list) and raw_causes:
            lines: list[str] = []
            for item in raw_causes[:4]:
                if isinstance(item, dict):
                    chk = str(item.get("check") or item.get("name") or "").strip()
                    origin = str(
                        item.get("origin") or item.get("category") or ""
                    ).strip()
                    cause = str(
                        item.get("cause") or item.get("explanation") or ""
                    ).strip()
                    txt, _ = redact_secrets(cause[:160])
                    tag = f"[{origin}] " if origin else ""
                    lines.append(f"- {tag}**{chk}**: {txt}" if chk else f"- {tag}{txt}")
            if lines:
                hdr = "**CI 诊断结论：**\n" if zh else "**CI Diagnosis:**\n"
                return hdr + "\n".join(lines)
        for key in ("summary", "explanation", "cause"):
            val = str(res_dict.get(key) or "").strip()
            if val:
                txt, _ = redact_secrets(val[:320])
                return f"**{'诊断结论' if zh else 'Diagnosis'}：** {txt}"
    if pb == "reproduce":
        verdict = str(res_dict.get("verdict") or res_dict.get("outcome") or "").strip()
        summary = str(res_dict.get("summary") or "").strip()
        parts: list[str] = []
        if verdict:
            parts.append(f"**{'复现结论' if zh else 'Verdict'}：** `{verdict}`")
        if summary:
            txt, _ = redact_secrets(summary[:320])
            parts.append(f"**{'摘要' if zh else 'Summary'}：** {txt}")
        return "\n".join(parts)
    return ""


def _job_requesters(job: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for ev in reversed(job.events or []):
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            continue
        keys: tuple[str, ...] = ("by", "requested_by", "approved_by")
        if ev.get("kind") == str(EventKind.PR_COMMENT):
            keys = (*keys, "author")
        for key in keys:
            val = str(payload.get(key) or "").strip()
            low = val.lower()
            if val and low not in seen:
                seen.add(low)
                out.append(val)
    return out


class FeishuProactiveNotify(Playbook):
    """Proactively DMs bound users on Feishu for key lifecycle events."""

    name = "feishu_notify"
    triggers: ClassVar = (
        EventKind.JOB_FINISHED,
        EventKind.PROPOSAL_CREATED,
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
        if event.kind == EventKind.PROPOSAL_CREATED:
            return str(event.payload.get("kind") or "") == str(ActionKind.LAB_REPRODUCE)
        if event.kind == EventKind.ACTION_EXECUTED:
            kind = str(event.payload.get("kind") or "")
            return kind in (
                str(ActionKind.CODE_PR),
                str(ActionKind.CODE_UPDATE),
                str(ActionKind.CODE_MERGE),
                str(ActionKind.SERVICE_DEPLOY),
                str(ActionKind.PR_FIX),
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
        if event.kind == EventKind.PROPOSAL_CREATED:
            return await self._on_proposal_created(ctx, event, base_url)
        if event.kind == EventKind.ACTION_EXECUTED:
            return await self._on_action_executed(ctx, event, base_url)
        if event.kind == EventKind.ACTION_FAILED:
            return await self._on_action_failed(ctx, event, base_url)
        if event.kind == EventKind.QUESTION_ASKED:
            return await self._on_question_asked(ctx, event, base_url)
        if event.kind == EventKind.SCOPE_NEEDED:
            return await self._on_scope_needed(ctx, event, base_url)
        return PlaybookResult(result={"skipped": "unhandled"})

    async def _on_proposal_created(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        """Notify the requester (or repository maintainers) when a review proposes a
        full end-to-end reproduction (``lab.reproduce`` with ``proposed_by_review``),
        offering a one-click Approve & Reproduce button in Feishu."""
        action_id = str(event.payload.get("action_id") or "").strip()
        if not action_id:
            return PlaybookResult(result={"skipped": "no action id"})
        rec = await ctx.store.get_action(action_id)
        if rec is None or rec.action.kind != ActionKind.LAB_REPRODUCE:
            return PlaybookResult(result={"skipped": "not a reproduction action"})
        payload = rec.action.payload or {}
        if not payload.get("proposed_by_review"):
            return PlaybookResult(result={"skipped": "not proposed by review"})
        proposals = await ctx.store.list_proposals(
            state=ProposalState.PENDING, repo=rec.action.repo
        )
        prop = next((p for p in proposals if p.action_id == action_id), None)
        if prop is None:
            return PlaybookResult(result={"skipped": "no pending proposal"})
        requester = prop.requested_by or rec.action.provenance.requested_by
        targets = (
            [requester]
            if requester
            else (
                sorted(await ctx.governance.maintainers_of(rec.action.repo))
                if ctx.governance
                else []
            )
        )
        if not targets:
            return PlaybookResult(result={"skipped": "no targets"})
        pr_num = rec.action.number
        pr_link = (
            feishu_pr_url(base_url, rec.action.repo, pr_num)
            if (base_url and pr_num is not None)
            else base_url
        )
        inbox_link = f"{base_url}/inbox" if base_url else ""
        lab = str(payload.get("lab") or "").strip()
        brief, _ = redact_secrets(
            str(payload.get("brief") or payload.get("summary") or "").strip()
        )
        excerpt = brief[:360] + ("…" if len(brief) > 360 else "")

        def _build(_lg: str, zh: bool) -> dict[str, Any]:
            ref = (
                f"{rec.action.repo}#{pr_num}" if pr_num is not None else rec.action.repo
            )
            ref_md = f"[{ref}]({pr_link})" if pr_link else f"**{ref}**"
            lines = [
                f"{ref_md} · {'测试机' if zh else 'Machine'} `{lab or 'auto'}`",
                f"**{'建议复现内容' if zh else 'Proposed reproduction'}：**\n{excerpt}"
                if excerpt
                else "",
                f"💬 提案 `{prop.id}` · 点击下方按钮一键开始复现，或回复 `批准 {prop.id}` / `拒绝 {prop.id}`"
                if zh
                else f"💬 Proposal `{prop.id}` · Click below to start reproduction, or reply `approve {prop.id}` / `reject {prop.id}`",
            ]
            buttons = proposal_action_buttons(
                prop.id, str(ActionKind.LAB_REPRODUCE), payload, zh=zh
            )
            return build_proactive_card(
                title="🧪 评审建议复现（待确认）"
                if zh
                else "🧪 Review Proposed Reproduction",
                markdown="\n\n".join(line for line in lines if line),
                template="indigo",
                link_url=pr_link or inbox_link or "",
                link_label="查看 PR 与提案" if zh else "Open PR & Proposal",
                secondary_url=inbox_link,
                secondary_label="前往审批页" if zh else "Open Approvals",
                actions=buttons or None,
            )

        sent = await _send_to_users(
            ctx,
            targets,
            "review_completed",
            _build,
            repo_hint=rec.action.repo,
        )
        return PlaybookResult(result={"sent": sent, "proposal": prop.id})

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
            group_sent = False
            group_cid, group_repo = await _thread_feishu_group(ctx.store, thread_id)
            if group_cid:
                zh_grp = await _group_is_zh(
                    ctx.store, group_repo, requesters[0] if requesters else ""
                )
                group_sent = await _send_group_card(
                    ctx, group_cid, _build_si("", zh_grp)
                )
            return PlaybookResult(result={"sent": sent, "group_sent": group_sent})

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
            # Notify only the requester(s) who triggered the job; fall back to PR
            # assignees only for automatic runs with no human requester (e.g. scan/push).
            if not recipients:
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

        branch_name = str(res_dict.get("branch") or "").strip()
        is_branch_job = job.number is None and bool(
            branch_name or pb in ("ci_doctor", "fix_ci")
        )
        pr_link = (
            feishu_pr_url(base_url, job.repo, job.number)
            if (base_url and job.repo and job.number is not None)
            else f"{base_url}/ci"
            if (base_url and is_branch_job)
            else base_url
        )
        inbox_link = f"{base_url}/inbox" if base_url else ""
        err_txt, _ = (
            redact_secrets(refused_reason or str(job.error or ""))
            if not ok
            else ("", False)
        )
        pending_prop, pending_rec = (
            await _find_job_proposal(ctx, job) if ok else (None, None)
        )

        def _build_review(_lg: str, zh: bool) -> dict[str, Any]:
            label = (
                _PLAYBOOK_LABEL_ZH.get(pb, pb) if zh else _PLAYBOOK_LABEL_EN.get(pb, pb)
            )
            if job.repo and job.number:
                ref = f"{job.repo}#{job.number}"
            elif job.repo and branch_name:
                ref = f"{job.repo} ({branch_name})"
            else:
                ref = job.repo or ""
            ref_md = f"[{ref}]({pr_link})" if (pr_link and ref) else f"**{ref}**"
            author_md = ""
            if pr_author:
                who = feishu_mention(author_oid, f"@{pr_author}")
                author_md = f" · 作者 {who}" if zh else f" · by {who}"
            if ok:
                card_actions: list[dict[str, Any]] = []
                detail_lines: list[str] = []
                if pending_prop is not None and pending_rec is not None:
                    p_kind = str(pending_rec.action.kind)
                    p_pay = pending_rec.action.payload or {}
                    has_num = pending_rec.action.number is not None
                    card_actions = proposal_action_buttons(
                        pending_prop.id,
                        p_kind,
                        p_pay,
                        has_pr_number=has_num,
                        zh=zh,
                    )
                    if p_kind in (str(ActionKind.PR_FIX), str(ActionKind.CODE_UPDATE)):
                        fix_title, _ = redact_secrets(
                            str(p_pay.get("title") or "").strip()
                        )
                        files = [
                            str(f).strip()
                            for f in (p_pay.get("files") or [])
                            if str(f).strip()
                        ]
                        fix_body, _ = redact_secrets(
                            str(p_pay.get("body") or "").strip()
                        )
                        if fix_title:
                            detail_lines.append(
                                f"**{'修复标题' if zh else 'Fix title'}：** {fix_title[:120]}"
                            )
                        if files:
                            shown = ", ".join(f"`{f}`" for f in files[:6])
                            extra = (
                                f" 等 {len(files)} 个文件"
                                if len(files) > 6 and zh
                                else f" (+{len(files) - 6} more)"
                                if len(files) > 6
                                else ""
                            )
                            detail_lines.append(
                                f"**{'改动文件' if zh else 'Changed files'}：** {shown}{extra}"
                            )
                        if fix_body:
                            excerpt = fix_body.splitlines()[0][:240]
                            detail_lines.append(
                                f"**{'摘要' if zh else 'Summary'}：** {excerpt}"
                            )
                        if p_kind == str(ActionKind.PR_FIX):
                            if has_num:
                                hint = (
                                    f"💬 提案 `{pending_prop.id}` · 点击下方按钮直接以你的身份推送到 PR 分支或开修复 PR，也可回复：`推分支 {pending_prop.id}` / `开PR {pending_prop.id}` / `拒绝 {pending_prop.id}`"
                                    if zh
                                    else f"💬 Proposal `{pending_prop.id}` · Click below to push to the PR branch or open a fix PR as yourself, or reply: `push branch {pending_prop.id}` / `open pr {pending_prop.id}` / `reject {pending_prop.id}`"
                                )
                            else:
                                hint = (
                                    f"💬 提案 `{pending_prop.id}` · 点击下方按钮以你的身份开 PR 或草稿 PR，也可回复：`开PR {pending_prop.id}` / `开草稿PR {pending_prop.id}` / `拒绝 {pending_prop.id}`"
                                    if zh
                                    else f"💬 Proposal `{pending_prop.id}` · Click below to open a PR or draft PR as yourself, or reply: `open pr {pending_prop.id}` / `open draft {pending_prop.id}` / `reject {pending_prop.id}`"
                                )
                        else:
                            hint = (
                                f"💬 提案 `{pending_prop.id}` · 点击下方按钮批准并推送更新，也可回复：`批准 {pending_prop.id}` / `拒绝 {pending_prop.id}`"
                                if zh
                                else f"💬 Proposal `{pending_prop.id}` · Click below to approve & push, or reply: `approve {pending_prop.id}` / `reject {pending_prop.id}`"
                            )
                        detail_lines.append(hint)
                    elif p_kind in (
                        str(ActionKind.REVIEW_POST),
                        str(ActionKind.REVIEW_UPDATE),
                    ):
                        rec_verdict = str(p_pay.get("recommendation") or "").strip()
                        ev_type = str(p_pay.get("event") or "").strip()
                        n_inline = len(p_pay.get("comments") or [])
                        rev_body, _ = redact_secrets(
                            str(p_pay.get("body") or "").strip()
                        )
                        meta: list[str] = []
                        if rec_verdict:
                            meta.append(f"`{rec_verdict}`")
                        if ev_type:
                            meta.append(f"`{ev_type}`")
                        if n_inline:
                            meta.append(
                                f"{n_inline} 条行内评论"
                                if zh
                                else f"{n_inline} inline comment(s)"
                            )
                        if meta:
                            detail_lines.append(
                                f"**{'评审概览' if zh else 'Review summary'}：** {' · '.join(meta)}"
                            )
                        if rev_body:
                            first_line = next(
                                (
                                    ln.strip()
                                    for ln in rev_body.splitlines()
                                    if ln.strip()
                                ),
                                "",
                            )[:240]
                            if first_line:
                                detail_lines.append(f"> {first_line}")
                        hint = (
                            f"💬 提案 `{pending_prop.id}` · 点击下方按钮直接发布，也可回复：`以我发布 {pending_prop.id}` / `以服务发布 {pending_prop.id}` / `拒绝 {pending_prop.id}`"
                            if zh
                            else f"💬 Proposal `{pending_prop.id}` · Click below to publish, or reply: `post as me {pending_prop.id}` / `post as service {pending_prop.id}` / `reject {pending_prop.id}`"
                        )
                        detail_lines.append(hint)
                    else:
                        detail_lines.append(
                            f"💬 待审批提案 `{pending_prop.id}`（`{p_kind}`）· 可直接点击下方按钮或回复 `批准 {pending_prop.id}` / `拒绝 {pending_prop.id}`"
                            if zh
                            else f"💬 Pending proposal `{pending_prop.id}` (`{p_kind}`) · Click below or reply `approve {pending_prop.id}` / `reject {pending_prop.id}`"
                        )
                else:
                    summary_md = _format_job_result_summary(pb, res_dict, zh=zh)
                    if summary_md:
                        detail_lines.append(summary_md)
                    if pb in ("ci_root_cause", "ci_doctor") and job.repo:
                        if job.number is not None:
                            card_actions = ci_action_buttons(
                                job.repo, job.number, "failed", zh=zh
                            )
                        else:
                            card_actions = [
                                b
                                for b in branch_ci_action_buttons(job.repo, zh=zh)
                                if b.get("value", {}).get("am_action")
                                != "diagnose_branch_ci"
                            ]
                    if not detail_lines:
                        detail_lines.append(
                            (
                                "主分支 CI 诊断/修复结果已就绪，可前往 CI 健康页查看。"
                                if is_branch_job
                                else "评审草稿或结果已就绪，可前往 PR 页面查看并确认发布。"
                            )
                            if zh
                            else (
                                "The default-branch CI result is ready on the CI Health page."
                                if is_branch_job
                                else "The draft or result is ready to inspect on the PR page."
                            )
                        )

                header_line = (
                    (
                        f"**{label}** 已完成：{ref_md}"
                        if zh
                        else f"**{label}** finished for {ref_md}"
                    )
                    + (f" — {pr_title[:80]}" if pr_title else "")
                    + author_md
                )
                md = header_line + "\n\n" + "\n".join(detail_lines)
                return build_proactive_card(
                    title=(
                        f"✅ {label}完成 · {ref}".strip(" ·")
                        if zh
                        else f"✅ {label} done · {ref}".strip(" ·")
                    ),
                    markdown=md,
                    template="green",
                    link_url=pr_link,
                    link_label=(
                        ("查看 CI 健康页" if is_branch_job else "查看 PR 与草稿")
                        if zh
                        else ("Open CI Health" if is_branch_job else "Open PR")
                    ),
                    secondary_url=inbox_link,
                    secondary_label="前往审批页" if zh else "Open Approvals",
                    actions=card_actions or None,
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
            thread_id = ""
            requested_by = ""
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
                thread_id = str(rec.action.payload.get("thread_id") or "").strip()
                requested_by = str(
                    rec.action.payload.get("requested_by")
                    or rec.action.provenance.requested_by
                    or ""
                ).strip()
                if rec.action.provenance.job_id:
                    job = await ctx.store.get_job(rec.action.provenance.job_id)
                    if job is not None:
                        recipients.extend(_job_requesters(job))
                        if not thread_id:
                            for ev_raw in reversed(job.events or []):
                                ep = (
                                    ev_raw.get("payload")
                                    if isinstance(ev_raw, dict)
                                    else None
                                )
                                if isinstance(ep, dict) and ep.get("thread_id"):
                                    thread_id = str(ep["thread_id"]).strip()
                                    break
            owner = str(getattr(ctx.service, "owner", "") or "").strip()
            if owner:
                recipients.append(owner)

            service_url = f"{base_url}/service" if base_url else ""
            req_oid = (
                (await resolve_user_feishu_target(ctx.store, requested_by))[0]
                if requested_by
                else ""
            )
            pr_num_int = (
                _to_int(raw_ref.get("pr")) if isinstance(raw_ref, dict) else None
            )

            def _build_pr(
                _lg: str, zh: bool, *, for_group: bool = False
            ) -> dict[str, Any]:
                who_line = ""
                if for_group and requested_by:
                    who = feishu_mention(req_oid, f"@{requested_by}")
                    who_line = (
                        f"**发起人：** {who}" if zh else f"**Requested by:** {who}"
                    )
                btns = self_improve_pr_buttons(pr_num_int, zh=zh)
                if zh:
                    lines = [
                        f"自我改进已通过全部检查并成功开启 PR：**{title or ref_label or '新 PR'}**"
                    ]
                    if who_line:
                        lines.append(who_line)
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
                        actions=btns or None,
                    )
                lines = [
                    f"Self-improvement passed all checks and opened a PR: **{title or ref_label or 'New PR'}**"
                ]
                if who_line:
                    lines.append(who_line)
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
                    actions=btns or None,
                )

            sent = await _send_to_users(ctx, recipients, "self_improve", _build_pr)
            if sent and pr_num_int is not None:
                wstate = parse_service_watch_state(
                    await ctx.store.get_state(SERVICE_WATCH_STATE_KEY)
                )
                updated_ws = record_notified_pr(wstate, pr_num_int)
                if updated_ws != wstate:
                    await ctx.store.set_state(
                        SERVICE_WATCH_STATE_KEY, updated_ws.model_dump(mode="json")
                    )
            group_sent = False
            group_cid, group_repo = await _thread_feishu_group(ctx.store, thread_id)
            if group_cid:
                code_repo = (
                    (rec.action.repo if rec else "")
                    or event.repo
                    or str(getattr(ctx.service, "code_repo", "") or "")
                )
                if pr_num_int is not None:
                    items = await _load_si_group_records(ctx.store)
                    items = [
                        it
                        for it in items
                        if not (
                            _to_int(it.get("pr_number")) == pr_num_int
                            and (not code_repo or it.get("repo") == code_repo)
                        )
                    ]
                    items.append(
                        {
                            "repo": code_repo,
                            "pr_number": pr_num_int,
                            "pr_url": pr_url,
                            "title": title,
                            "branch": branch,
                            "requested_by": requested_by,
                            "thread_id": thread_id,
                            "group_repo": group_repo or "",
                            "feishu_chat_id": group_cid,
                            "opened_at": ctx.clock.now().isoformat(),
                            "merged_at": None,
                            "merge_sha": None,
                            "deployed_at": None,
                            "deploy_sha": None,
                        }
                    )
                    await _save_si_group_records(ctx.store, items)
                zh_grp = await _group_is_zh(ctx.store, group_repo, requested_by)
                group_sent = await _send_group_card(
                    ctx, group_cid, _build_pr("", zh_grp, for_group=True)
                )
            return PlaybookResult(result={"sent": sent, "group_sent": group_sent})

        if kind == str(ActionKind.CODE_MERGE):
            code_repo = (
                event.repo
                or (rec.action.repo if rec else "")
                or str(getattr(ctx.service, "code_repo", "") or "")
            )
            raw_num = (
                event.number
                if event.number is not None
                else (
                    rec.action.number
                    if rec is not None and rec.action.number is not None
                    else (rec.action.payload.get("number") if rec else None)
                )
            )
            pr_num_int = _to_int(raw_num)
            merge_sha = (
                str(raw_ref.get("sha") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            approved_by = str(
                (raw_ref.get("approved_by") if isinstance(raw_ref, dict) else "")
                or (rec.action.payload.get("approved_by") if rec else "")
                or (rec.action.provenance.requested_by if rec else "")
                or ""
            ).strip()
            items, idx = await _find_si_group_origin(ctx, code_repo, pr_num_int)
            if idx is None:
                return PlaybookResult(
                    result={"skipped": "code.merge not from feishu group"}
                )
            entry = items[idx]
            group_cid = str(entry.get("feishu_chat_id") or "").strip()
            entry["merged_at"] = ctx.clock.now().isoformat()
            if merge_sha:
                entry["merge_sha"] = merge_sha
            if approved_by:
                entry["merged_by"] = approved_by
            await _save_si_group_records(ctx.store, items)

            title = str(entry.get("title") or "").strip()
            entry_url = str(entry.get("pr_url") or "").strip()
            requested_by = str(entry.get("requested_by") or "").strip()
            group_repo = str(entry.get("group_repo") or "").strip() or None
            service_url = f"{base_url}/service" if base_url else ""
            req_oid = (
                (await resolve_user_feishu_target(ctx.store, requested_by))[0]
                if requested_by
                else ""
            )
            zh_grp = await _group_is_zh(ctx.store, group_repo, requested_by)
            pr_label = f"#{pr_num_int}" if pr_num_int is not None else "PR"
            pr_md = f"[{pr_label}]({entry_url})" if entry_url else f"**{pr_label}**"
            if zh_grp:
                lines = [
                    f"自我改进 PR {pr_md} 已合入主分支"
                    + (f"：**{title}**" if title else "。")
                ]
                if requested_by:
                    who = feishu_mention(req_oid, f"@{requested_by}")
                    lines.append(f"**发起人：** {who}")
                if approved_by:
                    lines.append(f"**合并审批：** @{approved_by}")
                if merge_sha:
                    lines.append(f"**合并提交：** `{merge_sha[:12]}`")
                lines.append("可由服务维护者部署上线。")
                card = build_proactive_card(
                    title=f"✅ 自我改进 PR 已合并 · {pr_label}",
                    markdown="\n".join(lines),
                    template="green",
                    link_url=entry_url or service_url,
                    link_label="查看 PR" if entry_url else "前往服务页",
                    secondary_url=service_url if entry_url else "",
                    secondary_label="前往服务页部署" if entry_url else "",
                    actions=self_improve_deploy_buttons(merge_sha, zh=True) or None,
                )
            else:
                lines = [
                    f"Self-improvement PR {pr_md} has been merged"
                    + (f": **{title}**" if title else ".")
                ]
                if requested_by:
                    who = feishu_mention(req_oid, f"@{requested_by}")
                    lines.append(f"**Requested by:** {who}")
                if approved_by:
                    lines.append(f"**Approved by:** @{approved_by}")
                if merge_sha:
                    lines.append(f"**Merge commit:** `{merge_sha[:12]}`")
                lines.append("Ready for a service maintainer to deploy.")
                card = build_proactive_card(
                    title=f"✅ Self-improvement PR Merged · {pr_label}",
                    markdown="\n".join(lines),
                    template="green",
                    link_url=entry_url or service_url,
                    link_label="Open PR" if entry_url else "Open Service",
                    secondary_url=service_url if entry_url else "",
                    secondary_label="Deploy on Service" if entry_url else "",
                    actions=self_improve_deploy_buttons(merge_sha, zh=False) or None,
                )
            group_sent = await _send_group_card(ctx, group_cid, card)
            return PlaybookResult(
                result={"group_sent": group_sent, "chat_id": group_cid}
            )

        if kind == str(ActionKind.SERVICE_DEPLOY):
            code_repo = (
                event.repo
                or (rec.action.repo if rec else "")
                or str(getattr(ctx.service, "code_repo", "") or "")
            )
            deploy_sha = (
                str(raw_ref.get("sha") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            prev_sha = (
                str(raw_ref.get("previous_sha") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            approved_by = str(
                (raw_ref.get("approved_by") if isinstance(raw_ref, dict) else "")
                or (rec.action.payload.get("approved_by") if rec else "")
                or (rec.action.provenance.requested_by if rec else "")
                or ""
            ).strip()
            checked = (
                str(raw_ref.get("checked") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            rolled_back = (
                bool(raw_ref.get("rolled_back")) if isinstance(raw_ref, dict) else False
            )
            items = await _load_si_group_records(ctx.store)
            now_iso = ctx.clock.now().isoformat()
            by_chat: dict[str, list[dict[str, Any]]] = {}
            dirty = False
            for it in items:
                cid = str(it.get("feishu_chat_id") or "").strip()
                if not cid or it.get("deployed_at"):
                    continue
                if code_repo and it.get("repo") and it.get("repo") != code_repo:
                    continue
                if not it.get("merged_at"):
                    pr_num = _to_int(it.get("pr_number"))
                    it_repo = str(it.get("repo") or code_repo).strip()
                    if pr_num is not None and it_repo:
                        try:
                            pr_snap = await ctx.forge.get_pr(it_repo, pr_num)
                        except Exception:
                            pr_snap = None
                        if pr_snap is not None and pr_snap.state == PrState.MERGED:
                            it["merged_at"] = now_iso
                            dirty = True
                if it.get("merged_at"):
                    by_chat.setdefault(cid, []).append(it)
            if not by_chat:
                if dirty:
                    await _save_si_group_records(ctx.store, items)
                return PlaybookResult(
                    result={"skipped": "no pending group improve prs for deploy"}
                )

            service_url = f"{base_url}/service" if base_url else ""
            sent_chats: list[str] = []
            for cid, group_items in by_chat.items():
                first = group_items[0]
                group_repo = str(first.get("group_repo") or "").strip() or None
                first_req = str(first.get("requested_by") or "").strip()
                zh_grp = await _group_is_zh(ctx.store, group_repo, first_req)
                pr_bullets: list[str] = []
                for it in group_items:
                    pnum = _to_int(it.get("pr_number"))
                    ptitle = str(it.get("title") or "").strip()
                    purl = str(it.get("pr_url") or "").strip()
                    plab = f"#{pnum}" if pnum is not None else "PR"
                    pmd = f"[{plab}]({purl})" if purl else f"**{plab}**"
                    pr_bullets.append(f"- {pmd}" + (f" — {ptitle}" if ptitle else ""))
                if rolled_back:
                    if zh_grp:
                        lines = [
                            "本次自我改进部署启动异常，服务已自动回滚。",
                            *(
                                [
                                    f"**回滚版本：** `{deploy_sha[:12]}` → `{prev_sha[:12]}`"
                                ]
                                if deploy_sha and prev_sha
                                else []
                            ),
                            "**涉及改进 PR：**\n" + "\n".join(pr_bullets),
                        ]
                        card = build_proactive_card(
                            title="⚠️ 自我改进部署已回滚",
                            markdown="\n".join(lines),
                            template="red",
                            link_url=service_url,
                            link_label="查看服务日志",
                        )
                    else:
                        lines = [
                            "The self-improvement deploy failed to stay healthy and was rolled back.",
                            *(
                                [
                                    f"**Rollback:** `{deploy_sha[:12]}` → `{prev_sha[:12]}`"
                                ]
                                if deploy_sha and prev_sha
                                else []
                            ),
                            "**Included PR(s):**\n" + "\n".join(pr_bullets),
                        ]
                        card = build_proactive_card(
                            title="⚠️ Self-improvement Deploy Rolled Back",
                            markdown="\n".join(lines),
                            template="red",
                            link_url=service_url,
                            link_label="View Service Logs",
                        )
                elif zh_grp:
                    lines = ["服务已完成部署并正在重启上线："]
                    if deploy_sha:
                        ver = (
                            f"`{prev_sha[:12]}` → `{deploy_sha[:12]}`"
                            if prev_sha
                            else f"`{deploy_sha[:12]}`"
                        )
                        lines.append(f"**版本：** {ver}")
                    if approved_by:
                        lines.append(f"**部署审批：** @{approved_by}")
                    if checked:
                        lines.append(f"**校验方式：** `{checked}`")
                    lines.append("**包含改进 PR：**\n" + "\n".join(pr_bullets))
                    card = build_proactive_card(
                        title="🎉 自我改进已部署上线",
                        markdown="\n".join(lines),
                        template="green",
                        link_url=service_url,
                        link_label="查看服务状态",
                    )
                else:
                    lines = [
                        "Service deploy succeeded and is restarting with the update:"
                    ]
                    if deploy_sha:
                        ver = (
                            f"`{prev_sha[:12]}` → `{deploy_sha[:12]}`"
                            if prev_sha
                            else f"`{deploy_sha[:12]}`"
                        )
                        lines.append(f"**Commit:** {ver}")
                    if approved_by:
                        lines.append(f"**Approved by:** @{approved_by}")
                    if checked:
                        lines.append(f"**Checks:** `{checked}`")
                    lines.append("**Included PR(s):**\n" + "\n".join(pr_bullets))
                    card = build_proactive_card(
                        title="🎉 Self-improvement Deployed",
                        markdown="\n".join(lines),
                        template="green",
                        link_url=service_url,
                        link_label="Open Service",
                    )
                if await _send_group_card(ctx, cid, card):
                    sent_chats.append(cid)
                    if not rolled_back:
                        for it in group_items:
                            it["deployed_at"] = now_iso
                            if deploy_sha:
                                it["deploy_sha"] = deploy_sha
                        dirty = True
            if dirty:
                await _save_si_group_records(ctx.store, items)
            return PlaybookResult(result={"group_chats": sent_chats})

        if kind == str(ActionKind.PR_FIX):
            recipients = []
            if rec is not None:
                for who in (
                    rec.post_as,
                    rec.action.provenance.requested_by,
                    rec.action.draft_for,
                ):
                    if who:
                        recipients.append(who)
            if not recipients:
                return PlaybookResult(result={"skipped": "no pr.fix recipients"})
            repo = (rec.action.repo if rec else "") or event.repo or ""
            num = (
                rec.action.number
                if (rec is not None and rec.action.number is not None)
                else event.number
            )
            pushed = (
                str(raw_ref.get("pushed") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            sha = (
                str(raw_ref.get("sha") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            is_draft = (
                bool(raw_ref.get("draft")) if isinstance(raw_ref, dict) else False
            )
            fix_title = (
                str(rec.action.payload.get("title") or "").strip() if rec else ""
            )
            pr_link = (
                feishu_pr_url(base_url, repo, num)
                if (base_url and repo and num is not None)
                else base_url
            )
            pr_ref = f"{repo}#{num}" if (repo and num is not None) else repo

            def _build_fix_done(_lg: str, zh: bool) -> dict[str, Any]:
                if pushed:
                    if zh:
                        lines = [
                            f"修复已推送至分支 `{pushed}`"
                            + (f"（提交 `{sha[:12]}`）" if sha else "")
                            + "。"
                        ]
                        if fix_title:
                            lines.append(f"**提交标题：** {fix_title[:120]}")
                        return build_proactive_card(
                            title=f"✅ 修复已推送 · {pr_ref}".strip(" ·"),
                            markdown="\n".join(lines),
                            template="green",
                            link_url=pr_link,
                            link_label="查看 PR",
                        )
                    lines = [
                        f"Fix pushed to `{pushed}`"
                        + (f" (commit `{sha[:12]}`)" if sha else "")
                        + "."
                    ]
                    if fix_title:
                        lines.append(f"**Commit:** {fix_title[:120]}")
                    return build_proactive_card(
                        title=f"✅ Fix Pushed · {pr_ref}".strip(" ·"),
                        markdown="\n".join(lines),
                        template="green",
                        link_url=pr_link,
                        link_label="Open PR",
                    )
                if zh:
                    kind_word = "草稿修复 PR" if is_draft else "修复 PR"
                    lines = [
                        f"已成功创建{kind_word}：**{fix_title or ref_label or pr_ref}**"
                    ]
                    if pr_url:
                        lines.append(f"**PR 链接：** {pr_url}")
                    if sha:
                        lines.append(f"**提交：** `{sha[:12]}`")
                    return build_proactive_card(
                        title=f"✅ 已创建{kind_word} · {pr_ref}".strip(" ·"),
                        markdown="\n".join(lines),
                        template="green",
                        link_url=pr_url or pr_link,
                        link_label="打开 GitHub PR" if pr_url else "查看 PR",
                        secondary_url=pr_link if (pr_url and pr_link) else "",
                        secondary_label="在控制台查看原 PR"
                        if (pr_url and pr_link)
                        else "",
                    )
                kind_word_en = "draft fix PR" if is_draft else "fix PR"
                lines = [
                    f"Opened {kind_word_en}: **{fix_title or ref_label or pr_ref}**"
                ]
                if pr_url:
                    lines.append(f"**PR:** {pr_url}")
                if sha:
                    lines.append(f"**Commit:** `{sha[:12]}`")
                return build_proactive_card(
                    title=f"✅ Opened {kind_word_en} · {pr_ref}".strip(" ·"),
                    markdown="\n".join(lines),
                    template="green",
                    link_url=pr_url or pr_link,
                    link_label="Open GitHub PR" if pr_url else "Open PR",
                    secondary_url=pr_link if (pr_url and pr_link) else "",
                    secondary_label="View PR in Dashboard"
                    if (pr_url and pr_link)
                    else "",
                )

            sent = await _send_to_users(
                ctx, recipients, "review_done", _build_fix_done, repo_hint=repo or None
            )
            return PlaybookResult(result={"sent": sent})

        if kind == str(ActionKind.CODE_UPDATE):
            recipients = []
            if rec is not None:
                for who in (
                    rec.action.provenance.requested_by,
                    rec.action.payload.get("approved_by"),
                    rec.action.draft_for,
                ):
                    if who:
                        recipients.append(str(who))
            owner = str(getattr(ctx.service, "owner", "") or "").strip()
            if owner:
                recipients.append(owner)
            repo = (rec.action.repo if rec else "") or event.repo or ""
            num = (
                rec.action.number
                if (rec is not None and rec.action.number is not None)
                else event.number
            )
            pushed = (
                str(raw_ref.get("pushed") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            sha = (
                str(raw_ref.get("sha") or "").strip()
                if isinstance(raw_ref, dict)
                else ""
            )
            pr_link = (
                feishu_pr_url(base_url, repo, num)
                if (base_url and repo and num is not None)
                else f"{base_url}/service"
                if base_url
                else ""
            )
            pr_ref = f"{repo}#{num}" if (repo and num is not None) else repo

            def _build_code_upd(_lg: str, zh: bool) -> dict[str, Any]:
                if zh:
                    lines = [f"自改进分支更新已推送至 {pr_ref or '服务仓库'}。"]
                    if pushed:
                        lines.append(f"**目标分支：** `{pushed}`")
                    if sha:
                        lines.append(f"**提交：** `{sha[:12]}`")
                    return build_proactive_card(
                        title=f"✅ 自改进 PR 已更新 · #{num}"
                        if num
                        else "✅ 自改进 PR 已更新",
                        markdown="\n".join(lines),
                        template="green",
                        link_url=pr_link,
                        link_label="查看 PR / 服务页",
                    )
                lines = [
                    f"Self-improvement branch updated for {pr_ref or 'code repo'}."
                ]
                if pushed:
                    lines.append(f"**Branch:** `{pushed}`")
                if sha:
                    lines.append(f"**Commit:** `{sha[:12]}`")
                return build_proactive_card(
                    title=f"✅ Self-improvement PR Updated · #{num}"
                    if num
                    else "✅ Self-improvement PR Updated",
                    markdown="\n".join(lines),
                    template="green",
                    link_url=pr_link,
                    link_label="Open PR / Service",
                )

            sent = await _send_to_users(
                ctx, recipients, "self_improve", _build_code_upd, repo_hint=repo or None
            )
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
                btns = merge_problem_buttons(repo, number, zh=zh)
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
                        actions=btns or None,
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
                    actions=btns or None,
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
        group_chats: list[str] = []
        if rec.action.kind == ActionKind.CODE_MERGE:
            items, idx = await _find_si_group_origin(
                ctx, rec.action.repo, rec.action.number
            )
            if idx is not None:
                entry = items[idx]
                cid = str(entry.get("feishu_chat_id") or "").strip()
                zh_grp = await _group_is_zh(
                    ctx.store,
                    str(entry.get("group_repo") or "").strip() or None,
                    str(entry.get("requested_by") or "").strip(),
                )
                if cid and await _send_group_card(ctx, cid, _build_fail("", zh_grp)):
                    group_chats.append(cid)
        elif rec.action.kind == ActionKind.SERVICE_DEPLOY:
            items = await _load_si_group_records(ctx.store)
            seen_cids: set[str] = set()
            for it in items:
                cid = str(it.get("feishu_chat_id") or "").strip()
                if (
                    not cid
                    or cid in seen_cids
                    or not it.get("merged_at")
                    or it.get("deployed_at")
                ):
                    continue
                if (
                    rec.action.repo
                    and it.get("repo")
                    and it.get("repo") != rec.action.repo
                ):
                    continue
                seen_cids.add(cid)
                zh_grp = await _group_is_zh(
                    ctx.store,
                    str(it.get("group_repo") or "").strip() or None,
                    str(it.get("requested_by") or "").strip(),
                )
                if await _send_group_card(ctx, cid, _build_fail("", zh_grp)):
                    group_chats.append(cid)
        return PlaybookResult(result={"sent": sent, "group_chats": group_chats})

    async def _on_question_asked(
        self, ctx: PlaybookContext, event: Event, base_url: str
    ) -> PlaybookResult:
        qid = str(event.payload.get("id") or "").strip()
        question = await ctx.store.get_question(qid) if qid else None
        asked_for = str(
            event.payload.get("asked_for")
            or (question.asked_for if question is not None else "")
            or ""
        ).strip()
        title = str(
            event.payload.get("title")
            or (question.title if question is not None else "")
            or ""
        ).strip()
        q_kind = str(
            (question.kind.value if question is not None else "")
            or event.payload.get("kind")
            or "permission"
        ).strip()
        detail_txt = ""
        paths: list[str] = []
        raw_options: list[dict[str, Any]] = []
        raw_inputs: list[dict[str, Any]] = []
        if question is not None:
            if question.detail:
                detail_txt, _ = redact_secrets(question.detail.strip())
            paths = list(question.paths or [])[:4]
            raw_options = [o.model_dump(mode="json") for o in (question.options or [])]
            raw_inputs = [iq.model_dump(mode="json") for iq in (question.inputs or [])]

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
            btns = question_action_buttons(qid, q_kind, raw_options, raw_inputs, zh=zh)
            lines: list[str] = [
                f"**{'对象' if zh else 'Target'}：** {ref_md}",
                f"**{'问题' if zh else 'Question'}：** {title or ('智能体正在等待你的确认' if zh else 'An agent is waiting for your answer.')}",
            ]
            if detail_txt:
                lines.append(f"**{'详情' if zh else 'Detail'}：** `{detail_txt[:300]}`")
            if paths:
                lines.append(
                    f"**{'涉及路径' if zh else 'Paths'}：** "
                    + ", ".join(f"`{p}`" for p in paths)
                )
            if qid:
                if btns:
                    lines.append(
                        f"\n💬 问题 `{qid}` · 可直接点击下方按钮响应，或回复：`允许 {qid}` / `拒绝 {qid}`"
                        if zh
                        else f"\n💬 Question `{qid}` · Click a button below or reply: `allow {qid}` / `deny {qid}`"
                    )
                else:
                    lines.append(
                        f"\n💬 问题 `{qid}` · 请回复 `回答 {qid} <你的回答>` 或前往「智能体提问」回复，回复后任务将继续执行。"
                        if zh
                        else f"\n💬 Question `{qid}` · Reply `answer {qid} <response>` or answer on the Questions page so the job can continue."
                    )
            else:
                lines.append(
                    "\n请前往「智能体提问」回复，回复后任务将继续执行。"
                    if zh
                    else "\nAnswer on the Questions page so the job can continue."
                )
            return build_proactive_card(
                title=(
                    f"❓ 智能体等待你的回复 · {ref}"
                    if zh
                    else f"❓ Agent Question Waiting · {ref}"
                ),
                markdown="\n".join(lines),
                template="orange",
                link_url=q_link,
                link_label="前往回复问题" if zh else "Answer Question",
                secondary_url=pr_link,
                secondary_label=("查看 PR" if zh else "Open PR") if pr_link else "",
                actions=btns or None,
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
