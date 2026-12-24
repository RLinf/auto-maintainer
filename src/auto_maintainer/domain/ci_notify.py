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

"""Pure rules and Feishu Interactive Card builders for proactive CI DM alerts.

Covers two maintainer-facing events on open, non-draft PRs:
1. Actionable / schedulable CI: a PR is ready for the repository's ``ci_gate``
   label or has fork workflow runs held for a maintainer's approval.
2. Failing CI: real (non-gate, non-summary, non-optional) checks fail on a PR,
   formatted with the PR link and a concise, secret-scrubbed failure summary.

No I/O; imports only sibling ``domain`` modules.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .clock import as_utc
from .feishu_prefs import ci_action_buttons
from .ids import short_sha
from .merge_gate import AWAITING_APPROVAL, GateResult
from .merge_schedule import ready_conditions
from .profile import RepoProfile
from .records import CiObservation
from .run_ci import CiView, latest_checks
from .secrets import redact_secrets
from .snapshot import (
    CheckConclusion,
    CheckRun,
    Mergeable,
    PrSnapshot,
    RepoInfo,
    ReviewEventState,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STAMP_RE = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s*")
_HIGH_SIGNAL_ERROR_RE = re.compile(
    r"(^FAILED\b|AssertionError|RuntimeError|TypeError|ValueError|ImportError|"
    r"ModuleNotFoundError|SyntaxError|FileNotFoundError|KeyError|AttributeError|"
    r"Segmentation fault|OOM|OutOfMemory|CUDA error|##\[error\]|exit code [1-9])",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(
    r"(error|failed|failure|exception|traceback|assert|fatal|timed out)",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")

MAX_CARD_FAILURES = 5
MAX_SUMMARY_CHARS = 180
APPROVE_MERGE_SETTLE_SECONDS = 60
_PASSING_CONCLUSIONS = frozenset(
    {
        CheckConclusion.SUCCESS,
        CheckConclusion.NEUTRAL,
        CheckConclusion.SKIPPED,
    }
)


def ci_notify_key(repo: str, number: int) -> str:
    """Where the store keeps a PR's proactive CI DM deduplication state."""
    return f"ci-notify:{repo}#{number}"


class CiNotifyState(BaseModel):
    """Deduplication markers for proactive CI Feishu DMs on one PR."""

    model_config = ConfigDict(extra="ignore")

    gated_notified: bool = False
    """Whether maintainers were already alerted that this PR awaits ``ci_gate``."""
    schedulable_notified: bool = False
    """Whether maintainers were already alerted that this PR entered the Merge Schedule's ready queue."""
    approval_key: str = ""
    """``<sha>:<sorted_run_ids>`` last alerted for held fork workflow approval."""
    failure_key: str = ""
    """``<sha>:<sorted_run_keys>`` last alerted for CI failures."""


class FailedCheckSummary(BaseModel):
    """One failing check rendered inside a proactive CI failure DM card."""

    name: str
    workflow: str | None = None
    conclusion: str | None = None
    details_url: str | None = None
    summary: str = ""


def _has_changes_requested(pr: PrSnapshot) -> bool:
    """Whether any reviewer's latest non-comment review on ``pr`` requests changes."""
    latest: dict[str, tuple[object, ReviewEventState]] = {}
    for r in pr.reviews:
        if r.state in (ReviewEventState.PENDING, ReviewEventState.COMMENTED):
            continue
        prev = latest.get(r.author)
        if prev is None or (
            r.submitted_at is not None
            and (prev[0] is None or r.submitted_at >= prev[0])  # type: ignore[operator]
        ):
            latest[r.author] = (r.submitted_at, r.state)
    return any(
        state == ReviewEventState.CHANGES_REQUESTED for _, state in latest.values()
    )


def is_ready_for_ci_gate(pr: PrSnapshot, profile: RepoProfile, view: CiView) -> bool:
    """Whether ``pr`` is ready for a maintainer to apply the ``ci_gate`` label:
    open, non-draft, missing ``ci_gate``, with no real CI failures, no merge
    conflicts, no blocking role labels, and no active ``CHANGES_REQUESTED`` review."""
    if view.state != "gated" or not view.label:
        return False
    if pr.is_draft or view.failed:
        return False
    if pr.mergeable == Mergeable.CONFLICTING:
        return False
    blocking = {profile.label_for(r) for r in profile.merge.blocking_roles} - {None}
    if blocking & set(pr.labels):
        return False
    return not _has_changes_requested(pr)


