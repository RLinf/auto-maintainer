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

"""``ForgeReader`` for GitHub.

``list_open_prs`` works in two passes to stay inside GraphQL rate limits. A light
query lists every open PR with its ``updatedAt``, head SHA, mergeability and merge
state, and the ``updatedAt`` of the head commit's check suites (check results and
base-branch merges do not change a PR's ``updatedAt``). Full snapshots are fetched,
ten PRs per query, only for PRs whose light fingerprint changed, whose cached
``mergeable`` is ``UNKNOWN`` (or differs from the light query), or whose cached
snapshot is older than ``snapshot_cache_seconds``.

Nested connections are fetched to these limits and truncated beyond them:

==================  ==========================================
connection          limit
==================  ==========================================
labels              first 50
files               first 100
commits             last 100
reviews             last 50
issue comments      last 100
review threads      last 50, with the first 20 comments each
review requests     first 20
check suites        first 20 on the head commit
check runs          first 50 per suite, latest attempt only
==================  ==========================================

``behind_base`` comes from ``mergeStateStatus``: ``BEHIND`` is ``True``; ``CLEAN``,
``UNSTABLE``, and ``HAS_HOOKS`` are ``False``; any other state is ``None``. GitHub
reports ``BEHIND`` only when the base branch requires branches to be up to date.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from ...domain.permissions import Permission
from ...domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Commit,
    IssueComment,
    IssueSnapshot,
    IssueTimelineEntry,
    LinkedPr,
    Mergeable,
    MergedPrSummary,
    PrFile,
    PrSnapshot,
    PrState,
    PrTimelineEntry,
    RepoInfo,
    Review,
    ReviewEventState,
    ReviewThread,
    StarHistoryRaw,
    StarPoint,
    ThreadComment,
)
from .client import GitHubClient, GitHubError, GraphQLError, RateLimited

PR_BATCH = 10
LIGHT_PAGE = 50

_FILE = "path additions deletions changeType"
_COMMIT = "commit { oid message committedDate author { name email user { login } } }"
_REVIEW = "databaseId author { login } state body submittedAt commit { oid }"
_COMMENT = "databaseId author { login } body createdAt updatedAt"
_THREAD = (
    "id isResolved isOutdated path line "
    "comments(first: 20) { nodes { databaseId author { login } body createdAt "
    "originalCommit { oid } commit { oid } } }"
)
_RUN = "databaseId name status conclusion detailsUrl startedAt completedAt summary"
_FORWARD = "pageInfo { hasNextPage endCursor }"
_BACKWARD = "pageInfo { hasPreviousPage startCursor }"

_PR_FIELDS = (
    """
fragment PrFields on PullRequest {
  id number title body url createdAt updatedAt isDraft state authorAssociation
  author { login }
  baseRefName headRefName headRefOid
  headRepository { nameWithOwner }
  maintainerCanModify reviewDecision
  mergeable mergeStateStatus additions deletions
  labels(first: 50) { nodes { name } }
  files(first: 100) { FORWARD nodes { FILE } }
  commits(last: 100) { BACKWARD nodes { COMMIT } }
  reviews(last: 50) { BACKWARD nodes { REVIEW } }
  comments(last: 100) { BACKWARD nodes { COMMENT } }
  reviewThreads(last: 50) { BACKWARD nodes { THREAD } }
  reviewRequests(first: 20) {
    nodes { asCodeOwner requestedReviewer { ... on User { login } ... on Team { slug } ... on Bot { login } } }
  }
  assignees(first: 20) { nodes { login } }
  headCommit: commits(last: 1) {
    nodes {
      commit {
        status { contexts { context state targetUrl createdAt } }
        checkSuites(first: 50) {
          nodes {
            id status conclusion
            workflowRun { databaseId runAttempt url workflow { name } }
            checkRuns(first: 50, filterBy: {checkType: LATEST}) { FORWARD nodes { RUN } }
          }
        }
      }
    }
  }
}
""".replace("FORWARD", _FORWARD)
    .replace("BACKWARD", _BACKWARD)
    .replace("FILE", _FILE)
    .replace("COMMIT", _COMMIT)
    .replace("REVIEW", _REVIEW)
    .replace("COMMENT", _COMMENT)
    .replace("THREAD", _THREAD)
    .replace("RUN", _RUN)
)

_MORE_PAGES = 20
"""At most this many further pages of one list of a PR (100 items each)."""

_MORE: dict[str, tuple[str, str, bool]] = {
    "files": ("files(first: 100, after: $cursor)", _FILE, True),
    "commits": ("commits(last: 100, before: $cursor)", _COMMIT, False),
    "reviews": ("reviews(last: 100, before: $cursor)", _REVIEW, False),
    "comments": ("comments(last: 100, before: $cursor)", _COMMENT, False),
    "reviewThreads": ("reviewThreads(last: 100, before: $cursor)", _THREAD, False),
}
"""The PR's lists one query may cut short: how to read more of each, and whether
it reads forward (from the first) or backward (from the latest)."""

_LIGHT_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: PAGE_SIZE, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number updatedAt headRefOid reviewDecision mergeable mergeStateStatus
        reviewThreads(last: 100) { totalCount nodes { isResolved } }
        commits(last: 1) { nodes { commit { status { state contexts { context state } } checkSuites(first: 20) { totalCount nodes { updatedAt status } } } } }
      }
    }
  }
}
""".replace("PAGE_SIZE", str(LIGHT_PAGE))

_MERGED_QUERY = """
query($owner: String!, $name: String!, $count: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, last: $count, orderBy: {field: UPDATED_AT, direction: ASC}) {
      nodes {
        number title mergedAt
        author { login }
        labels(first: 20) { nodes { name } }
        reviews { totalCount }
        commits(last: 20) { nodes { commit { message } } }
      }
    }
  }
}
"""

_PR_TIMELINE_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number state createdAt mergedAt closedAt updatedAt
      }
    }
  }
}
"""

_ISSUE_TIMELINE_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    openIssues: issues(states: OPEN) { totalCount }
    issues(first: 100, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number state createdAt closedAt updatedAt
      }
    }
  }
}
"""

