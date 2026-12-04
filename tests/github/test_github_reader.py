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

"""GitHubReader: snapshot mapping, two-pass listing, repo facts, people."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from gh_testutil import load_fixture

from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckStatus,
    Mergeable,
    PrState,
    ReviewEventState,
)
from auto_maintainer.forges.github import GitHubReader, snapshot_from_graphql
from auto_maintainer.forges.github.reader import map_check_conclusion, map_check_status


def test_review_decision_is_githubs_own_verdict():
    node = {**load_fixture("pr_node.json"), "reviewDecision": "REVIEW_REQUIRED"}
    assert snapshot_from_graphql("acme/widget", node).review_decision == (
        "REVIEW_REQUIRED"
    )


def test_snapshot_mapping():
    pr = snapshot_from_graphql("acme/widget", load_fixture("pr_node.json"))
    assert (pr.number, pr.author, pr.state, pr.is_draft) == (
        42,
        "alice",
        PrState.OPEN,
        False,
    )
    assert pr.head_repo == "alice/widget" and pr.base_ref == "main"
    assert pr.mergeable == Mergeable.MERGEABLE and pr.behind_base is True
    assert pr.labels == ["bug", "needs review"]
    assert pr.paths == ["widget/scheduler/ports.py", "tests/test_ports.py"]
    assert pr.commits[0].trailers == [("Signed-off-by", "Alice <alice@example.com>")]
    assert pr.commits[0].committed_at == datetime(2026, 10, 1, 10, tzinfo=UTC)
    assert pr.commits[1].committed_at is None
    assert (
        pr.commits[1].author_login is None
        and pr.commits[1].author_email == "bob@example.com"
    )
    assert pr.reviews[0].state == ReviewEventState.CHANGES_REQUESTED
    assert pr.reviews[0].commit_sha.startswith("aaaa1111")
    assert pr.reviews[1].author == "ghost" and pr.reviews[1].commit_sha is None
    assert pr.comments[0].id == 7001 and pr.comments[0].body == "/am review"
    thread = pr.threads[0]
    assert (
        thread.is_outdated and not thread.is_resolved and thread.comments[0].id == 8001
    )
    # People and teams apart: only people own a PR.
    assert pr.requested_reviewers == ["carol", "owen"]
    assert pr.requested_teams == ["core-team"]
    assert pr.requested_directly == ["carol"], "owen was asked as a code owner"
    assert pr.assignees == ["dave"]
    checks = {c.name: c for c in pr.checks}
    assert set(checks) == {"unit", "lint", "e2e", "codecov/patch"}
    unit = checks["unit"]
    assert (unit.id, unit.workflow, unit.run_id, unit.run_attempt) == (1, "CI", 555, 2)
    assert (
        unit.status == CheckStatus.COMPLETED
        and unit.conclusion == CheckConclusion.FAILURE
        and unit.failed
    )
    assert (
        checks["e2e"].status == CheckStatus.IN_PROGRESS
        and checks["e2e"].conclusion is None
    )
    assert (
        checks["codecov/patch"].workflow is None
        and checks["codecov/patch"].status == CheckStatus.QUEUED
    )
    assert pr.created_at.tzinfo is not None


def test_status_and_conclusion_mapping():
    assert map_check_status("COMPLETED") == CheckStatus.COMPLETED
    assert map_check_status("pending") == CheckStatus.QUEUED
    assert map_check_status(None) == CheckStatus.QUEUED
    assert map_check_conclusion("TIMED_OUT") == CheckConclusion.TIMED_OUT
    assert map_check_conclusion("STARTUP_FAILURE") == CheckConclusion.STARTUP_FAILURE
    assert map_check_conclusion(None) is None
    assert map_check_conclusion("SOMETHING_NEW") is None


def _light(number: int, updated: str, suites: list[dict]) -> dict:
    return {
        "number": number,
        "updatedAt": updated,
        "headRefOid": "0ebdf9c3a1b2c3d4e5f60718293a4b5c6d7e8f90",
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "checkSuites": {"totalCount": len(suites), "nodes": suites}
                    }
                }
            ]
        },
    }


async def test_list_open_prs_fetches_only_changed(client, router):
    state = {"suites": [{"updatedAt": "2026-10-02T09:10:00Z", "status": "IN_PROGRESS"}]}
    full_queries: list[str] = []

    def graphql(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "pullRequests(states: OPEN" in query:
            nodes = [_light(42, "2026-10-02T09:30:00Z", state["suites"])]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": nodes,
                            }
                        }
                    }
                },
            )
        full_queries.append(query)
        return httpx.Response(
            200, json={"data": {"repository": {"p42": load_fixture("pr_node.json")}}}
        )

    router.post("/graphql").mock(side_effect=graphql)
    reader = GitHubReader(client)
    first = await reader.list_open_prs("acme/widget")
    second = await reader.list_open_prs("acme/widget")
    assert [p.number for p in first] == [42] and second == first
    assert len(full_queries) == 1, "an unchanged PR is served from the cache"
    state["suites"] = [{"updatedAt": "2026-10-02T09:20:00Z", "status": "COMPLETED"}]
    await reader.list_open_prs("acme/widget")
    assert len(full_queries) == 2, "a check suite update refetches the PR"
    assert "p42: pullRequest(number: 42)" in full_queries[0]


async def test_get_pr_updates_cached_snapshot_for_list_open_prs(client, router):
    """A direct ``get_pr`` refreshes the cached snapshot for ``list_open_prs``,
    so a later poll whose check-suite light fingerprint did not change does not
    overwrite the fresher check counts backwards."""
    suite = [{"updatedAt": "2026-10-02T09:10:00Z", "status": "IN_PROGRESS"}]
    full_queries: list[str] = []
    e2e_done = [False]

    def pr_node() -> dict:
        node = load_fixture("pr_node.json")
        if e2e_done[0]:
            for cs in node["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"]:
                for cr in cs["checkRuns"]["nodes"]:
                    if cr["name"] == "e2e":
                        cr["status"] = "COMPLETED"
                        cr["conclusion"] = "SUCCESS"
        return node

    def graphql(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "pullRequests(states: OPEN" in query:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [_light(42, "2026-10-02T09:30:00Z", suite)],
                            }
                        }
                    }
                },
            )
        full_queries.append(query)
        return httpx.Response(200, json={"data": {"repository": {"p42": pr_node()}}})

    router.post("/graphql").mock(side_effect=graphql)
    reader = GitHubReader(client)
    [initial] = await reader.list_open_prs("acme/widget")
    assert next(c for c in initial.checks if c.name == "e2e").status == (
        CheckStatus.IN_PROGRESS
    )
    assert len(full_queries) == 1

    e2e_done[0] = True
    fresh = await reader.get_pr("acme/widget", 42)
    assert fresh is not None
    assert next(c for c in fresh.checks if c.name == "e2e").status == (
        CheckStatus.COMPLETED
    )
    assert len(full_queries) == 2

    [after] = await reader.list_open_prs("acme/widget")
    assert next(c for c in after.checks if c.name == "e2e").status == (
        CheckStatus.COMPLETED
    )
    assert len(full_queries) == 2, "light fingerprint unchanged, served updated cache"


async def test_list_open_prs_refetches_after_cache_age(client, router):
    now = [1000.0]

    def graphql(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "pullRequests(states: OPEN" in query:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [_light(42, "2026-10-02T09:30:00Z", [])],
                            }
                        }
                    }
                },
            )
        return httpx.Response(
            200, json={"data": {"repository": {"p42": load_fixture("pr_node.json")}}}
        )

    route = router.post("/graphql").mock(side_effect=graphql)
    reader = GitHubReader(client, snapshot_cache_seconds=60, clock=lambda: now[0])
    await reader.list_open_prs("acme/widget")
    now[0] += 61
    await reader.list_open_prs("acme/widget")
    assert route.call_count == 4


async def test_get_pr_missing_returns_none(client, router):
    router.post("/graphql").respond(
        200,
        json={
            "data": {"repository": {"p7": None}},
            "errors": [{"type": "NOT_FOUND", "message": "no PR"}],
        },
    )
    assert await GitHubReader(client).get_pr("acme/widget", 7) is None


async def test_get_repo_with_unreadable_protection(client, router):
    router.get("/repos/acme/widget").respond(
        200, json={"default_branch": "main", "private": True}
    )
    router.get("/repos/acme/widget/branches/main").respond(
        200,
        json={
            "commit": {"sha": "abc123"},
            "protected": True,
            "protection": {
                "required_status_checks": {
                    "contexts": ["lint"],
                    "checks": [{"context": "unit"}],
                }
            },
        },
    )
    router.get("/repos/acme/widget/branches/main/protection").respond(
        403, json={"message": "admin only"}
    )
    router.get("/repos/acme/widget/rules/branches/main").respond(
        200,
        json=[
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 2,
                    "require_code_owner_review": True,
                    "require_last_push_approval": True,
                    "dismiss_stale_reviews_on_push": False,
                    "required_review_thread_resolution": True,
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [{"context": "e2e"}],
                },
            },
        ],
    )
    router.get("/repos/acme/widget/labels").respond(200, json=[{"name": "bug"}])
    router.get(
        "/repos/acme/widget/actions/permissions/fork-pr-contributor-approval"
    ).respond(403, json={"message": "admin only"})
    info = await GitHubReader(client).get_repo("acme/widget")
    assert info.default_branch_sha == "abc123" and info.private
    assert info.requires_thread_resolution is True, "from the branch's ruleset"
    assert info.fork_approval is None, "unreadable without admin"
    assert info.required_checks == ["e2e", "lint", "unit"]
    assert info.requires_up_to_date is True and info.required_approvals == 2
    assert info.requires_code_owner_reviews is True, "from the branch's ruleset"
    assert info.requires_last_push_approval is True
    assert info.dismisses_stale_reviews is False
    assert info.labels == ["bug"]
    assert info.merge_methods is None, "GitHub shows them only to who may push"


async def test_get_repo_unprotected_branch(client, router):
    router.get("/repos/acme/widget").respond(
        200,
        json={
            "default_branch": "dev",
            "allow_squash_merge": True,
            "allow_merge_commit": False,
            "allow_rebase_merge": False,
        },
    )
    router.get("/repos/acme/widget/branches/dev").respond(
        200, json={"commit": {"sha": "s"}, "protected": False}
    )
    router.get("/repos/acme/widget/rules/branches/dev").respond(200, json=[])
    router.get("/repos/acme/widget/labels").respond(200, json=[])
    router.get(
        "/repos/acme/widget/actions/permissions/fork-pr-contributor-approval"
    ).respond(200, json={"approval_policy": "all_external_contributors"})
    info = await GitHubReader(client).get_repo("acme/widget")
    assert info.fork_approval == "all_external_contributors"
    assert info.requires_thread_resolution is False
    assert (
        info.required_checks,
        info.requires_up_to_date,
        info.required_approvals,
        info.requires_code_owner_reviews,
    ) == ([], False, 0, False)
    assert info.merge_methods == ["squash"], "only the methods the repository allows"


async def test_behind_by_compares_the_head_with_its_base(client, router):
    router.get("/repos/acme/widget/compare/main...abc").respond(
        200, json={"behind_by": 3, "ahead_by": 1}
    )
    router.get("/repos/acme/widget/compare/main...gone").respond(404, json={})
    reader = GitHubReader(client)
    assert await reader.behind_by("acme/widget", "main", "abc") == 3
    assert await reader.behind_by("acme/widget", "main", "gone") is None


async def test_permission_mapping(client, router):
    router.get("/repos/acme/widget/collaborators/maint/permission").respond(
        200, json={"permission": "write", "role_name": "maintain"}
    )
    router.get("/repos/acme/widget/collaborators/old/permission").respond(
        200, json={"permission": "write"}
    )
    router.get("/repos/acme/widget/collaborators/nobody/permission").respond(
        404, json={"message": "Not Found"}
    )
    reader = GitHubReader(client)
    assert await reader.get_permission("acme/widget", "maint") == Permission.MAINTAIN
    assert await reader.get_permission("acme/widget", "old") == Permission.WRITE
    assert await reader.get_permission("acme/widget", "nobody") == Permission.NONE


async def test_collaborators_with_their_roles(client, router):
    """Everyone with access, through any affiliation, with their role; nothing when
    the service's sign-in may not list them."""
    route = router.get("/repos/acme/widget/collaborators").respond(
        200,
        json=[
            {"login": "alice", "role_name": "admin"},
            {"login": "bob", "role_name": "write"},
            {"login": "carol", "role_name": "triage"},
        ],
    )
    router.get("/repos/acme/secret/collaborators").respond(
        403, json={"message": "Must have push access to view repository collaborators."}
    )
    reader = GitHubReader(client)
    assert await reader.list_collaborators("acme/widget") == [
        ("alice", Permission.ADMIN),
        ("bob", Permission.WRITE),
        ("carol", Permission.TRIAGE),
    ]
    assert route.calls.last.request.url.params["affiliation"] == "all"
    assert await reader.list_collaborators("acme/secret") == []


