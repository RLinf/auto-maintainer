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

"""Pure state models and Feishu card builders for watching ``code_repo``.

Tracks newly opened PRs on the service's own repository (including PRs opened
outside self-improvement) and newly available commits on its default branch
waiting to be deployed. Zero I/O.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .feishu_prefs import (
    build_proactive_card,
    feishu_button,
    self_improve_deploy_buttons,
)
from .forges import info_of, parse_repo
from .ports import UpdateStatus
from .secrets import redact_secrets
from .snapshot import PrSnapshot

SERVICE_WATCH_STATE_KEY = "service-watch:state"
MAX_NOTIFIED_PRS = 200
MAX_DEPLOY_COMMITS_SHOWN = 8


class ServiceWatchState(BaseModel):
    """Deduplication markers for proactive ``code_repo`` Feishu alerts."""

    model_config = ConfigDict(extra="ignore")

    notified_prs: list[int] = Field(default_factory=list)
    """PR numbers on ``code_repo`` already alerted (either by ``code.pr`` or watcher)."""
    notified_deploy_sha: str = ""
    """Upstream default-branch tip SHA last alerted as deployable."""


def parse_service_watch_state(raw: Any) -> ServiceWatchState:
    if isinstance(raw, ServiceWatchState):
        return raw
    if isinstance(raw, dict):
        try:
            return ServiceWatchState.model_validate(raw)
        except Exception:
            return ServiceWatchState()
    return ServiceWatchState()


def record_notified_pr(state: ServiceWatchState, number: int) -> ServiceWatchState:
    """Return a copy of ``state`` recording ``number`` as already alerted."""
    if number <= 0 or number in state.notified_prs:
        return state
    kept = [*state.notified_prs, number][-MAX_NOTIFIED_PRS:]
    return state.model_copy(update={"notified_prs": kept})


def compare_web_url(code_repo: str, base_sha: str, head_sha: str) -> str:
    """Forge compare URL between ``base_sha`` and ``head_sha`` when available."""
    if not code_repo or not base_sha or not head_sha:
        return ""
    info = info_of(code_repo)
    base = info.web_url.rstrip("/")
    if not base:
        return ""
    try:
        path = parse_repo(code_repo).path
    except ValueError:
        path = code_repo
    if info.kind == "gitlab":
        return f"{base}/{path}/-/compare/{base_sha[:12]}...{head_sha[:12]}"
    return f"{base}/{path}/compare/{base_sha[:12]}...{head_sha[:12]}"


def build_feishu_service_pr_card(
    code_repo: str,
    pr: PrSnapshot,
    *,
    ci_status: str,
    ci_failed: list[str],
    ready_to_merge: bool,
    merge_blocker: str | None = None,
    base_url: str = "",
    zh: bool = True,
) -> dict[str, Any]:
    """Build a Feishu DM card alerting the service owner of a new ``code_repo`` PR."""
    b = (base_url or "").rstrip("/")
    service_url = f"{b}/service" if b else ""
    title_clean, _ = redact_secrets(pr.title.strip() or f"PR #{pr.number}")
    pr_md = (
        f"[#{pr.number} {title_clean}]({pr.url})"
        if pr.url
        else f"**#{pr.number}** {title_clean}"
    )

    ci_label_zh = {
        "passed": "✅ 已通过",
        "running": "⏳ 运行中",
        "failed": "❌ 失败",
        "none": "— 暂无检查",
    }.get(ci_status, ci_status)
    ci_label_en = {
        "passed": "✅ Passed",
        "running": "⏳ Running",
        "failed": "❌ Failed",
        "none": "— No checks",
    }.get(ci_status, ci_status)

    lines: list[str] = []
    if zh:
        lines.append(f"**PR：** {pr_md}")
        lines.append(
            f"**仓库：** `{code_repo}` · **作者：** @{pr.author} · **分支：** `{pr.head_ref}` → `{pr.base_ref}`"
        )
        ci_line = f"**CI 状态：** {ci_label_zh}"
        if ci_failed:
            ci_line += f"（{', '.join(ci_failed[:4])}）"
        lines.append(ci_line)
        if merge_blocker and not ready_to_merge:
            lines.append(f"**合并状态：** {merge_blocker}")
        elif ready_to_merge:
            lines.append("**合并状态：** 可直接合并")
    else:
        lines.append(f"**PR:** {pr_md}")
        lines.append(
            f"**Repo:** `{code_repo}` · **Author:** @{pr.author} · **Branch:** `{pr.head_ref}` → `{pr.base_ref}`"
        )
        ci_line = f"**CI:** {ci_label_en}"
        if ci_failed:
            ci_line += f" ({', '.join(ci_failed[:4])})"
        lines.append(ci_line)
        if merge_blocker and not ready_to_merge:
            lines.append(f"**Merge status:** {merge_blocker}")
        elif ready_to_merge:
            lines.append("**Merge status:** Ready to merge")

    actions: list[dict[str, Any]] = [
        feishu_button(
            ("🔀 批准并合并 PR" if zh else "🔀 Approve & merge PR"),
            {"am_action": "code_merge", "number": pr.number},
            kind="primary" if ready_to_merge else "default",
        )
    ]
    template = "green" if ready_to_merge else "red" if ci_status == "failed" else "blue"
    return build_proactive_card(
        title=(
            f"🔀 新的 auto-maintainer PR · #{pr.number}"
            if zh
            else f"🔀 New auto-maintainer PR · #{pr.number}"
        ),
        markdown="\n".join(lines),
        template=template,
        link_url=pr.url or service_url,
        link_label=("查看 GitHub PR" if pr.url else "前往服务页")
        if zh
        else ("Open PR" if pr.url else "Open Service"),
        secondary_url=service_url if pr.url else "",
        secondary_label=("前往服务页处理" if zh else "Open Service") if pr.url else "",
        actions=actions,
    )


def build_feishu_service_deploy_card(
    code_repo: str,
    branch: str,
    status: UpdateStatus,
    *,
    base_url: str = "",
    zh: bool = True,
) -> dict[str, Any]:
    """Build a Feishu DM card alerting the service owner of new deployable commits."""
    b = (base_url or "").rstrip("/")
    service_url = f"{b}/service" if b else ""
    upstream = (status.upstream_sha or "").strip()
    running = (status.running_sha or "").strip()
    cmp_url = compare_web_url(code_repo, running, upstream)
    count = len(status.pending)

    commit_lines: list[str] = []
    for c in status.pending[:MAX_DEPLOY_COMMITS_SHOWN]:
        subj, _ = redact_secrets((c.subject or "").strip())
        if len(subj) > 84:
            subj = subj[:83].rstrip() + "…"
        who = f" ({c.author})" if c.author else ""
        commit_lines.append(f"- `{c.sha[:8]}` {subj}{who}")
    extra = count - len(commit_lines)
    if extra > 0:
        commit_lines.append(
            f"- … 及另外 {extra} 条提交" if zh else f"- … and {extra} more commit(s)"
        )

    lines: list[str] = []
    if zh:
        lines.append(
            f"**仓库：** `{code_repo}` · **分支：** `{branch}` · **待部署：** {count} 条提交"
        )
        if running and upstream:
            ver = f"`{running[:8]}` → `{upstream[:8]}`"
            lines.append(
                f"**版本变更：** [{ver}]({cmp_url})"
                if cmp_url
                else f"**版本变更：** {ver}"
            )
        if status.dirty:
            lines.append("⚠️ 当前运行目录存在未提交本地修改，部署前请先检查。")
        if commit_lines:
            lines.append("**新增提交：**\n" + "\n".join(commit_lines))
    else:
        lines.append(
            f"**Repo:** `{code_repo}` · **Branch:** `{branch}` · **Pending:** {count} commit(s)"
        )
        if running and upstream:
            ver = f"`{running[:8]}` → `{upstream[:8]}`"
            lines.append(
                f"**Commits:** [{ver}]({cmp_url})" if cmp_url else f"**Commits:** {ver}"
            )
        if status.dirty:
            lines.append("⚠️ Working checkout has local uncommitted changes.")
        if commit_lines:
            lines.append("**New commits:**\n" + "\n".join(commit_lines))

    return build_proactive_card(
        title=(
            f"🚀 有新的 auto-maintainer 可部署提交 ({count})"
            if zh
            else f"🚀 New auto-maintainer commits to deploy ({count})"
        ),
        markdown="\n\n".join(lines),
        template="turquoise",
        link_url=service_url or cmp_url,
        link_label=("前往服务页部署" if service_url else "查看提交差异")
        if zh
        else ("Open Service" if service_url else "Compare commits"),
        secondary_url=cmp_url if (service_url and cmp_url) else "",
        secondary_label=("查看提交差异" if zh else "Compare commits")
        if (service_url and cmp_url)
        else "",
        actions=self_improve_deploy_buttons(upstream, zh=zh)
        if upstream and not status.dirty
        else None,
    )
