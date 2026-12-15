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

"""Pure rules, state models, and Feishu card builders for default-branch CI.

Tracks the health of each managed repository's default branch (for example
``main``) after PRs merge: evaluates commit checks using the same gate/summary/
optional exclusions as PR CI, extracts rerunnable workflow runs, and builds
interactive Feishu alert cards. Zero I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .ci_notify import MAX_CARD_FAILURES, FailedCheckSummary
from .clock import utc_now
from .feishu_prefs import (
    branch_ci_action_buttons,
    build_proactive_card,
    feishu_mention,
    feishu_pr_url,
)
from .forges import info_of, parse_repo
from .ids import short_sha
from .profile import CiStart, RepoProfile
from .run_ci import RerunTarget, latest_checks
from .secrets import redact_secrets
from .snapshot import CheckConclusion, CheckRun, CheckStatus


def branch_ci_state_key(repo: str) -> str:
    """Where the store keeps a repository's latest default-branch CI snapshot."""
    return f"branch-ci:{repo}"


def branch_ci_notify_key(repo: str) -> str:
    """Where the store keeps a repository's default-branch CI alert deduplication state."""
    return f"branch-ci-notify:{repo}"


class RecentMergedPr(BaseModel):
    """A recently merged PR that may explain a default-branch CI failure."""

    model_config = ConfigDict(extra="ignore")

    number: int
    title: str = ""
    author: str = ""
    url: str = ""
    merged_at: datetime | None = None


class BranchCiSnapshot(BaseModel):
    """Latest polled CI state on a repository's default branch."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    branch: str = "main"
    sha: str
    state: Literal["none", "running", "failed", "passed"] = "none"
    passed: int = 0
    running: int = 0
    failed: list[CheckRun] = Field(default_factory=list)
    cancelled: list[CheckRun] = Field(default_factory=list)
    checks: list[CheckRun] = Field(default_factory=list)
    recent_merged_prs: list[RecentMergedPr] = Field(default_factory=list)
    checked_at: datetime = Field(default_factory=utc_now)


class BranchCiNotifyState(BaseModel):
    """Deduplication marker for proactive default-branch CI Feishu alerts."""

    model_config = ConfigDict(extra="ignore")

    failure_key: str = ""
    notified_at: str = ""


def _named(check: CheckRun, names: set[str]) -> bool:
    low = check.name.lower()
    return low in names or low.split(" / ")[-1] in names


def evaluate_branch_checks(
    checks: list[CheckRun], profile: RepoProfile | None = None
) -> tuple[
    Literal["none", "running", "failed", "passed"],
    list[CheckRun],
    list[CheckRun],
    int,
    int,
    list[CheckRun],
]:
    """Evaluate default-branch commit checks using the repository's CI rules.

    Returns ``(state, real_failed, cancelled, running_count, passed_count, latest)``.
    """
    start = profile.ci.start if profile is not None else CiStart()
    gates = {j.lower() for j in start.gate_jobs}
    summaries = {j.lower() for j in start.summary_jobs}
    optional = {j.lower() for j in start.optional_checks}
    latest = latest_checks(checks)

    done = [c for c in latest if c.status == CheckStatus.COMPLETED]
    failed = [c for c in done if c.failed]
    cancelled = [c for c in done if c.conclusion == CheckConclusion.CANCELLED]
    real = [
        c
        for c in failed
        if not _named(c, gates) and not _named(c, summaries) and not _named(c, optional)
    ]
    running = sum(1 for c in latest if c.status != CheckStatus.COMPLETED)
    passed = sum(
        1
        for c in done
        if c.conclusion
        in (CheckConclusion.SUCCESS, CheckConclusion.NEUTRAL, CheckConclusion.SKIPPED)
    )
    if running:
        state: Literal["none", "running", "failed", "passed"] = "running"
    elif real or (
        cancelled and profile is not None and profile.ci.cancelled_is_failure
    ):
        state = "failed"
    else:
        summary_failed = [c for c in failed if _named(c, summaries)]
        if summary_failed:
            real = summary_failed
            state = "failed"
        elif latest:
            state = "passed"
        else:
            state = "none"
    return state, real, cancelled, running, passed, latest


def branch_failing_checks(
    checks: list[CheckRun], profile: RepoProfile | None = None
) -> list[CheckRun]:
    """Failed default-branch checks to alert on, diagnose, or fix."""
    _, real, cancelled, _, _, _ = evaluate_branch_checks(checks, profile)
    out = list(real)
    if profile is not None and profile.ci.cancelled_is_failure and cancelled:
        seen = {c.id for c in out}
        for c in cancelled:
            if c.id not in seen:
                out.append(c)
                seen.add(c.id)
    return out


def branch_rerun_targets(
    checks: list[CheckRun], profile: RepoProfile | None = None
) -> list[RerunTarget]:
    """Deduplicated failed workflow runs on the default branch that can be rerun."""
    seen: set[int] = set()
    targets: list[RerunTarget] = []
    for c in branch_failing_checks(checks, profile):
        if c.run_id is None or c.run_id in seen:
            continue
        seen.add(c.run_id)
        targets.append(
            RerunTarget(run_id=c.run_id, attempt=c.run_attempt, workflow=c.workflow)
        )
    return targets


def commit_web_url(repo: str, sha: str) -> str:
    """Web URL for a commit on ``repo``'s forge, when known."""
    if not repo or not sha:
        return ""
    info = info_of(repo)
    base = info.web_url.rstrip("/")
    if not base:
        return ""
    try:
        path = parse_repo(repo).path
    except ValueError:
        path = repo
    if info.kind == "gitlab":
        return f"{base}/{path}/-/commit/{sha}"
    return f"{base}/{path}/commit/{sha}"