async def test_a_commits_checks_and_statuses(client, router):
    """A commit's check runs and outside statuses, as a deploy waits on them."""
    from auto_maintainer.domain.snapshot import ci_verdict

    router.get("/repos/acme/widget/commits/abc/check-runs").respond(
        200,
        json={
            "total_count": 1,
            "check_runs": [
                {
                    "id": 7,
                    "name": "Tests",
                    "status": "completed",
                    "conclusion": "success",
                }
            ],
        },
    )
    router.get("/repos/acme/widget/commits/abc/status").respond(
        200, json={"statuses": [{"context": "docs", "state": "pending"}]}
    )
    checks = await GitHubReader(client).commit_checks("acme/widget", "abc")
    assert [(c.name, c.status, c.conclusion) for c in checks] == [
        ("Tests", "completed", "success"),
        ("docs", "in_progress", None),
    ]
    assert ci_verdict(checks) == "pending"
    assert ci_verdict(checks[:1]) == "passed"
    assert ci_verdict([]) == "unknown"


async def test_team_membership(client, router):
    router.get("/orgs/acme/teams/core/memberships/alice").respond(
        200, json={"state": "active"}
    )
    router.get("/orgs/acme/teams/core/memberships/bob").respond(
        200, json={"state": "pending"}
    )
    router.get("/orgs/acme/teams/core/memberships/eve").respond(404)
    reader = GitHubReader(client)
    assert await reader.is_team_member("acme/widget", "acme/core", "alice")
    assert not await reader.is_team_member("acme/widget", "acme/core", "bob")
    assert not await reader.is_team_member("acme/widget", "acme/core", "eve")


