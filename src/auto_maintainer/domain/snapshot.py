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

"""Read models of forge state: repositories, pull requests, issues, and checks.

A ``PrSnapshot`` is one consistent read of a pull request at one head SHA. Forge
adapters build snapshots; everything else only reads them.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_TRAILER_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):\s*(.+?)\s*$")


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class RepoInfo(_Model):
    """Repository-level facts the service needs."""

    name: str
    default_branch: str = "main"
    default_branch_sha: str | None = None
    private: bool = False
    labels: list[str] = Field(default_factory=list)
    required_checks: list[str] | None = None
    """Check names that branch protection requires; ``None`` when unreadable."""
    requires_up_to_date: bool | None = None
    required_approvals: int | None = None
    requires_code_owner_reviews: bool | None = None
    requires_last_push_approval: bool | None = None
    """The newest push must be approved by someone other than who pushed it, so an
    approval of an earlier commit does not satisfy the branch."""
    dismisses_stale_reviews: bool | None = None
    """GitHub dismisses approvals when new commits change the diff."""
    """Whether the default branch waits for a code owner's approval of the files
    they own; ``None`` when unreadable."""
    merge_methods: list[Literal["squash", "merge", "rebase"]] | None = None
    """The ways the repository lets a PR merge, in GitHub's terms, as its settings and
    the default branch's rulesets allow; ``None`` when unreadable."""
    requires_thread_resolution: bool | None = None
    """The default branch waits until every review conversation is resolved;
    ``None`` when unreadable."""
    merge_queue: bool | None = None
    """The default branch takes merges only through the forge's merge queue."""
    service_bypasses_rules: bool | None = None
    """Whether the service's own account may merge past the default branch's rules:
    a ruleset that lets it bypass, or branch protection it administers that does not
    hold admins to it. ``False`` means the forge refuses any merge of its that a rule
    blocks; ``None`` when unreadable."""
    fork_approval: str | None = None
    """Whose workflow runs from forks wait for a maintainer to approve them, in
    GitHub's terms (``first_time_contributors_new_to_github``,
    ``first_time_contributors``, ``all_external_contributors``); ``None`` when
    unreadable or not GitHub."""


class PrFile(_Model):
    path: str
    additions: int = 0
    deletions: int = 0
    change_type: str = "MODIFIED"


class Commit(_Model):
    sha: str
    message: str = ""
    author_login: str | None = None
    author_name: str | None = None
    author_email: str | None = None
    committed_at: datetime | None = None
    """When it was committed, as the forge reports it (a rebase sets it anew)."""

    @property
    def subject(self) -> str:
        return self.message.splitlines()[0] if self.message else ""

    @property
    def trailers(self) -> list[tuple[str, str]]:
        """``(key, value)`` trailer pairs at the end of the message (after the subject).

        Handles CRLF line endings, trailing ``# ...`` comment blocks (such as
        git's ``# Conflicts:``), blank lines between trailers, and trailers
        attached directly to the last body line.
        """
        lines = self.message.replace("\r\n", "\n").replace("\r", "\n").splitlines()
        if len(lines) < 2:
            return []
        i = len(lines) - 1
        while i >= 1:
            s = lines[i].strip()
            if not s or s.startswith("#"):
                i -= 1
                continue
            break
        found: list[tuple[str, str]] = []
        while i >= 1:
            s = lines[i].strip()
            if not s:
                j = i - 1
                while j >= 1 and not lines[j].strip():
                    j -= 1
                if j >= 1 and _TRAILER_RE.match(lines[j].strip()):
                    i = j
                    continue
                break
            m = _TRAILER_RE.match(s)
            if not m:
                break
            found.append((m.group(1), m.group(2)))
            i -= 1
        found.reverse()
        return found