def build_feishu_branch_ci_failure_card(
    snapshot: BranchCiSnapshot,
    summaries: Sequence[FailedCheckSummary],
    *,
    dashboard_url: str = "",
    author_open_ids: Mapping[str, str] | None = None,
    has_rerunnable: bool = True,
    language: str = "zh",
) -> dict[str, Any]:
    """Build a proactive Feishu card alerting maintainers of failing default-branch CI."""
    zh = not (language or "zh").lower().startswith("en")
    sha_short = short_sha(snapshot.sha)
    commit_url = commit_web_url(snapshot.repo, snapshot.sha)
    sha_md = f"[`{sha_short}`]({commit_url})" if commit_url else f"`{sha_short}`"
    base_url = (dashboard_url or "").rstrip("/")
    ci_url = f"{base_url}/ci" if base_url else ""

    lines: list[str] = []
    if zh:
        lines.append(
            f"**仓库：** `{snapshot.repo}` · **分支：** `{snapshot.branch}` · **提交：** {sha_md}"
        )
    else:
        lines.append(
            f"**Repo:** `{snapshot.repo}` · **Branch:** `{snapshot.branch}` · **Commit:** {sha_md}"
        )

    if snapshot.recent_merged_prs:
        oids = {
            k.strip().lower(): v.strip() for k, v in (author_open_ids or {}).items()
        }
        pr_bits: list[str] = []
        for mp in snapshot.recent_merged_prs[:3]:
            pr_link = feishu_pr_url(base_url, snapshot.repo, mp.number) or mp.url
            title = mp.title.strip()
            if len(title) > 64:
                title = title[:63].rstrip() + "…"
            label = f"#{mp.number}" + (f" {title}" if title else "")
            ref = f"[{label}]({pr_link})" if pr_link else f"**{label}**"
            who = ""
            if mp.author:
                mention = feishu_mention(
                    oids.get(mp.author.lower(), ""), f"@{mp.author}"
                )
                who = f" ({mention})"
            pr_bits.append(f"- {ref}{who}")
        hdr = "**近期合入 PR：**" if zh else "**Recently merged PR(s):**"
        lines.append(hdr + "\n" + "\n".join(pr_bits))

    shown = list(summaries[:MAX_CARD_FAILURES])
    extra = len(summaries) - len(shown)
    fail_lines: list[str] = []
    for item in shown:
        label = f"{item.workflow} / {item.name}" if item.workflow else item.name
        head = f"[{label}]({item.details_url})" if item.details_url else f"**{label}**"
        if item.summary:
            clean, _ = redact_secrets(item.summary)
            fail_lines.append(f"- {head} — {clean}")
        else:
            fail_lines.append(f"- {head}")
    if extra > 0:
        fail_lines.append(
            f"- … 及另外 {extra} 项失败" if zh else f"- … and {extra} more failed"
        )
    if fail_lines:
        hdr = (
            f"**失败检查 ({len(summaries)})：**"
            if zh
            else f"**Failed checks ({len(summaries)}):**"
        )
        lines.append(hdr + "\n" + "\n".join(fail_lines))

    if zh:
        lines.append(
            "可直接下方一键重跑、诊断根因，或让智能体基于个人 Fork 创建修复 PR。"
        )
    else:
        lines.append(
            "Use the buttons below to rerun failed jobs, diagnose the root cause, "
            "or have an agent draft a fix PR from your fork."
        )

    title = (
        f"🚨 主分支 CI 失败 · {snapshot.repo} ({snapshot.branch})"
        if zh
        else f"🚨 Default branch CI failed · {snapshot.repo} ({snapshot.branch})"
    )
    return build_proactive_card(
        title=title,
        markdown="\n\n".join(lines),
        template="red",
        link_url=ci_url or commit_url,
        link_label=("查看 CI 健康页" if ci_url else "查看 GitHub 提交")
        if zh
        else ("Open CI Health" if ci_url else "View commit"),
        secondary_url=commit_url if (ci_url and commit_url) else "",
        secondary_label=("查看 GitHub 提交" if zh else "GitHub commit")
        if (ci_url and commit_url)
        else "",
        actions=branch_ci_action_buttons(
            snapshot.repo, has_rerunnable=has_rerunnable, zh=zh
        ),
    )