async def test_get_file_and_list_dir(client, router):
    router.get(
        "/repos/acme/widget/contents/.github/auto-maintainer.yml",
        params={"ref": "main"},
    ).respond(
        200, json={"type": "file", "encoding": "base64", "content": "c2NoZW1hOiAx\n"}
    )
    router.get("/repos/acme/widget/contents/missing.txt").respond(404)
    router.get("/repos/acme/widget/contents/.github").respond(
        200,
        json=[
            {"name": "workflows", "type": "dir"},
            {"name": "CODEOWNERS", "type": "file"},
        ],
    )
    reader = GitHubReader(client)
    assert (
        await reader.get_file("acme/widget", ".github/auto-maintainer.yml", ref="main")
        == "schema: 1"
    )
    assert await reader.get_file("acme/widget", "missing.txt") is None
    assert await reader.get_file("acme/widget", ".github") is None
    assert await reader.list_dir("acme/widget", ".github") == [
        "workflows",
        "CODEOWNERS",
    ]
    assert await reader.list_dir("acme/widget", "missing.txt") == []


async def test_path_changed_by_merged_pr(client, router):
    router.get(
        "/repos/acme/widget/commits", params={"path": "CONTRIBUTING.md"}
    ).respond(
        200,
        json=[
            {
                "sha": "c1",
                "committer": {"login": "web-flow"},
                "author": {"login": "alice"},
            }
        ],
    )
    router.get("/repos/acme/widget/commits/c1/pulls").respond(
        200, json=[{"number": 5, "merged_at": "2026-10-01T00:00:00Z"}]
    )
    router.get("/repos/acme/widget/pulls/5").respond(
        200, json={"merged_by": {"login": "maint"}}
    )
    assert (
        await GitHubReader(client).path_changed_by("acme/widget", "CONTRIBUTING.md")
        == "maint"
    )