class ReviewEventState(StrEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    COMMENTED = "COMMENTED"
    DISMISSED = "DISMISSED"
    PENDING = "PENDING"


class Review(_Model):
    id: int
    author: str
    state: ReviewEventState
    body: str = ""
    submitted_at: datetime | None = None
    commit_sha: str | None = None
    author_permission: str | None = None
    """The reviewer's role on the repository, when the adapter knows it."""


class IssueComment(_Model):
    id: int
    author: str
    body: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ThreadComment(_Model):
    id: int
    author: str
    body: str = ""
    commit_sha: str | None = None
    """The commit the comment was written on (``originalCommit`` on GitHub), when known."""
    created_at: datetime | None = None


class ReviewThread(_Model):
    id: str
    is_resolved: bool = False
    is_outdated: bool = False
    path: str | None = None
    line: int | None = None
    comments: list[ThreadComment] = Field(default_factory=list)


class CheckStatus(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class CheckConclusion(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    NEUTRAL = "neutral"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    TIMED_OUT = "timed_out"
    ACTION_REQUIRED = "action_required"
    STALE = "stale"
    STARTUP_FAILURE = "startup_failure"


CiVerdict = Literal["passed", "failed", "pending", "unknown"]

FAILED_CONCLUSIONS = frozenset(
    {
        "failure",
        "timed_out",
        "startup_failure",
        "action_required",
    }
)


def ci_verdict(checks: Sequence[CheckRun]) -> CiVerdict:
    """What a commit's checks say as a whole: ``failed`` once one failed, else
    ``pending`` while one runs, ``passed`` when every one succeeded (or was neutral
    or skipped) and at least one succeeded, else ``unknown``: no checks, or one was
    cancelled or went stale (a newer push cancels an older commit's run)."""
    if any(c.conclusion in FAILED_CONCLUSIONS for c in checks):
        return "failed"
    if any(c.status != CheckStatus.COMPLETED for c in checks):
        return "pending"
    ok = {CheckConclusion.SUCCESS, CheckConclusion.NEUTRAL, CheckConclusion.SKIPPED}
    if (
        checks
        and all(c.conclusion in ok for c in checks)
        and any(c.conclusion == CheckConclusion.SUCCESS for c in checks)
    ):
        return "passed"
    return "unknown"


class CheckRun(_Model):
    """One check on the head commit, usually a CI job."""

    id: int
    name: str
    workflow: str | None = None
    status: CheckStatus = CheckStatus.QUEUED
    conclusion: CheckConclusion | None = None
    run_id: int | None = None
    run_attempt: int | None = None
    details_url: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    summary: str | None = None

    @property
    def awaiting_approval(self) -> bool:
        """A workflow GitHub holds until a maintainer approves running it; it has
        not run, so it neither passed nor failed. Another app's check that asks for
        action (DCO's missing sign-off) is a check that did not pass, not a hold."""
        return (
            self.conclusion == CheckConclusion.ACTION_REQUIRED
            and self.run_id is not None
            and self.workflow is not None
        )

    @property
    def failed(self) -> bool:
        return self.conclusion in {
            CheckConclusion.FAILURE,
            CheckConclusion.TIMED_OUT,
            CheckConclusion.STARTUP_FAILURE,
        }


class Mergeable(StrEnum):
    MERGEABLE = "MERGEABLE"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"


class PrState(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    MERGED = "MERGED"


class PrSnapshot(_Model):
    """A pull request at one head SHA."""

    repo: str
    number: int
    title: str
    body: str = ""
    author: str
    author_association: str = "NONE"
    is_draft: bool = False
    state: PrState = PrState.OPEN
    base_ref: str = "main"
    head_ref: str = ""
    head_sha: str
    head_repo: str | None = None
    review_decision: str | None = None
    """GitHub's own verdict on the branch's review rules for this PR: ``APPROVED``,
    ``CHANGES_REQUESTED``, or ``REVIEW_REQUIRED``; ``None`` where the branch requires
    no review, or the forge does not say."""
    maintainer_can_modify: bool | None = None
    """Whether people who may write to the PR's repository may push to its branch:
    for a fork, whether its author allowed it; ``None`` when the forge did not say."""
    url: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    labels: list[str] = Field(default_factory=list)
    files: list[PrFile] = Field(default_factory=list)
    commits: list[Commit] = Field(default_factory=list)
    reviews: list[Review] = Field(default_factory=list)
    comments: list[IssueComment] = Field(default_factory=list)
    threads: list[ReviewThread] = Field(default_factory=list)
    checks: list[CheckRun] = Field(default_factory=list)
    mergeable: Mergeable = Mergeable.UNKNOWN
    behind_base: bool | None = None
    merge_state: str | None = None
    """The forge's own verdict on merging the PR now, in GitHub's terms
    (``mergeStateStatus``: ``CLEAN``, ``BLOCKED``, ``BEHIND``, ``DIRTY``,
    ``UNSTABLE``, ``HAS_HOOKS``, ``DRAFT``, ``UNKNOWN``); ``None`` where the forge
    gives none."""
    additions: int = 0
    deletions: int = 0
    requested_reviewers: list[str] = Field(default_factory=list)
    """People asked to review it on the forge; teams are in ``requested_teams``."""
    requested_directly: list[str] = Field(default_factory=list)
    """Of ``requested_reviewers``, those a person asked, not the forge on its own for
    a code owner (GitHub's ``asCodeOwner``): the poller gives them the reviewer role
    (``engine/poller.py:sync_roles``)."""
    requested_teams: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)
    """People the forge lists as the PR's assignees."""

    def fingerprint(self) -> str:
        """A hash of the fields whose change produces an event."""
        data = {
            "head": self.head_sha,
            "title": self.title,
            "body": self.body,
            "draft": self.is_draft,
            "state": self.state,
            "labels": sorted(self.labels),
            "reviews": [r.id for r in self.reviews],
            "comments": [
                (c.id, c.updated_at.isoformat() if c.updated_at else "")
                for c in self.comments
            ],
            "threads": [(t.id, t.is_resolved, len(t.comments)) for t in self.threads],
            "checks": [(c.id, c.status, c.conclusion) for c in self.checks],
            "mergeable": self.mergeable,
            "review_decision": self.review_decision,
        }
        return hashlib.sha256(json.dumps(data, default=str).encode()).hexdigest()[:20]

    @property
    def paths(self) -> list[str]:
        return [f.path for f in self.files]


class LinkedPr(_Model):
    """A pull request referenced from an issue's timeline, body, or comments
    (in the same repository or a companion repository on the same forge)."""

    repo: str
    number: int
    title: str = ""
    state: str = "OPEN"
    is_draft: bool = False
    author: str = ""
    url: str = ""
    updated_at: datetime | None = None
    merged_at: datetime | None = None


class IssueSnapshot(_Model):
    repo: str
    number: int
    title: str
    body: str = ""
    author: str
    state: str = "OPEN"
    labels: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    url: str = ""
    comments_count: int = 0
    comments: list[IssueComment] = Field(default_factory=list)
    linked_prs: list[LinkedPr] = Field(default_factory=list)


class MergedPrSummary(_Model):
    """A merged PR, for learning a repository's conventions during onboarding."""

    number: int
    title: str
    author: str
    labels: list[str] = Field(default_factory=list)
    merged_at: datetime | None = None
    commit_messages: list[str] = Field(default_factory=list)
    review_count: int = 0


class PrTimelineEntry(_Model):
    """Timestamps of one pull request's lifecycle, for repository activity charts."""

    number: int
    state: PrState = PrState.OPEN
    created_at: datetime | None = None
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    updated_at: datetime | None = None


class IssueTimelineEntry(_Model):
    """Timestamps of one issue's lifecycle, for repository activity charts."""

    number: int
    state: str = "OPEN"
    created_at: datetime | None = None
    closed_at: datetime | None = None
    updated_at: datetime | None = None


class StarPoint(_Model):
    """One cumulative star-count observation at a point in time."""

    at: datetime
    count: int


class StarHistoryRaw(_Model):
    """Raw star history read from a forge: current total, exact recent star
    timestamps, and optional all-time sampled points."""

    total: int = 0
    recent: list[datetime] = Field(default_factory=list)
    sampled: list[StarPoint] = Field(default_factory=list)


class RunnerInfo(_Model):
    name: str
    status: str
    busy: bool = False
    labels: list[str] = Field(default_factory=list)


class CommentRef(_Model):
    id: int
    url: str = ""


def comment_url(pr: PrSnapshot, comment_id: int) -> str:
    """Direct forge URL for review comment ``comment_id`` on ``pr``, or ``""``."""
    anchor = "note_" if "/-/merge_requests/" in pr.url else "discussion_r"
    return f"{pr.url}#{anchor}{comment_id}" if pr.url else ""


def comment_excerpt(body: str, limit: int = 200) -> str:
    """First meaningful line of a review comment, truncated to ``limit`` characters."""
    for raw in body.splitlines():
        line = raw.strip()
        if not line or (line.startswith("<!--") and line.endswith("-->")):
            continue
        if len(line) <= limit:
            return line
        return f"{line[: limit - 1].rstrip()}…"
    return ""


def find_thread_comment(
    pr: PrSnapshot, comment_id: int
) -> tuple[ReviewThread, ThreadComment] | None:
    """Return the review thread and comment matching ``comment_id`` in ``pr``."""
    for thread in pr.threads:
        for comment in thread.comments:
            if comment.id == comment_id:
                return thread, comment
    return None