def effective_schedulable_ci_state(view: CiView, gate: GateResult) -> str:
    """Reconcile ``ci_view`` against the merge gate's required checks and workflows.

    ``ci_view`` inspects only checks already present on ``pr.checks``, so a PR
    whose lint job passed while a required check (e.g. ``simulator-ci``) has not
    reported yet—or whose required workflow had every job skipped—can look
    ``'passed'``. Downgrade ``'passed'`` whenever ``gate`` still has unmet
    ``check:*`` or ``workflow:*`` items so proactive Feishu cards never falsely
    claim CI has passed.
    """
    if view.state != "passed":
        return view.state
    ci_unmet = [
        item
        for item in gate.items
        if not item.ok and item.name.startswith(("check:", "workflow:"))
    ]
    if not ci_unmet:
        return "passed"
    if any(item.detail == AWAITING_APPROVAL for item in ci_unmet):
        return "approval"
    if any("running" in item.detail for item in ci_unmet):
        return "running"
    if any(
        item.detail == "failed" or item.detail.startswith("failed:")
        for item in ci_unmet
    ):
        return "failed"
    if gate.needs_ci_gate:
        return "gated"
    return "none"


def is_blocked_by_forge_rules(
    pr: PrSnapshot,
    profile: RepoProfile,
    info: RepoInfo,
    effective_ci_state: str,
) -> bool:
    """Whether GitHub's own ``merge_state`` shows the PR cannot be merged/scheduled
    for a reason beyond missing/pending CI or being behind the base branch.

    Suppresses false 'ready to merge' alerts when GitHub reports ``BLOCKED``
    even though every local check/workflow passed (e.g. an unconfigured ruleset
    requirement, signed-commit rule, required deployment, or workflow-scope
    restriction), as well as ``DIRTY`` or ``DRAFT`` states.
    """
    if pr.merge_state == "DRAFT":
        return True
    if pr.merge_state == "DIRTY" and "no_conflict" in ready_conditions(profile):
        return True
    if pr.merge_state != "BLOCKED" or info.merge_queue:
        return False
    if effective_ci_state != "passed":
        return False
    if pr.behind_base and (info.requires_up_to_date or profile.merge.update_branch):
        return False
    optional = {c.lower() for c in profile.ci.start.optional_checks}
    return not (
        optional
        and any(
            c.name.lower() in optional and c.conclusion not in _PASSING_CONCLUSIONS
            for c in latest_checks(pr.checks)
        )
    )


def approval_settle_delay(
    pr: PrSnapshot,
    now: datetime,
    *,
    effective_ci_state: str,
    window_seconds: int = APPROVE_MERGE_SETTLE_SECONDS,
) -> int | None:
    """Return seconds to defer a 'CI passed, ready to merge' alert right after
    an approval so a reviewer who clicks Approve and immediately merges does not
    receive a stale post-merge notification."""
    if effective_ci_state != "passed" or window_seconds <= 0:
        return None
    latest_approved: datetime | None = None
    for r in pr.reviews:
        if r.state != ReviewEventState.APPROVED or r.submitted_at is None:
            continue
        ts = as_utc(r.submitted_at)
        if latest_approved is None or ts > latest_approved:
            latest_approved = ts
    if latest_approved is None:
        return None
    elapsed = (as_utc(now) - latest_approved).total_seconds()
    if 0 <= elapsed < window_seconds:
        return max(1, math.ceil(window_seconds - elapsed))
    return None


def failing_checks_for_alert(
    pr: PrSnapshot, profile: RepoProfile, view: CiView
) -> list[CheckRun]:
    """Checks on ``pr`` that count as CI failures for proactive alerts: real
    failures (never gate, summary-only, or optional checks) plus cancelled checks
    when ``profile.ci.cancelled_is_failure`` is enabled."""
    del pr
    out: list[CheckRun] = list(view.failed)
    if profile.ci.cancelled_is_failure and view.cancelled:
        seen = {c.id for c in out}
        for c in view.cancelled:
            if c.id not in seen:
                out.append(c)
                seen.add(c.id)
    return out


def approval_dedupe_key(head_sha: str, run_ids: Sequence[int]) -> str:
    """Deterministic key for held fork workflow runs at ``head_sha``."""
    ids = ",".join(str(r) for r in sorted(set(run_ids)))
    return f"{head_sha}:{ids}" if ids else ""