async def test_path_changed_by_direct_push_and_missing(client, router):
    route = router.get("/repos/acme/widget/commits").respond(
        200,
        json=[
            {
                "sha": "c2",
                "committer": {"login": "web-flow"},
                "author": {"login": "alice"},
            }
        ],
    )
    router.get("/repos/acme/widget/commits/c2/pulls").respond(200, json=[])
    reader = GitHubReader(client)
    assert (
        await reader.path_changed_by("acme/widget", "README.md", ref="dev") == "alice"
    )
    assert route.calls[0].request.url.params["sha"] == "dev"
    route.respond(200, json=[])
    assert await reader.path_changed_by("acme/widget", "nothing.md") is None


async def test_default_branch_sha_and_service_login(client, router):
    router.get("/repos/acme/widget").respond(200, json={"default_branch": "main"})
    router.get("/repos/acme/widget/git/ref/heads/main").respond(
        200, json={"object": {"sha": "deadbeef"}}
    )
    router.get("/user").respond(200, json={"login": "svc-bot"})
    reader = GitHubReader(client)
    assert await reader.default_branch_sha("acme/widget") == "deadbeef"
    assert await reader.service_login() == "svc-bot"


async def test_open_issues_exclude_prs(client, router):
    router.get("/repos/acme/widget/issues").respond(
        200,
        json=[
            {
                "number": 1,
                "title": "bug",
                "user": {"login": "u"},
                "labels": [{"name": "bug"}],
            },
            {"number": 2, "title": "a PR", "user": {"login": "u"}, "pull_request": {}},
        ],
    )
    issues = await GitHubReader(client).list_open_issues("acme/widget")
    assert [(i.number, i.labels) for i in issues] == [(1, ["bug"])]


async def test_merged_prs_newest_first(client, router):
    router.post("/graphql").respond(
        200,
        json={
            "data": {
                "repository": {
                    "pullRequests": {
                        "nodes": [
                            {
                                "number": 1,
                                "title": "old",
                                "mergedAt": "2026-01-01T00:00:00Z",
                                "author": {"login": "a"},
                                "labels": {"nodes": []},
                                "reviews": {"totalCount": 1},
                                "commits": {"nodes": [{"commit": {"message": "m1"}}]},
                            },
                            {
                                "number": 2,
                                "title": "new",
                                "mergedAt": "2026-02-01T00:00:00Z",
                                "author": None,
                                "labels": {"nodes": [{"name": "bug"}]},
                                "reviews": {"totalCount": 0},
                                "commits": {"nodes": []},
                            },
                        ]
                    }
                }
            }
        },
    )
    merged = await GitHubReader(client).list_merged_prs("acme/widget", limit=2)
    assert [m.number for m in merged] == [2, 1]
    assert (
        merged[0].author == "ghost"
        and merged[1].commit_messages == ["m1"]
        and merged[1].review_count == 1
    )