_STAR_RECENT_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    stargazerCount
    stargazers(first: 100, after: $cursor, orderBy: {field: STARRED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      edges { starredAt }
    }
  }
}
"""

_CHECK_STATUS = {
    "QUEUED": CheckStatus.QUEUED,
    "IN_PROGRESS": CheckStatus.IN_PROGRESS,
    "COMPLETED": CheckStatus.COMPLETED,
    "WAITING": CheckStatus.QUEUED,
    "PENDING": CheckStatus.QUEUED,
    "REQUESTED": CheckStatus.QUEUED,
}

_BEHIND = {"BEHIND": True, "CLEAN": False, "UNSTABLE": False, "HAS_HOOKS": False}


_MERGE_SETTINGS = (
    ("squash", "allow_squash_merge"),
    ("merge", "allow_merge_commit"),
    ("rebase", "allow_rebase_merge"),
)


def _merge_methods(data: dict[str, Any]) -> list[str] | None:
    """The merge methods a repository allows; GitHub shows its settings only to
    accounts that may push, so ``None`` for the others."""
    if not any(key in data for _, key in _MERGE_SETTINGS):
        return None
    return [method for method, key in _MERGE_SETTINGS if data.get(key)]


def map_check_status(value: str | None) -> CheckStatus:
    """Map a GitHub check status (any case) to the domain enum."""
    return _CHECK_STATUS.get((value or "").upper(), CheckStatus.QUEUED)


def map_check_conclusion(value: str | None) -> CheckConclusion | None:
    """Map a GitHub check conclusion (any case) to the domain enum, or ``None``."""
    if not value:
        return None
    try:
        return CheckConclusion(value.lower())
    except ValueError:
        return None


def _login(node: dict[str, Any] | None) -> str:
    return (node or {}).get("login") or "ghost"


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _nodes(conn: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [n for n in (conn or {}).get("nodes") or [] if n]


def _split(repo: str) -> tuple[str, str]:
    owner, _, name = repo.partition("/")
    return owner, name


_STATUS_CONCLUSION = {
    "SUCCESS": CheckConclusion.SUCCESS,
    "FAILURE": CheckConclusion.FAILURE,
    "ERROR": CheckConclusion.FAILURE,
}
"""A commit status's state as a check's conclusion; ``PENDING`` and ``EXPECTED`` have
none yet."""


_ACTIONS_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)(?:/attempts/(\d+))?")


def _actions_run_from_url(url: str | None) -> tuple[int | None, int | None]:
    """Extract GitHub Actions ``(run_id, run_attempt)`` from a check-run URL."""
    if not url:
        return None, None
    match = _ACTIONS_RUN_URL_RE.search(url)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2)) if match.group(2) else None


def status_id(context: str) -> int:
    """A stable id for a commit status, which GitHub gives none; negative, so it
    never meets a check run's."""
    return -int(hashlib.sha256(context.encode()).hexdigest()[:12], 16)


def snapshot_from_graphql(repo: str, node: dict[str, Any]) -> PrSnapshot:
    """Build a ``PrSnapshot`` from a ``PrFields`` GraphQL node."""
    head = _nodes(node.get("headCommit"))
    suites = _nodes(head[0]["commit"].get("checkSuites")) if head else []
    checks: list[CheckRun] = []
    for suite in suites:
        run = suite.get("workflowRun") or {}
        workflow = ((run.get("workflow") or {}).get("name")) if run else None
        runs_in_suite = _nodes(suite.get("checkRuns"))
        if (
            run
            and not runs_in_suite
            and (suite.get("conclusion") or "").upper() == "ACTION_REQUIRED"
        ):
            # A workflow GitHub holds until a maintainer approves it (a first-time
            # contributor's fork PR): it has no jobs yet, and it has not run.
            checks.append(
                CheckRun(
                    id=int(run["databaseId"]),
                    name=workflow or "workflow",
                    workflow=workflow,
                    status=CheckStatus.QUEUED,
                    conclusion=CheckConclusion.ACTION_REQUIRED,
                    run_id=run.get("databaseId"),
                    run_attempt=run.get("runAttempt"),
                    details_url=run.get("url"),
                    summary="waiting for a maintainer to approve running it",
                )
            )
            continue
        for cr in runs_in_suite:
            checks.append(
                CheckRun(
                    id=int(cr["databaseId"]),
                    name=cr.get("name") or "",
                    workflow=workflow,
                    status=map_check_status(cr.get("status")),
                    conclusion=map_check_conclusion(cr.get("conclusion")),
                    run_id=run.get("databaseId") if run else None,
                    run_attempt=run.get("runAttempt") if run else None,
                    details_url=cr.get("detailsUrl"),
                    started_at=_dt(cr.get("startedAt")),
                    completed_at=_dt(cr.get("completedAt")),
                    summary=cr.get("summary"),
                )
            )
    # Commit statuses (an outside service's, such as Read the Docs) beside the check
    # runs: a branch rule may require them as it requires checks.
    status = (head[0]["commit"].get("status") or {}) if head else {}
    for ctx in (status.get("contexts") or []) if isinstance(status, dict) else []:
        name = ctx.get("context") or ""
        state = (ctx.get("state") or "").upper()
        done = state in _STATUS_CONCLUSION
        checks.append(
            CheckRun(
                id=status_id(name),
                name=name,
                status=CheckStatus.COMPLETED
                if done
                else CheckStatus.IN_PROGRESS
                if state == "PENDING"
                else CheckStatus.QUEUED,
                conclusion=_STATUS_CONCLUSION.get(state),
                details_url=ctx.get("targetUrl"),
                started_at=_dt(ctx.get("createdAt")),
                completed_at=_dt(ctx.get("createdAt")) if done else None,
            )
        )
    threads = [
        ReviewThread(
            id=t["id"],
            is_resolved=bool(t.get("isResolved")),
            is_outdated=bool(t.get("isOutdated")),
            path=t.get("path"),
            line=t.get("line"),
            comments=[
                ThreadComment(
                    id=int(c["databaseId"]),
                    author=_login(c.get("author")),
                    body=c.get("body") or "",
                    commit_sha=(
                        (c.get("originalCommit") or {}).get("oid")
                        or (c.get("commit") or {}).get("oid")
                    ),
                    created_at=_dt(c.get("createdAt")),
                )
                for c in _nodes(t.get("comments"))
            ],
        )
        for t in _nodes(node.get("reviewThreads"))
    ]
    requested, teams, direct = [], [], []
    for r in _nodes(node.get("reviewRequests")):
        reviewer = r.get("requestedReviewer") or {}
        if reviewer.get("login"):
            requested.append(reviewer["login"])
            if not r.get("asCodeOwner"):
                direct.append(reviewer["login"])
        elif reviewer.get("slug"):
            teams.append(reviewer["slug"])
    commits = []
    for c in _nodes(node.get("commits")):
        commit = c.get("commit") or {}
        author = commit.get("author") or {}
        commits.append(
            Commit(
                sha=commit["oid"],
                message=commit.get("message") or "",
                author_login=(author.get("user") or {}).get("login"),
                author_name=author.get("name"),
                author_email=author.get("email"),
                committed_at=_dt(commit.get("committedDate")),
            )
        )
    return PrSnapshot(
        repo=repo,
        number=int(node["number"]),
        title=node.get("title") or "",
        body=node.get("body") or "",
        author=_login(node.get("author")),
        author_association=node.get("authorAssociation") or "NONE",
        is_draft=bool(node.get("isDraft")),
        state=PrState(node.get("state") or "OPEN"),
        base_ref=node.get("baseRefName") or "",
        head_ref=node.get("headRefName") or "",
        head_sha=node["headRefOid"],
        head_repo=(node.get("headRepository") or {}).get("nameWithOwner"),
        maintainer_can_modify=node.get("maintainerCanModify"),
        review_decision=node.get("reviewDecision"),
        url=node.get("url") or "",
        created_at=_dt(node.get("createdAt")),
        updated_at=_dt(node.get("updatedAt")),
        labels=[n["name"] for n in _nodes(node.get("labels"))],
        files=[
            PrFile(
                path=f["path"],
                additions=f.get("additions") or 0,
                deletions=f.get("deletions") or 0,
                change_type=f.get("changeType") or "MODIFIED",
            )
            for f in _nodes(node.get("files"))
        ],
        commits=commits,
        reviews=[
            Review(
                id=int(r["databaseId"]),
                author=_login(r.get("author")),
                state=ReviewEventState(r.get("state") or "COMMENTED"),
                body=r.get("body") or "",
                submitted_at=_dt(r.get("submittedAt")),
                commit_sha=(r.get("commit") or {}).get("oid"),
            )
            for r in _nodes(node.get("reviews"))
        ],
        comments=[
            IssueComment(
                id=int(c["databaseId"]),
                author=_login(c.get("author")),
                body=c.get("body") or "",
                created_at=_dt(c.get("createdAt")),
                updated_at=_dt(c.get("updatedAt")),
            )
            for c in _nodes(node.get("comments"))
        ],
        threads=threads,
        checks=checks,
        mergeable=Mergeable(node.get("mergeable") or "UNKNOWN"),
        behind_base=_BEHIND.get(node.get("mergeStateStatus") or ""),
        merge_state=node.get("mergeStateStatus") or None,
        additions=node.get("additions") or 0,
        deletions=node.get("deletions") or 0,
        requested_reviewers=requested,
        requested_directly=direct,
        requested_teams=teams,
        assignees=[a["login"] for a in _nodes(node.get("assignees")) if a.get("login")],
    )