def failure_dedupe_key(head_sha: str, checks: Sequence[CheckRun]) -> str:
    """Deterministic key for failing checks at ``head_sha``.

    Groups checks by workflow ``run_id`` (ignoring ``run_attempt``) so multiple
    matrix jobs failing sequentially AND retries/reruns of the same workflow run
    at the same commit do not spam duplicate failure alerts.
    """
    keys: set[str] = set()
    for c in checks:
        if c.run_id is not None:
            keys.add(f"run:{c.run_id}")
        else:
            keys.add(f"check:{c.workflow or ''}:{c.name}")
    return f"{head_sha}:{','.join(sorted(keys))}" if keys else ""


def is_flaky_or_infra_observation(obs: CiObservation | None) -> bool:
    """Whether a recorded CI observation classifies the failure as flaky or runner/infra."""
    if obs is None:
        return False
    if obs.root_cause is not None:
        return obs.root_cause.origin in ("flaky", "infra")
    return obs.category in ("flaky", "infra")


def is_flaky_or_retry_merge_alert(
    event: str,
    text: str,
    observations: Sequence[CiObservation] = (),
) -> bool:
    """Whether a scheduled-merge problem alert is purely flaky/infra/retry noise
    that should not be pushed to the team Feishu group."""
    low = (text or "").lower()
    if event == "merge.failed":
        if (
            "ci.rerun_failed failed" in low
            or "this workflow is already running" in low
            or "its ci was cancelled" in low
            or "was cancelled, again" in low
        ):
            return True
        if observations:
            latest_by_check: dict[str, CiObservation] = {}
            for obs in observations:
                latest_by_check[obs.check_name] = obs
            matched = [
                obs
                for name, obs in latest_by_check.items()
                if name and name.lower() in low
            ]
            if matched and all(is_flaky_or_infra_observation(o) for o in matched):
                return True
    return False


def is_held_fork_stalled_alert(event: str, text: str) -> bool:
    """Whether ``merge.stalled`` merely repeats a held fork workflow approval notice."""
    if event != "merge.stalled":
        return False
    low = (text or "").lower()
    return (
        "fork approval policy" in low
        or "from a fork" in low
        and ("holding" in low or "approv" in low)
    )