def test_a_workflow_github_holds_for_approval_is_a_check_that_has_not_run():
    node = load_fixture("pr_node.json")
    suites = node["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"]
    suites.append(
        {
            "status": "COMPLETED",
            "conclusion": "ACTION_REQUIRED",
            "workflowRun": {
                "databaseId": 991,
                "runAttempt": 1,
                "url": "https://github.com/acme/widget/actions/runs/991",
                "workflow": {"name": "CI"},
            },
            "checkRuns": {"nodes": []},
        }
    )
    pr = snapshot_from_graphql("acme/widget", node)
    [held] = [c for c in pr.checks if c.awaiting_approval]
    assert (held.name, held.workflow, held.run_id) == ("CI", "CI", 991)
    assert held.status != "completed" and not held.failed
    assert held.details_url == "https://github.com/acme/widget/actions/runs/991"


async def test_lists_one_query_cuts_short_are_read_to_the_end(client, router):
    """A PR with more review threads, or a matrix workflow with more jobs, than one
    query returns is judged on all of them: a failed job on the second page still
    fails its CI, and the oldest threads still count."""
    node = load_fixture("pr_node.json")
    node["id"] = "PR_1"
    node["commits"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "c1"}
    node["reviewThreads"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "t1"}
    suite = node["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"][0]
    suite["id"] = "CS_1"
    suite["checkRuns"]["pageInfo"] = {"hasNextPage": True, "endCursor": "r1"}
    earlier_commit = {
        "commit": {
            "oid": "0000111122223333444455556666777788889999",
            "message": "feat: initial work",
            "committedDate": "2026-09-30T10:00:00Z",
            "author": {
                "name": "Carol",
                "email": "carol@example.com",
                "user": {"login": "carol"},
            },
        }
    }
    older = {
        "id": "PRRT_old",
        "isResolved": True,
        "isOutdated": False,
        "path": "a.py",
        "line": 1,
        "comments": {"nodes": []},
    }
    late = {
        "databaseId": 99,
        "name": "matrix (py3.12)",
        "status": "COMPLETED",
        "conclusion": "FAILURE",
        "detailsUrl": None,
        "startedAt": None,
        "completedAt": None,
        "summary": None,
    }
    asked: list[dict] = []

    def graphql(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        if "node(id: $id)" not in query:
            return httpx.Response(200, json={"data": {"repository": {"p42": node}}})
        asked.append(variables)
        if variables["id"] == "PR_1" and "commits" in query:
            page = {"pageInfo": {"hasPreviousPage": False, "startCursor": None}}
            return httpx.Response(
                200,
                json={
                    "data": {"node": {"commits": {**page, "nodes": [earlier_commit]}}}
                },
            )
        if variables["id"] == "PR_1" and "reviewThreads" in query:
            page = {"pageInfo": {"hasPreviousPage": False, "startCursor": None}}
            return httpx.Response(
                200,
                json={"data": {"node": {"reviewThreads": {**page, "nodes": [older]}}}},
            )
        if variables["id"] == "CS_1":
            page = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
            return httpx.Response(
                200, json={"data": {"node": {"checkRuns": {**page, "nodes": [late]}}}}
            )
        return httpx.Response(400, json={"message": f"unexpected {query}"})

    router.post("/graphql").mock(side_effect=graphql)
    pr = await GitHubReader(client).get_pr("acme/widget", 42)
    assert pr is not None
    assert pr.commits[0].sha == "0000111122223333444455556666777788889999"
    assert pr.commits[0].author_login == "carol"
    assert pr.threads[0].id == "PRRT_old", "older threads come first"
    assert (
        len(pr.threads)
        == len(load_fixture("pr_node.json")["reviewThreads"]["nodes"]) + 1
    )
    assert any(c.id == 99 and c.conclusion == "failure" for c in pr.checks)
    assert {(a["id"], a["cursor"]) for a in asked} == {
        ("PR_1", "c1"),
        ("PR_1", "t1"),
        ("CS_1", "r1"),
    }


async def test_a_ruleset_narrows_the_merge_methods(client, router):
    router.get("/repos/acme/widget").respond(
        200,
        json={
            "default_branch": "main",
            "allow_squash_merge": True,
            "allow_merge_commit": True,
            "allow_rebase_merge": True,
        },
    )
    router.get("/repos/acme/widget/branches/main").respond(
        200, json={"commit": {"sha": "s"}, "protected": False}
    )
    router.get("/repos/acme/widget/rules/branches/main").respond(
        200,
        json=[
            {
                "type": "pull_request",
                "parameters": {"allowed_merge_methods": ["squash"]},
            }
        ],
    )
    router.get("/repos/acme/widget/labels").respond(200, json=[])
    router.get(
        "/repos/acme/widget/actions/permissions/fork-pr-contributor-approval"
    ).respond(404)
    info = await GitHubReader(client).get_repo("acme/widget")
    assert info.merge_methods == ["squash"]


def test_commit_statuses_count_as_checks():
    """An outside service such as Read the Docs reports a commit status, not a check
    run; a branch rule may require it all the same."""
    node = load_fixture("pr_node.json")
    commit = node["headCommit"]["nodes"][0]["commit"]
    commit["status"] = {
        "contexts": [
            {
                "context": "docs/readthedocs.org:rlinf",
                "state": "SUCCESS",
                "targetUrl": "https://rlinf--42.org.readthedocs.build/en/42/",
                "createdAt": "2026-11-12T09:27:48Z",
            },
            {"context": "deploy/preview", "state": "PENDING", "targetUrl": None},
        ]
    }
    pr = snapshot_from_graphql("acme/widget", node)
    docs = next(c for c in pr.checks if c.name == "docs/readthedocs.org:rlinf")
    assert docs.conclusion == CheckConclusion.SUCCESS
    assert docs.status == CheckStatus.COMPLETED and docs.id < 0
    assert docs.details_url and docs.workflow is None and not docs.awaiting_approval
    preview = next(c for c in pr.checks if c.name == "deploy/preview")
    assert preview.conclusion is None and preview.status == CheckStatus.IN_PROGRESS
    again = snapshot_from_graphql("acme/widget", node)
    assert [c.id for c in again.checks] == [c.id for c in pr.checks], "stable ids"


def test_light_fingerprint_tracks_individual_status_contexts():
    """When one Read the Docs context finishes (switching from build page to preview)
    while a sibling context stays PENDING, the combined status.state is unchanged;
    per-context states still change the light fingerprint so the snapshot refreshes."""
    from auto_maintainer.forges.github.reader import _light_fingerprint

    base = {
        "updatedAt": "2026-11-20T00:00:00Z",
        "headRefOid": "a" * 40,
        "reviewDecision": None,
        "reviewThreads": {"totalCount": 0, "nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "status": {
                            "state": "PENDING",
                            "contexts": [
                                {
                                    "context": "docs/readthedocs.org:en",
                                    "state": "PENDING",
                                },
                                {
                                    "context": "docs/readthedocs.org:cn",
                                    "state": "PENDING",
                                },
                            ],
                        },
                        "checkSuites": {"totalCount": 0, "nodes": []},
                    }
                }
            ]
        },
    }
    finished_en = {
        **base,
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "status": {
                            "state": "PENDING",
                            "contexts": [
                                {
                                    "context": "docs/readthedocs.org:en",
                                    "state": "SUCCESS",
                                },
                                {
                                    "context": "docs/readthedocs.org:cn",
                                    "state": "PENDING",
                                },
                            ],
                        },
                        "checkSuites": {"totalCount": 0, "nodes": []},
                    }
                }
            ]
        },
    }
    assert _light_fingerprint(base) != _light_fingerprint(finished_en)