def _light_fingerprint(node: dict[str, Any]) -> str:
    head = _nodes(node.get("commits"))
    suites = (head[0]["commit"].get("checkSuites") or {}) if head else {}
    stamps = sorted(f"{s.get('updatedAt')}:{s.get('status')}" for s in _nodes(suites))
    # Resolving a conversation, GitHub working out its review verdict anew, and
    # another PR merging into the base branch (which changes mergeability and merge
    # state) leave the PR's update time as it was: they count here on their own.
    threads = node.get("reviewThreads") or {}
    resolved = sum(1 for t in _nodes(threads) if t.get("isResolved"))
    # A commit status (Read the Docs) changes neither the time nor a suite, and an
    # individual context can finish (switching targetUrl from build page to built
    # docs) while the combined status state stays PENDING or FAILURE.
    status = ((head[0]["commit"].get("status") or {}) if head else {}) or {}
    ctx_stamps = sorted(
        f"{c.get('context')}:{c.get('state')}"
        for c in (status.get("contexts") or [])
        if isinstance(c, dict)
    )
    return "|".join(
        [
            node.get("updatedAt") or "",
            node.get("headRefOid") or "",
            str(suites.get("totalCount", 0)),
            *stamps,
            str(node.get("reviewDecision") or ""),
            str(node.get("mergeable") or ""),
            str(node.get("mergeStateStatus") or ""),
            f"{resolved}/{threads.get('totalCount', 0)}",
            str(status.get("state") or ""),
            *ctx_stamps,
        ]
    )


_META_CACHE_SECONDS = 60.0
_PERM_CACHE_MAX = 2048