def _clean_line(raw: str, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    text = _ANSI_RE.sub("", raw or "")
    text = _STAMP_RE.sub("", text.strip())
    text = text.removeprefix("##[error]").strip()
    text, _ = redact_secrets(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        text = text[: max(1, max_chars - 1)].rstrip() + "…"
    return text


def extract_log_error_line(
    log_text: str | None, *, max_chars: int = MAX_SUMMARY_CHARS
) -> str:
    """Pick one concise, secret-scrubbed error line from a check log or summary."""
    if not log_text or not log_text.strip():
        return ""
    cleaned_lines: list[str] = []
    for raw in log_text.splitlines():
        line = _ANSI_RE.sub("", raw)
        line = _STAMP_RE.sub("", line.strip()).strip()
        if not line or set(line) <= {"-", "=", "*", "_", "~", "#"}:
            continue
        cleaned_lines.append(line)
    if not cleaned_lines:
        return ""
    for line in cleaned_lines:
        if _HIGH_SIGNAL_ERROR_RE.search(line):
            return _clean_line(line, max_chars)
    for line in cleaned_lines:
        if _ERROR_RE.search(line):
            return _clean_line(line, max_chars)
    return _clean_line(cleaned_lines[-1], max_chars)


def summarize_failed_check(
    check: CheckRun,
    *,
    observation: CiObservation | None = None,
    log_text: str | None = None,
    max_chars: int = MAX_SUMMARY_CHARS,
) -> FailedCheckSummary:
    """Build a concise summary for ``check`` from a recorded diagnosis, check
    summary, or raw log excerpt (without running an agent)."""
    summary = ""
    if observation is not None:
        if observation.root_cause is not None:
            rc = observation.root_cause
            raw = f"[{rc.origin}] {rc.failing}: {rc.cause}"
            summary = _clean_line(raw, max_chars)
        elif observation.explanation:
            raw = (
                f"[{observation.category}] {observation.explanation}"
                if observation.category and observation.category != "unknown"
                else observation.explanation
            )
            summary = _clean_line(raw, max_chars)
    if not summary and check.summary:
        summary = extract_log_error_line(check.summary, max_chars=max_chars)
    if not summary and log_text:
        summary = extract_log_error_line(log_text, max_chars=max_chars)
    return FailedCheckSummary(
        name=check.name,
        workflow=check.workflow,
        conclusion=str(check.conclusion) if check.conclusion else None,
        details_url=check.details_url,
        summary=summary,
    )


def _pr_link_line(
    pr: PrSnapshot,
    *,
    zh: bool,
    dashboard_url: str = "",
    author_open_id: str = "",
) -> str:
    title = pr.title.strip()
    if len(title) > 100:
        title = title[:99].rstrip() + "…"
    if dashboard_url:
        link = f"[#{pr.number} {title}]({dashboard_url})"
        if pr.url:
            link += f" ([GitHub]({pr.url}))"
    elif pr.url:
        link = f"[#{pr.number} {title}]({pr.url})"
    else:
        link = f"**#{pr.number}** {title}"
    sha = short_sha(pr.head_sha)
    oid = (author_open_id or "").strip()
    author_md = (
        f"<at id={oid}></at> (@{pr.author})"
        if oid.lower().startswith("ou_")
        else f"@{pr.author}"
    )
    if zh:
        return f"**PR：** {link}\n**仓库：** `{pr.repo}` · **作者：** {author_md} · **提交：** `{sha}`"
    return f"**PR:** {link}\n**Repo:** `{pr.repo}` · **Author:** {author_md} · **Head:** `{sha}`"


def build_feishu_ci_actionable_card(
    pr: PrSnapshot,
    *,
    kind: Literal["gated", "approval", "schedulable"],
    gate_label: str | None = None,
    ci_state: str = "",
    workflows: Sequence[str] = (),
    approve_url: str | None = None,
    note: str = "",
    dashboard_url: str = "",
    author_open_id: str = "",
    language: str = "zh",
) -> dict[str, Any]:
    """Build a proactive Feishu DM card notifying a maintainer of schedulable CI."""
    zh = language.lower().startswith("zh")
    lines = [
        _pr_link_line(
            pr, zh=zh, dashboard_url=dashboard_url, author_open_id=author_open_id
        )
    ]
    if kind == "approval":
        wf_list = (
            ", ".join(f"`{w}`" for w in workflows) if workflows else "GitHub Actions"
        )
        if zh:
            header_title = f"待批准 Fork CI · PR #{pr.number}"
            lines.append(f"**状态：** Fork PR 有待批准的工作流（{wf_list}）")
            if note:
                lines.append(f"**说明：** {note}")
            if approve_url:
                lines.append(f"**操作：** [前往 GitHub 批准运行]({approve_url})")
            lines.append(f"\n💬 可直接回复我：`给 #{pr.number} 跑 CI`")
        else:
            header_title = f"Held Fork CI Approval · PR #{pr.number}"
            lines.append(
                f"**Status:** Fork PR has workflow(s) awaiting approval ({wf_list})"
            )
            if note:
                lines.append(f"**Note:** {note}")
            if approve_url:
                lines.append(f"**Action:** [Approve runs on GitHub]({approve_url})")
            lines.append(f"\n💬 Reply directly here: `run ci #{pr.number}`")
        template = "orange"
    elif kind == "schedulable":
        if zh:
            if ci_state == "passed":
                header_title = f"可调度合并提醒 · PR #{pr.number}"
                status_line = "**状态：** PR 已通过审批与就绪检查，当前 CI 已通过，可直接加入合并队列。"
            elif ci_state == "approval":
                header_title = f"可调度 CI 提醒 · PR #{pr.number}"
                status_line = "**状态：** PR 已通过审批与就绪检查，Fork 工作流等待批准运行，可批准 CI 或加入合并队列。"
            elif ci_state == "running":
                header_title = f"可调度 CI 提醒 · PR #{pr.number}"
                status_line = "**状态：** PR 已通过审批与就绪检查，CI 正在运行中，可提前加入合并队列。"
            elif ci_state == "failed":
                header_title = f"可调度 CI 提醒 · PR #{pr.number}"
                status_line = "**状态：** PR 已通过审批与就绪检查，当前有失败的 CI 检查，可加入合并队列重跑或诊断。"
            else:
                header_title = f"可调度 CI 提醒 · PR #{pr.number}"
                status_line = "**状态：** PR 已通过审批与就绪检查，已进入可调度队列，可运行 CI 或加入合并队列。"
            lines.append(status_line)
            if note:
                lines.append(f"**说明：** {note}")
            lines.append(
                f"\n💬 可直接回复我：`把 #{pr.number} 加入合并队列` 或 `给 #{pr.number} 跑 CI`"
            )
        else:
            if ci_state == "passed":
                header_title = f"Ready to Schedule · PR #{pr.number}"
                status_line = "**Status:** PR meets all scheduling checks and CI passed; ready to add to the merge queue."
            elif ci_state == "approval":
                header_title = f"Schedulable CI · PR #{pr.number}"
                status_line = "**Status:** PR meets all scheduling checks with held fork workflow(s); ready to approve CI or schedule."
            elif ci_state == "running":
                header_title = f"Schedulable CI · PR #{pr.number}"
                status_line = "**Status:** PR meets all scheduling checks while CI is running; ready to add to the merge queue."
            elif ci_state == "failed":
                header_title = f"Schedulable CI · PR #{pr.number}"
                status_line = "**Status:** PR meets all scheduling checks with failing CI; ready to schedule for rerun/diagnosis."
            else:
                header_title = f"Schedulable CI · PR #{pr.number}"
                status_line = "**Status:** PR meets all scheduling checks and is ready to run CI or enter the merge queue."
            lines.append(status_line)
            if note:
                lines.append(f"**Note:** {note}")
            lines.append(
                f"\n💬 Reply directly here: `schedule merge #{pr.number}` or `run ci #{pr.number}`"
            )
        template = "turquoise"
    else:
        label_disp = f"`{gate_label}`" if gate_label else "`ci_gate`"
        if zh:
            header_title = f"可调度 CI 提醒 · PR #{pr.number}"
            lines.append(
                f"**状态：** PR 已就绪，等待添加 CI 门禁标签 {label_disp} 以触发 CI。"
            )
            if note:
                lines.append(f"**说明：** {note}")
            lines.append(
                f"\n💬 可直接回复我：`给 #{pr.number} 跑 CI` 或 `把 #{pr.number} 加入合并队列`"
            )
        else:
            header_title = f"Actionable CI · PR #{pr.number}"
            lines.append(
                f"**Status:** PR is ready for the {label_disp} gate label to start CI."
            )
            if note:
                lines.append(f"**Note:** {note}")
            lines.append(
                f"\n💬 Reply directly here: `run ci #{pr.number}` or `schedule merge #{pr.number}`"
            )
        template = "turquoise"

    if dashboard_url:
        lines.append(
            f"[在控制台查看 PR]({dashboard_url})"
            if zh
            else f"[View PR in Dashboard]({dashboard_url})"
        )

    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(lines)}]
    actions = ci_action_buttons(pr.repo, pr.number, kind, ci_state=ci_state, zh=zh)
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": template,
        },
        "elements": elements,
    }