def test_light_fingerprint_tracks_mergeable_and_merge_state():
    """Another PR merging into the base branch changes mergeability and merge state
    without touching ``updatedAt``, ``headRefOid``, reviews, or checks."""
    from auto_maintainer.forges.github.reader import _LIGHT_QUERY, _light_fingerprint

    assert "mergeable" in _LIGHT_QUERY and "mergeStateStatus" in _LIGHT_QUERY
    base = {
        "updatedAt": "2026-11-20T00:00:00Z",
        "headRefOid": "a" * 40,
        "reviewDecision": None,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewThreads": {"totalCount": 0, "nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "status": None,
                        "checkSuites": {"totalCount": 0, "nodes": []},
                    }
                }
            ]
        },
    }
    assert _light_fingerprint(base) != _light_fingerprint(
        {**base, "mergeable": "UNKNOWN"}
    )
    assert _light_fingerprint(base) != _light_fingerprint(
        {**base, "mergeable": "CONFLICTING"}
    )
    assert _light_fingerprint(base) != _light_fingerprint(
        {**base, "mergeStateStatus": "BEHIND"}
    )


async def test_list_open_prs_refetches_when_mergeability_changes_or_was_unknown(
    client, router
):
    """After another PR merges into the base branch, GitHub recalculates mergeability
    (transiently returning ``UNKNOWN`` before settling on ``CONFLICTING``) without
    changing ``updatedAt``; ``list_open_prs`` refreshes past both stale ``MERGEABLE``
    and cached ``UNKNOWN``."""
    state = {
        "light_mergeable": "MERGEABLE",
        "light_state": "CLEAN",
        "full_mergeable": "MERGEABLE",
        "full_state": "CLEAN",
    }
    full_queries: list[str] = []

    def graphql(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "pullRequests(states: OPEN" in query:
            node = {
                **_light(42, "2026-10-02T09:30:00Z", []),
                "mergeable": state["light_mergeable"],
                "mergeStateStatus": state["light_state"],
            }
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [node],
                            }
                        }
                    }
                },
            )
        full_queries.append(query)
        full = {
            **load_fixture("pr_node.json"),
            "mergeable": state["full_mergeable"],
            "mergeStateStatus": state["full_state"],
        }
        return httpx.Response(200, json={"data": {"repository": {"p42": full}}})

    router.post("/graphql").mock(side_effect=graphql)
    reader = GitHubReader(client)

    [first] = await reader.list_open_prs("acme/widget")
    assert first.mergeable == Mergeable.MERGEABLE
    assert len(full_queries) == 1

    # Unchanged settled mergeability stays cached.
    [cached] = await reader.list_open_prs("acme/widget")
    assert cached.mergeable == Mergeable.MERGEABLE
    assert len(full_queries) == 1

    # Another PR merges into main: GitHub transiently returns UNKNOWN.
    state["light_mergeable"] = "UNKNOWN"
    state["light_state"] = "UNKNOWN"
    state["full_mergeable"] = "UNKNOWN"
    state["full_state"] = "UNKNOWN"
    [recomputing] = await reader.list_open_prs("acme/widget")
    assert recomputing.mergeable == Mergeable.UNKNOWN
    assert len(full_queries) == 2

    # Even if the light query still sees UNKNOWN, a cached UNKNOWN snapshot is
    # refetched so a full query can pick up the settled verdict immediately.
    state["full_mergeable"] = "CONFLICTING"
    state["full_state"] = "DIRTY"
    [settled] = await reader.list_open_prs("acme/widget")
    assert settled.mergeable == Mergeable.CONFLICTING
    assert len(full_queries) == 3

    # Once light and full agree on CONFLICTING/DIRTY, one refresh syncs the
    # fingerprint and subsequent listings hit the cache.
    state["light_mergeable"] = "CONFLICTING"
    state["light_state"] = "DIRTY"
    [synced] = await reader.list_open_prs("acme/widget")
    assert synced.mergeable == Mergeable.CONFLICTING
    assert len(full_queries) == 4
    [hit] = await reader.list_open_prs("acme/widget")
    assert hit.mergeable == Mergeable.CONFLICTING
    assert len(full_queries) == 4