class GitHubReader:
    """``ForgeReader`` backed by the GitHub REST and GraphQL APIs.

    Args:
        client: The API client.
        snapshot_cache_seconds: Refetch a PR's full snapshot at least this often even
            when its light fingerprint is unchanged. When positive, ``get_repo`` and
            ``get_permission`` also share a short in-memory TTL cache with in-flight
            coalescing; ``0`` (``fresh_reader`` / ``actuator_reader``) disables all
            caches so live checks always hit GitHub.
        clock: Returns the current Unix time; for tests.
    """

    def __init__(
        self,
        client: GitHubClient,
        *,
        snapshot_cache_seconds: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._cache_seconds = snapshot_cache_seconds
        self._clock = clock
        self._snapshots: dict[str, dict[int, tuple[str, float, PrSnapshot]]] = {}
        self._repo_cache: dict[str, tuple[float, RepoInfo]] = {}
        self._repo_inflight: dict[str, asyncio.Future[RepoInfo]] = {}
        self._perm_cache: OrderedDict[tuple[str, str], tuple[float, Permission]] = (
            OrderedDict()
        )
        self._perm_inflight: dict[tuple[str, str], asyncio.Future[Permission]] = {}
        self._login: str | None = None

    def invalidate(self, repo: str, number: int | None = None) -> None:
        """Forget cached snapshots for a PR, or for every PR of ``repo``."""
        if number is None:
            self._snapshots.pop(repo, None)
            self._repo_cache.pop(repo, None)
            for k in [k for k in self._perm_cache if k[0] == repo]:
                self._perm_cache.pop(k, None)
        else:
            self._snapshots.get(repo, {}).pop(number, None)

    async def service_login(self) -> str:
        if self._login:
            return self._login
        data = await self._client.get("/user")
        self._login = data["login"]
        return self._login

    # ------------------------------------------------------------------ repository

    async def get_repo(self, repo: str) -> RepoInfo:
        if self._cache_seconds <= 0:
            return await self._fetch_repo(repo)
        ttl = min(self._cache_seconds, _META_CACHE_SECONDS)
        now = self._clock()
        hit = self._repo_cache.get(repo)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
        inflight = self._repo_inflight.get(repo)
        if inflight is None:

            async def _load() -> RepoInfo:
                info = await self._fetch_repo(repo)
                self._repo_cache[repo] = (self._clock(), info)
                return info

            inflight = asyncio.ensure_future(_load())
            self._repo_inflight[repo] = inflight
            inflight.add_done_callback(lambda _: self._repo_inflight.pop(repo, None))
            inflight.add_done_callback(lambda f: f.cancelled() or f.exception())
        return await asyncio.shield(inflight)

    async def _fetch_repo(self, repo: str) -> RepoInfo:
        data = await self._client.get(f"/repos/{repo}", repo=repo)
        branch = data.get("default_branch") or "main"
        branch_data = (
            await self._client.get(
                f"/repos/{repo}/branches/{quote(branch, safe='')}",
                repo=repo,
                allow_404=True,
            )
            or {}
        )
        labels = [
            label["name"]
            for label in await self._client.paginate(f"/repos/{repo}/labels", repo=repo)
        ]

        required: set[str] | None = None
        strict: bool | None = None
        approvals: int | None = None
        owners_review: bool | None = None
        last_push: bool | None = None
        stale: bool | None = None
        threads: bool | None = None
        rule_methods: set[str] | None = None
        protection_summary = (branch_data.get("protection") or {}).get(
            "required_status_checks"
        ) or {}
        if branch_data:
            required = set(protection_summary.get("contexts") or [])
            required |= {
                c.get("context")
                for c in protection_summary.get("checks") or []
                if c.get("context")
            }
            if not branch_data.get("protected"):
                strict, approvals, owners_review = False, 0, False
                last_push, stale, threads = False, False, False
        protection = None
        protection_unreadable = False
        if branch_data.get("protected"):
            try:
                protection = await self._client.get(
                    f"/repos/{repo}/branches/{quote(branch, safe='')}/protection",
                    repo=repo,
                    allow_404=True,
                )
            except GitHubError as err:
                if isinstance(err, RateLimited) or err.status != 403:
                    raise
                protection_unreadable = True
        if protection:
            checks = protection.get("required_status_checks") or {}
            required = (required or set()) | set(checks.get("contexts") or [])
            strict = bool(checks.get("strict")) if checks else False
            reviews = protection.get("required_pull_request_reviews") or {}
            approvals = int(reviews.get("required_approving_review_count") or 0)
            owners_review = bool(reviews.get("require_code_owner_reviews"))
            last_push = bool(reviews.get("require_last_push_approval"))
            stale = bool(reviews.get("dismiss_stale_reviews"))
            threads = bool(
                (protection.get("required_conversation_resolution") or {}).get(
                    "enabled"
                )
            )
        rules = await self._client.get(
            f"/repos/{repo}/rules/branches/{quote(branch, safe='')}",
            repo=repo,
            allow=(403, 404),
        )
        queue = False if isinstance(rules, list) else None
        for rule in rules or []:
            params = rule.get("parameters") or {}
            if rule.get("type") == "required_status_checks":
                required = (required or set()) | {
                    c["context"]
                    for c in params.get("required_status_checks") or []
                    if c.get("context")
                }
                if params.get("strict_required_status_checks_policy"):
                    strict = True
                elif strict is None:
                    strict = False
            elif rule.get("type") == "merge_queue":
                queue = True
            elif rule.get("type") == "pull_request":
                count = int(params.get("required_approving_review_count") or 0)
                approvals = max(approvals or 0, count)
                owners_review = bool(
                    owners_review or params.get("require_code_owner_review")
                )
                last_push = bool(last_push or params.get("require_last_push_approval"))
                stale = bool(stale or params.get("dismiss_stale_reviews_on_push"))
                threads = bool(
                    threads or params.get("required_review_thread_resolution")
                )
                allowed = params.get("allowed_merge_methods")
                if isinstance(allowed, list) and allowed:
                    methods = {str(m) for m in allowed}
                    rule_methods = (
                        methods if rule_methods is None else rule_methods & methods
                    )
        bypasses = await self._bypasses(
            repo,
            data,
            branch_data,
            protection,
            rules,
            protection_unreadable=protection_unreadable,
        )
        approval = await self._client.get(
            f"/repos/{repo}/actions/permissions/fork-pr-contributor-approval",
            repo=repo,
            allow=(403, 404),
        )
        methods = _merge_methods(data)
        if methods is not None and rule_methods is not None:
            methods = [m for m in methods if m in rule_methods]
        return RepoInfo(
            # GitHub's own spelling: names are not case-sensitive there, and the
            # service keys a repository's records and memory folder by this one.
            name=data.get("full_name") or repo,
            default_branch=branch,
            default_branch_sha=((branch_data.get("commit") or {}).get("sha")),
            private=bool(data.get("private")),
            labels=labels,
            required_checks=sorted(required) if required is not None else None,
            requires_up_to_date=strict,
            required_approvals=approvals,
            requires_code_owner_reviews=owners_review,
            requires_last_push_approval=last_push,
            dismisses_stale_reviews=stale,
            merge_methods=methods,
            requires_thread_resolution=threads,
            merge_queue=queue,
            service_bypasses_rules=bypasses,
            fork_approval=(approval or {}).get("approval_policy"),
        )

    async def _bypasses(
        self,
        repo: str,
        data: dict[str, Any],
        branch_data: dict[str, Any],
        protection: dict[str, Any] | None,
        rules: Any,
        *,
        protection_unreadable: bool = False,
    ) -> bool | None:
        """``RepoInfo.service_bypasses_rules``: whether this account may merge past
        the default branch's branch protection or any ruleset on it."""
        found: list[bool | None] = []
        if branch_data.get("protected"):
            if protection_unreadable:
                # Unreadable: only an admin reads it, but a non-admin may still be
                # one it lets past its review rule.
                found.append(None)
            elif protection is not None:
                admin = bool((data.get("permissions") or {}).get("admin"))
                enforced = bool((protection.get("enforce_admins") or {}).get("enabled"))
                allowed = (protection.get("required_pull_request_reviews") or {}).get(
                    "bypass_pull_request_allowances"
                ) or {}
                if admin and not enforced:
                    found.append(True)
                elif any(allowed.get(k) for k in ("users", "teams", "apps")):
                    found.append(None)  # whether they name this account is not read
                else:
                    found.append(False)
        if not isinstance(rules, list):
            found.append(None)
        else:
            ids = {rule.get("ruleset_id") for rule in rules}
            if None in ids:
                found.append(None)
            for ruleset_id in sorted(i for i in ids if i is not None):
                ruleset = await self._client.get(
                    f"/repos/{repo}/rulesets/{ruleset_id}",
                    repo=repo,
                    params={"includes_parents": "true"},
                    allow=(403, 404),
                )
                can = (ruleset or {}).get("current_user_can_bypass")
                found.append(None if can is None else can != "never")
        if any(f is True for f in found):
            return True
        return None if any(f is None for f in found) else False

    async def behind_by(self, repo: str, base: str, head: str) -> int | None:
        data = await self._client.get(
            f"/repos/{repo}/compare/{quote(base, safe='')}...{quote(head, safe='')}",
            repo=repo,
            params={"per_page": 1},
            allow=(403, 404, 422),
        )
        behind = (data or {}).get("behind_by")
        return int(behind) if isinstance(behind, int) else None

    async def default_branch_sha(self, repo: str) -> str:
        data = await self._client.get(f"/repos/{repo}", repo=repo)
        branch = data.get("default_branch") or "main"
        ref = await self._client.get(
            f"/repos/{repo}/git/ref/heads/{quote(branch, safe='')}", repo=repo
        )
        return ref["object"]["sha"]

    # ------------------------------------------------------------------ pull requests

    async def list_open_prs(self, repo: str) -> list[PrSnapshot]:
        owner, name = _split(repo)
        light: list[dict[str, Any]] = []
        cursor = None
        while True:
            data = await self._client.graphql(
                _LIGHT_QUERY,
                {"owner": owner, "name": name, "cursor": cursor},
                repo=repo,
            )
            conn = data["repository"]["pullRequests"]
            light.extend(_nodes(conn))
            if not conn["pageInfo"]["hasNextPage"]:
                break
            cursor = conn["pageInfo"]["endCursor"]

        cache = self._snapshots.setdefault(repo, {})
        now = self._clock()
        stale: list[int] = []
        fingerprints: dict[int, str] = {}
        for node in light:
            number = int(node["number"])
            fp = _light_fingerprint(node)
            fingerprints[number] = fp
            cached = cache.get(number)
            light_mergeable = node.get("mergeable")
            if (
                cached is None
                or cached[0] != fp
                or cached[2].mergeable == Mergeable.UNKNOWN
                or (
                    light_mergeable is not None
                    and light_mergeable != cached[2].mergeable.value
                )
                or now - cached[1] >= self._cache_seconds
            ):
                stale.append(number)
        fetched = await self._fetch_prs(repo, stale)
        for number in stale:
            if number in fetched:
                cache[number] = (fingerprints[number], now, fetched[number])
        for number in list(cache):
            if number not in fingerprints:
                del cache[number]
        return [cache[n][2] for n in sorted(fingerprints) if n in cache]

    async def get_pr(self, repo: str, number: int) -> PrSnapshot | None:
        pr = (await self._fetch_prs(repo, [number])).get(number)
        if pr is not None:
            cache = self._snapshots.get(repo)
            if cache is not None and number in cache:
                cache[number] = (cache[number][0], self._clock(), pr)
        return pr

    async def _fetch_prs(self, repo: str, numbers: list[int]) -> dict[int, PrSnapshot]:
        owner, name = _split(repo)
        found: dict[int, PrSnapshot] = {}
        for start in range(0, len(numbers), PR_BATCH):
            batch = numbers[start : start + PR_BATCH]
            fields = "\n".join(
                f"p{n}: pullRequest(number: {n}) {{ ...PrFields }}" for n in batch
            )
            query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}\n{_PR_FIELDS}"
            try:
                data = await self._client.graphql(
                    query,
                    {"owner": owner, "name": name},
                    repo=repo,
                    allow_not_found=True,
                )
            except GraphQLError as err:
                if not err.not_found_only:
                    raise
                data = err.data or {}
            repository = data.get("repository") or {}
            for n in batch:
                node = repository.get(f"p{n}")
                if node:
                    await self._complete(repo, node)
                    found[n] = snapshot_from_graphql(repo, node)
        return found

    async def _complete(self, repo: str, node: dict[str, Any]) -> None:
        """Read, in place, the rest of every list of the PR ``node`` that one query
        cut short: its files, reviews, comments, and review threads, and each check
        suite's runs (a matrix workflow has more than one page). A PR is judged on
        all of them: a failed job past the first page still fails its CI."""
        pr_id = node.get("id")
        for field, (call, fields, forward) in _MORE.items():
            conn = node.get(field)
            if not pr_id or not isinstance(conn, dict):
                continue
            await self._more(
                repo,
                conn,
                pr_id,
                f"... on PullRequest {{ {field}: {call} {{ PAGE nodes {{ {fields} }} }} }}",
                field,
                forward,
            )
        for head in _nodes(node.get("headCommit")):
            for suite in _nodes((head.get("commit") or {}).get("checkSuites")):
                conn = suite.get("checkRuns")
                if not suite.get("id") or not isinstance(conn, dict):
                    continue
                await self._more(
                    repo,
                    conn,
                    suite["id"],
                    "... on CheckSuite { checkRuns(first: 100, after: $cursor, "
                    f"filterBy: {{checkType: LATEST}}) {{ PAGE nodes {{ {_RUN} }} }} }}",
                    "checkRuns",
                    True,
                )

    async def _more(
        self,
        repo: str,
        conn: dict[str, Any],
        node_id: str,
        selection: str,
        field: str,
        forward: bool,
    ) -> None:
        """Add the further pages of the connection ``conn`` to its nodes."""
        info = conn.get("pageInfo") or {}
        for _ in range(_MORE_PAGES):
            more = info.get("hasNextPage" if forward else "hasPreviousPage")
            cursor = info.get("endCursor" if forward else "startCursor")
            if not more or not cursor:
                return
            query = (
                "query($id: ID!, $cursor: String) { node(id: $id) { "
                + selection.replace("PAGE", _FORWARD if forward else _BACKWARD)
                + " } }"
            )
            data = await self._client.graphql(
                query, {"id": node_id, "cursor": cursor}, repo=repo
            )
            page = (data.get("node") or {}).get(field) or {}
            got = [n for n in page.get("nodes") or [] if n]
            have = [n for n in conn.get("nodes") or [] if n]
            conn["nodes"] = have + got if forward else got + have
            info = page.get("pageInfo") or {}

    async def list_open_issues(self, repo: str) -> list[IssueSnapshot]:
        items = await self._client.paginate(
            f"/repos/{repo}/issues", repo=repo, params={"state": "open"}, max_pages=5
        )
        return [
            IssueSnapshot(
                repo=repo,
                number=int(i["number"]),
                title=i.get("title") or "",
                body=i.get("body") or "",
                author=_login(i.get("user")),
                state=(i.get("state") or "open").upper(),
                labels=[
                    label["name"]
                    for label in i.get("labels") or []
                    if isinstance(label, dict)
                ],
                assignees=[
                    a["login"]
                    for a in i.get("assignees") or []
                    if isinstance(a, dict) and a.get("login")
                ],
                created_at=_dt(i.get("created_at")),
                updated_at=_dt(i.get("updated_at")),
                url=i.get("html_url") or "",
                comments_count=int(i.get("comments") or 0),
            )
            for i in items
            if "pull_request" not in i
        ]

    async def get_issue(self, repo: str, number: int) -> IssueSnapshot | None:
        data = await self._client.get(
            f"/repos/{repo}/issues/{number}", repo=repo, allow=(404,)
        )
        if not isinstance(data, dict) or "pull_request" in data:
            return None
        raw_comments = await self._client.paginate(
            f"/repos/{repo}/issues/{number}/comments", repo=repo, max_pages=3
        )
        comments = [
            IssueComment(
                id=int(c["id"]),
                author=_login(c.get("user")),
                body=c.get("body") or "",
                created_at=_dt(c.get("created_at")),
                updated_at=_dt(c.get("updated_at")),
            )
            for c in raw_comments
            if isinstance(c, dict) and c.get("id") is not None
        ]
        linked_prs: list[LinkedPr] = []
        seen_prs: set[tuple[str, int]] = set()
        try:
            timeline = await self._client.paginate(
                f"/repos/{repo}/issues/{number}/timeline",
                repo=repo,
                max_pages=3,
                allow_404=True,
            )
            for ev in timeline:
                if not isinstance(ev, dict) or ev.get("event") not in (
                    "cross-referenced",
                    "connected",
                ):
                    continue
                src = (ev.get("source") or {}).get("issue")
                if not isinstance(src, dict) or not src.get("pull_request"):
                    continue
                pr_meta = src.get("pull_request") or {}
                pr_repo = (src.get("repository") or {}).get("full_name") or repo
                pr_num = int(src["number"])
                key = (pr_repo.lower(), pr_num)
                if key in seen_prs:
                    continue
                seen_prs.add(key)
                merged_at = _dt(pr_meta.get("merged_at"))
                raw_state = (src.get("state") or "open").upper()
                state = "MERGED" if merged_at is not None else raw_state
                linked_prs.append(
                    LinkedPr(
                        repo=pr_repo,
                        number=pr_num,
                        title=src.get("title") or "",
                        state=state,
                        is_draft=bool(src.get("draft")),
                        author=_login(src.get("user")),
                        url=src.get("html_url") or pr_meta.get("html_url") or "",
                        updated_at=_dt(src.get("updated_at")),
                        merged_at=merged_at,
                    )
                )
        except Exception:
            linked_prs = []
        return IssueSnapshot(
            repo=repo,
            number=int(data["number"]),
            title=data.get("title") or "",
            body=data.get("body") or "",
            author=_login(data.get("user")),
            state=(data.get("state") or "open").upper(),
            labels=[
                label["name"]
                for label in data.get("labels") or []
                if isinstance(label, dict)
            ],
            assignees=[
                a["login"]
                for a in data.get("assignees") or []
                if isinstance(a, dict) and a.get("login")
            ],
            created_at=_dt(data.get("created_at")),
            updated_at=_dt(data.get("updated_at")),
            url=data.get("html_url") or "",
            comments_count=int(data.get("comments") or len(comments)),
            comments=comments,
            linked_prs=linked_prs,
        )

    async def list_merged_prs(
        self, repo: str, limit: int = 50
    ) -> list[MergedPrSummary]:
        owner, name = _split(repo)
        data = await self._client.graphql(
            _MERGED_QUERY,
            {"owner": owner, "name": name, "count": max(1, min(limit, 100))},
            repo=repo,
        )
        nodes = _nodes(data["repository"]["pullRequests"])
        out = [
            MergedPrSummary(
                number=int(n["number"]),
                title=n.get("title") or "",
                author=_login(n.get("author")),
                labels=[label["name"] for label in _nodes(n.get("labels"))],
                merged_at=_dt(n.get("mergedAt")),
                commit_messages=[
                    (c.get("commit") or {}).get("message") or ""
                    for c in _nodes(n.get("commits"))
                ],
                review_count=int((n.get("reviews") or {}).get("totalCount") or 0),
            )
            for n in nodes
        ]
        return sorted(
            out,
            key=lambda p: p.merged_at or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )

    async def list_pr_timeline(
        self, repo: str, since: datetime
    ) -> list[PrTimelineEntry]:
        """Lightweight PR lifecycle timestamps updated on or after ``since``."""
        owner, name = _split(repo)
        cutoff = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
        cursor: str | None = None
        entries: list[PrTimelineEntry] = []
        for _ in range(10):
            data = await self._client.graphql(
                _PR_TIMELINE_QUERY,
                {"owner": owner, "name": name, "cursor": cursor},
                repo=repo,
            )
            block = (data.get("repository") or {}).get("pullRequests") or {}
            nodes = _nodes(block)
            if not nodes:
                break
            reached_cutoff = False
            for n in nodes:
                updated = _dt(n.get("updatedAt"))
                if updated is not None and updated < cutoff:
                    reached_cutoff = True
                    break
                entries.append(
                    PrTimelineEntry(
                        number=int(n["number"]),
                        state=PrState(n.get("state") or "OPEN"),
                        created_at=_dt(n.get("createdAt")),
                        merged_at=_dt(n.get("mergedAt")),
                        closed_at=_dt(n.get("closedAt")),
                        updated_at=updated,
                    )
                )
            page = block.get("pageInfo") or {}
            if (
                reached_cutoff
                or not page.get("hasNextPage")
                or not page.get("endCursor")
            ):
                break
            cursor = page["endCursor"]
        return entries

    async def list_issue_timeline(
        self, repo: str, since: datetime
    ) -> tuple[list[IssueTimelineEntry], int | None]:
        """Lightweight issue lifecycle timestamps updated on or after ``since``,
        plus the repository's live open-issue count (excluding PRs)."""
        owner, name = _split(repo)
        cutoff = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
        cursor: str | None = None
        entries: list[IssueTimelineEntry] = []
        open_total: int | None = None
        for _ in range(10):
            data = await self._client.graphql(
                _ISSUE_TIMELINE_QUERY,
                {"owner": owner, "name": name, "cursor": cursor},
                repo=repo,
            )
            repo_data = data.get("repository") or {}
            if open_total is None:
                raw_open = (repo_data.get("openIssues") or {}).get("totalCount")
                if raw_open is not None:
                    open_total = int(raw_open)
            block = repo_data.get("issues") or {}
            nodes = _nodes(block)
            if not nodes:
                break
            reached_cutoff = False
            for n in nodes:
                updated = _dt(n.get("updatedAt"))
                if updated is not None and updated < cutoff:
                    reached_cutoff = True
                    break
                entries.append(
                    IssueTimelineEntry(
                        number=int(n["number"]),
                        state=str(n.get("state") or "OPEN").upper(),
                        created_at=_dt(n.get("createdAt")),
                        closed_at=_dt(n.get("closedAt")),
                        updated_at=updated,
                    )
                )
            page = block.get("pageInfo") or {}
            if (
                reached_cutoff
                or not page.get("hasNextPage")
                or not page.get("endCursor")
            ):
                break
            cursor = page["endCursor"]
        return entries, open_total

    async def get_star_history(self, repo: str, since: datetime) -> StarHistoryRaw:
        """Read exact recent stars since ``since`` (GraphQL) plus an evenly sampled
        all-time star curve (REST ``star+json``) for repositories of any size."""
        owner, name = _split(repo)
        cutoff = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
        cursor: str | None = None
        total = 0
        recent: list[datetime] = []
        exhausted = False
        for _ in range(15):
            data = await self._client.graphql(
                _STAR_RECENT_QUERY,
                {"owner": owner, "name": name, "cursor": cursor},
                repo=repo,
            )
            repo_data = data.get("repository") or {}
            if repo_data.get("stargazerCount") is not None:
                total = int(repo_data["stargazerCount"])
            block = repo_data.get("stargazers") or {}
            edges = block.get("edges") or []
            if not edges:
                exhausted = True
                break
            reached_cutoff = False
            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                at = _dt(edge.get("starredAt"))
                if at is None:
                    continue
                if at < cutoff:
                    reached_cutoff = True
                    break
                recent.append(at)
            page = block.get("pageInfo") or {}
            if reached_cutoff:
                break
            if not page.get("hasNextPage") or not page.get("endCursor"):
                exhausted = True
                break
            cursor = page["endCursor"]

        sampled: list[StarPoint] = []
        if total > 0 and not exhausted:
            # Sample up to 16 evenly spaced pages (REST caps at page 400 = 40,000 stars).
            per_page = 100
            last_page = min(400, max(1, math.ceil(total / per_page)))
            if last_page <= 16:
                pages = list(range(1, last_page + 1))
            else:
                pages = sorted(
                    {
                        1,
                        last_page,
                        *(
                            max(1, round(1 + k * (last_page - 1) / 15))
                            for k in range(16)
                        ),
                    }
                )
            gate = asyncio.Semaphore(6)

            async def fetch_page(page_num: int) -> list[StarPoint]:
                async with gate:
                    res = await self._client.get(
                        f"/repos/{repo}/stargazers",
                        repo=repo,
                        params={"per_page": per_page, "page": page_num},
                        headers={"Accept": "application/vnd.github.star+json"},
                        allow=(403, 404, 422),
                    )
                if not isinstance(res, list) or not res:
                    return []
                pts: list[StarPoint] = []
                first_at = _dt(res[0].get("starred_at"))
                if first_at is not None:
                    pts.append(
                        StarPoint(at=first_at, count=(page_num - 1) * per_page + 1)
                    )
                if len(res) > 1:
                    last_at = _dt(res[-1].get("starred_at"))
                    if last_at is not None:
                        pts.append(
                            StarPoint(
                                at=last_at,
                                count=min(total, (page_num - 1) * per_page + len(res)),
                            )
                        )
                return pts

            chunks = await asyncio.gather(*(fetch_page(p) for p in pages))
            for pts in chunks:
                sampled.extend(pts)

        return StarHistoryRaw(total=total, recent=recent, sampled=sampled)

    # ------------------------------------------------------------------ contents

    async def get_file(
        self, repo: str, path: str, ref: str | None = None
    ) -> str | None:
        data = await self._client.get(
            f"/repos/{repo}/contents/{quote(path.lstrip('/'))}",
            repo=repo,
            params={"ref": ref} if ref else None,
            allow_404=True,
        )
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        if data.get("encoding") == "base64" and data.get("content") is not None:
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        raw = await self._client.request(
            "GET",
            f"/repos/{repo}/contents/{quote(path.lstrip('/'))}",
            repo=repo,
            params={"ref": ref} if ref else None,
            headers={"Accept": "application/vnd.github.raw"},
        )
        return raw.text if raw.status_code == 200 else None

    async def get_pr_diff(self, repo: str, number: int) -> str | None:
        raw = await self._client.request(
            "GET",
            f"/repos/{repo}/pulls/{number}",
            repo=repo,
            headers={"Accept": "application/vnd.github.diff"},
        )
        return raw.text if raw.status_code == 200 else None

    async def in_merge_queue(self, repo: str, number: int) -> bool | None:
        owner, _, name = repo.partition("/")
        try:
            data = await self._client.graphql(
                "query($owner: String!, $name: String!, $number: Int!) {"
                " repository(owner: $owner, name: $name) {"
                " pullRequest(number: $number) { isInMergeQueue } } }",
                {"owner": owner, "name": name, "number": number},
                repo=repo,
            )
        except GitHubError:
            return None
        found = ((data.get("repository") or {}).get("pullRequest") or {}).get(
            "isInMergeQueue"
        )
        return found if isinstance(found, bool) else None

    async def list_dir(self, repo: str, path: str, ref: str | None = None) -> list[str]:
        data = await self._client.get(
            f"/repos/{repo}/contents/{quote(path.strip('/'))}",
            repo=repo,
            params={"ref": ref} if ref else None,
            allow_404=True,
        )
        if not isinstance(data, list):
            return []
        return [entry["name"] for entry in data if entry.get("name")]

    async def path_changed_by(
        self, repo: str, path: str, ref: str | None = None
    ) -> str | None:
        params: dict[str, Any] = {"path": path, "per_page": 1}
        if ref:
            params["sha"] = ref
        commits = await self._client.get(
            f"/repos/{repo}/commits", repo=repo, params=params, allow=(404, 409)
        )
        if not commits:
            return None
        commit = commits[0]
        sha = commit["sha"]
        pulls = (
            await self._client.get(
                f"/repos/{repo}/commits/{sha}/pulls", repo=repo, allow=(404, 422)
            )
            or []
        )
        for pull in pulls:
            if not pull.get("merged_at"):
                continue
            merged_by = (pull.get("merged_by") or {}).get("login")
            if not merged_by:
                detail = await self._client.get(
                    f"/repos/{repo}/pulls/{pull['number']}", repo=repo, allow_404=True
                )
                merged_by = ((detail or {}).get("merged_by") or {}).get("login")
            if merged_by:
                return merged_by
        committer = (commit.get("committer") or {}).get("login")
        if committer and committer != "web-flow":
            return committer
        return (commit.get("author") or {}).get("login")

    # ------------------------------------------------------------------ people

    async def get_permission(self, repo: str, login: str) -> Permission:
        if self._cache_seconds <= 0:
            return await self._fetch_permission(repo, login)
        ttl = min(self._cache_seconds, _META_CACHE_SECONDS)
        key = (repo, login.lower())
        now = self._clock()
        hit = self._perm_cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            self._perm_cache.move_to_end(key)
            return hit[1]
        inflight = self._perm_inflight.get(key)
        if inflight is None:

            async def _load() -> Permission:
                perm = await self._fetch_permission(repo, login)
                self._perm_cache[key] = (self._clock(), perm)
                self._perm_cache.move_to_end(key)
                while len(self._perm_cache) > _PERM_CACHE_MAX:
                    self._perm_cache.popitem(last=False)
                return perm

            inflight = asyncio.ensure_future(_load())
            self._perm_inflight[key] = inflight
            inflight.add_done_callback(lambda _: self._perm_inflight.pop(key, None))
            inflight.add_done_callback(lambda f: f.cancelled() or f.exception())
        return await asyncio.shield(inflight)

    async def _fetch_permission(self, repo: str, login: str) -> Permission:
        data = await self._client.get(
            f"/repos/{repo}/collaborators/{quote(login, safe='')}/permission",
            repo=repo,
            allow=(403, 404),
        )
        if not data:
            return Permission.NONE
        return Permission.parse(data.get("role_name") or data.get("permission"))

    async def list_collaborators(self, repo: str) -> list[tuple[str, Permission]]:
        try:
            people = await self._client.paginate(
                f"/repos/{repo}/collaborators",
                repo=repo,
                params={"affiliation": "all"},
                allow_404=True,
            )
        except GitHubError:  # listing them takes push access to the repository
            return []
        return [
            (str(p["login"]), Permission.parse(p.get("role_name")))
            for p in people or []
            if p.get("login")
        ]

    async def commit_checks(self, repo: str, sha: str) -> list[CheckRun]:
        ref = quote(sha, safe="")
        runs = await self._client.paginate(
            f"/repos/{repo}/commits/{ref}/check-runs",
            repo=repo,
            item_key="check_runs",
            allow_404=True,
        )
        checks: list[CheckRun] = []
        for cr in runs or []:
            details_url = cr.get("details_url") or cr.get("html_url")
            run_id, run_attempt = _actions_run_from_url(
                cr.get("html_url") or details_url
            )
            output = cr.get("output") or {}
            summary = (
                output.get("summary") or output.get("title") or None
                if isinstance(output, dict)
                else None
            )
            checks.append(
                CheckRun(
                    id=int(cr["id"]),
                    name=cr.get("name") or "",
                    status=map_check_status(cr.get("status")),
                    conclusion=map_check_conclusion(cr.get("conclusion")),
                    run_id=run_id,
                    run_attempt=run_attempt,
                    details_url=details_url,
                    started_at=_dt(cr.get("started_at")),
                    completed_at=_dt(cr.get("completed_at")),
                    summary=summary,
                )
            )
        combined = await self._client.get(
            f"/repos/{repo}/commits/{ref}/status", repo=repo, allow=(404,)
        )
        for st in (combined or {}).get("statuses") or []:
            state = (st.get("state") or "").upper()
            done = state in _STATUS_CONCLUSION
            checks.append(
                CheckRun(
                    id=status_id(st.get("context") or ""),
                    name=st.get("context") or "",
                    status=CheckStatus.COMPLETED if done else CheckStatus.IN_PROGRESS,
                    conclusion=_STATUS_CONCLUSION.get(state),
                    details_url=st.get("target_url"),
                )
            )
        return checks

    async def is_team_member(self, repo: str, team: str, login: str) -> bool:
        org, _, team_slug = team.partition("/")
        if not team_slug:
            return False
        try:
            data = await self._client.get(
                f"/orgs/{org}/teams/{team_slug}/memberships/{quote(login, safe='')}",
                repo=org,
                allow=(403, 404),
            )
        except GitHubError:
            return False
        return bool(data) and data.get("state") == "active"