def build_feishu_ci_failure_card(
    pr: PrSnapshot,
    failures: Sequence[FailedCheckSummary],
    *,
    dashboard_url: str = "",
    author_open_id: str = "",
    language: str = "zh",
) -> dict[str, Any]:
    """Build a proactive Feishu DM card notifying a maintainer of CI failures."""
    zh = language.lower().startswith("zh")
    count = len(failures)
    lines = [
        _pr_link_line(
            pr, zh=zh, dashboard_url=dashboard_url, author_open_id=author_open_id
        )
    ]
    lines.append(
        f"\n**失败检查 ({count})：**" if zh else f"\n**Failed checks ({count}):**"
    )
    for item in list(failures)[:MAX_CARD_FAILURES]:
        label = (
            f"[{item.name}]({item.details_url})"
            if item.details_url
            else f"**{item.name}**"
        )
        meta_parts: list[str] = []
        if item.workflow and item.workflow != item.name:
            meta_parts.append(item.workflow)
        if item.conclusion and item.conclusion != "failure":
            meta_parts.append(item.conclusion)
        meta = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        if item.summary:
            lines.append(f"- {label}{meta}: {item.summary}")
        else:
            lines.append(f"- {label}{meta}")
    extra = count - MAX_CARD_FAILURES
    if extra > 0:
        lines.append(
            f"- ……另有 {extra} 项失败检查"
            if zh
            else f"- …and {extra} more failed check(s)"
        )

    if zh:
        header_title = f"CI 失败提醒 · PR #{pr.number}"
        lines.append(
            f"\n💬 可直接回复我：`诊断 #{pr.number} 的 CI` / `帮我重跑 #{pr.number} 的 CI` / `修复 #{pr.number} 的 CI`"
        )
        if dashboard_url:
            lines.append(f"[在控制台查看 PR]({dashboard_url})")
    else:
        header_title = f"CI Failure Alert · PR #{pr.number}"
        lines.append(
            f"\n💬 Reply directly here: `diagnose ci #{pr.number}` / `rerun ci #{pr.number}` / `fix ci #{pr.number}`"
        )
        if dashboard_url:
            lines.append(f"[View PR in Dashboard]({dashboard_url})")

    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(lines)}]
    actions = ci_action_buttons(pr.repo, pr.number, "failed", zh=zh)
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": "red",
        },
        "elements": elements,
    }