async def test_list_open_prs_refetches_transient_unknown_cached_by_get_pr(
    client, router
):
    """A ``get_pr`` that transiently reads ``UNKNOWN`` while keeping the prior light
    fingerprint does not leave ``list_open_prs`` serving ``UNKNOWN``."""
    full_mergeable = ["MERGEABLE"]
    full_queries: list[str] = []

    def graphql(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "pullRequests(states: OPEN" in query:
            node = {
                **_light(42, "2026-10-02T09:30:00Z", []),
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
            }
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [node],
                            }
                        }
                    }
                },
            )
        full_queries.append(query)
        full = {
            **load_fixture("pr_node.json"),
            "mergeable": full_mergeable[0],
            "mergeStateStatus": "CLEAN",
        }
        return httpx.Response(200, json={"data": {"repository": {"p42": full}}})

    router.post("/graphql").mock(side_effect=graphql)
    reader = GitHubReader(client)

    [initial] = await reader.list_open_prs("acme/widget")
    assert initial.mergeable == Mergeable.MERGEABLE
    assert len(full_queries) == 1

    full_mergeable[0] = "UNKNOWN"
    transient = await reader.get_pr("acme/widget", 42)
    assert transient is not None and transient.mergeable == Mergeable.UNKNOWN
    assert len(full_queries) == 2

    full_mergeable[0] = "MERGEABLE"
    [recovered] = await reader.list_open_prs("acme/widget")
    assert recovered.mergeable == Mergeable.MERGEABLE
    assert len(full_queries) == 3


@pytest.mark.parametrize(
    ("bypass", "expected"),
    [("never", False), ("always", True), ("pull_requests_only", True), (None, None)],
)
async def test_whether_the_account_may_merge_past_the_branchs_rulesets(
    client, router, bypass, expected
):
    """A ruleset the account cannot bypass refuses any merge of its that the ruleset
    blocks, so a merge it tries is safe; one it may bypass, it could merge past."""
    router.get("/repos/acme/widget").respond(
        200, json={"default_branch": "main", "permissions": {"admin": True}}
    )
    router.get("/repos/acme/widget/branches/main").respond(
        200, json={"commit": {"sha": "s"}, "protected": False}
    )
    router.get("/repos/acme/widget/rules/branches/main").respond(
        200,
        json=[
            {"type": "pull_request", "ruleset_id": 7, "parameters": {}},
            {"type": "required_status_checks", "ruleset_id": 7, "parameters": {}},
        ],
    )
    ruleset = router.get("/repos/acme/widget/rulesets/7").respond(
        200,
        json={"id": 7} | ({"current_user_can_bypass": bypass} if bypass else {}),
    )
    router.get("/repos/acme/widget/labels").respond(200, json=[])
    router.get(
        "/repos/acme/widget/actions/permissions/fork-pr-contributor-approval"
    ).respond(404)
    info = await GitHubReader(client).get_repo("acme/widget")
    assert info.service_bypasses_rules is expected
    assert ruleset.call_count == 1, "each ruleset read once"


async def test_an_admin_merges_past_branch_protection_that_spares_admins(
    client, router
):
    router.get("/repos/acme/widget").respond(
        200, json={"default_branch": "main", "permissions": {"admin": True}}
    )
    router.get("/repos/acme/widget/branches/main").respond(
        200, json={"commit": {"sha": "s"}, "protected": True}
    )
    router.get("/repos/acme/widget/branches/main/protection").respond(
        200, json={"enforce_admins": {"enabled": False}}
    )
    router.get("/repos/acme/widget/rules/branches/main").respond(200, json=[])
    router.get("/repos/acme/widget/labels").respond(200, json=[])
    router.get(
        "/repos/acme/widget/actions/permissions/fork-pr-contributor-approval"
    ).respond(404)
    info = await GitHubReader(client).get_repo("acme/widget")
    assert info.service_bypasses_rules is True


@pytest.mark.parametrize(
    ("protection_status", "bypass", "expected"),
    [
        (404, "never", False),
        (404, "always", True),
        (403, "never", None),
    ],
)
async def test_ruleset_only_protected_branch_distinguishes_404_from_403_protection(
    client, router, protection_status, bypass, expected
):
    """GitHub sets ``protected: true`` on ``/branches/{branch}`` when a ruleset
    protects the branch even with no classic branch protection (``/protection``
    returns 404 ``Branch not protected``); only 403 means classic protection is
    unreadable."""
    router.get("/repos/acme/widget").respond(
        200, json={"default_branch": "main", "permissions": {"admin": True}}
    )
    router.get("/repos/acme/widget/branches/main").respond(
        200, json={"commit": {"sha": "s"}, "protected": True}
    )
    router.get("/repos/acme/widget/branches/main/protection").respond(
        protection_status,
        json={"message": "Branch not protected"}
        if protection_status == 404
        else {"message": "Must have admin rights to Repository."},
    )
    router.get("/repos/acme/widget/rules/branches/main").respond(
        200,
        json=[{"type": "pull_request", "ruleset_id": 7, "parameters": {}}],
    )
    router.get("/repos/acme/widget/rulesets/7").respond(
        200, json={"id": 7, "current_user_can_bypass": bypass}
    )
    router.get("/repos/acme/widget/labels").respond(200, json=[])
    router.get(
        "/repos/acme/widget/actions/permissions/fork-pr-contributor-approval"
    ).respond(404)
    info = await GitHubReader(client).get_repo("acme/widget")
    assert info.service_bypasses_rules is expected


def test_review_thread_comment_uses_original_commit_sha():
    """GitHub advances ``commit.oid`` to the PR head for non-outdated threads;
    ``ThreadComment.commit_sha`` keeps ``originalCommit.oid`` when present and
    falls back to ``commit.oid`` otherwise."""
    from auto_maintainer.forges.github.reader import _PR_FIELDS

    assert "originalCommit { oid }" in _PR_FIELDS
    node = load_fixture("pr_node.json")
    node["reviewThreads"]["nodes"] = [
        {
            "id": "PRRT_live",
            "isResolved": False,
            "isOutdated": False,
            "path": "widget/scheduler/ports.py",
            "line": 12,
            "comments": {
                "nodes": [
                    {
                        "databaseId": 8101,
                        "author": {"login": "maint"},
                        "body": "Pin this version.",
                        "createdAt": "2026-10-01T12:00:00Z",
                        "originalCommit": {"oid": "1111" * 10},
                        "commit": {"oid": "9999" * 10},
                    },
                    {
                        "databaseId": 8102,
                        "author": {"login": "alice"},
                        "body": "Done.",
                        "createdAt": "2026-10-01T13:00:00Z",
                        "originalCommit": None,
                        "commit": {"oid": "9999" * 10},
                    },
                ]
            },
        }
    ]
    pr = snapshot_from_graphql("acme/widget", node)
    assert pr.threads[0].comments[0].commit_sha == "1111" * 10
    assert pr.threads[0].comments[1].commit_sha == "9999" * 10
