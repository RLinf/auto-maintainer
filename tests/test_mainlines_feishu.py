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

"""M1 tests: Feishu URL parsing, FeishuClient adapter (Docx/Wiki/Bitable/Cards),
mainlines domain reconciliation, stage-goal boosts, MainlinePlaybook, and web API."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.mainlines import (
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
    FEISHU_SECRETS,
    FEISHU_VERIFICATION_TOKEN,
    FEISHU_WEBHOOK_URL,
    FeishuFetchedDoc,
    FeishuSourceConfig,
    Mainline,
    MainlineDeliverable,
    MainlineRoadmap,
    PrMainlineMatch,
    classify_feishu_error,
    dump_mainlines_yaml,
    infer_feishu_signals,
    mainlines_to_stage_goals,
    parse_feishu_url,
    parse_mainlines_yaml,
    reconcile_roadmap,
    resolve_person_name,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.records import PersonAlias
from auto_maintainer.domain.snapshot import (
    CheckRun,
    IssueSnapshot,
    Mergeable,
    PrFile,
    PrSnapshot,
)
from auto_maintainer.notify.feishu import FeishuClient, docx_blocks_to_markdown
from auto_maintainer.testing.fakes import FakeSecrets
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


def _pr(
    number: int,
    title: str,
    *,
    author: str = "alice",
    state: str = "OPEN",
    failing: bool = False,
    paths: list[str] | None = None,
) -> PrSnapshot:
    checks = (
        [CheckRun(id=1, name="unit", status="completed", conclusion="failure")]
        if failing
        else []
    )
    return PrSnapshot(
        repo=REPO,
        number=number,
        title=title,
        body="",
        author=author,
        state=state,
        base_ref="main",
        head_ref=f"feat/pr-{number}",
        head_sha=f"{number:040x}",
        url=f"https://github.com/{REPO}/pull/{number}",
        labels=[],
        checks=checks,
        files=[PrFile(path=p, additions=10, deletions=2) for p in (paths or [])],
        additions=10,
        deletions=2,
        created_at=datetime(2026, 12, 1, 10, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 10, tzinfo=UTC),
    )


def _issue(
    number: int,
    title: str,
    *,
    body: str = "",
    labels: list[str] | None = None,
) -> IssueSnapshot:
    return IssueSnapshot(
        repo=REPO,
        number=number,
        title=title,
        body=body,
        author="maria",
        url=f"https://github.com/{REPO}/issues/{number}",
        labels=labels or [],
        created_at=datetime(2026, 12, 1, 8, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 8, tzinfo=UTC),
    )


@contextlib.asynccontextmanager
async def _client(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


def test_parse_feishu_url_and_yaml_roundtrip() -> None:
    docx = parse_feishu_url("https://myorg.feishu.cn/docx/DocTok12345?from=copy")
    assert docx is not None
    assert docx.kind == "docx"
    assert docx.token == "DocTok12345"

    wiki = parse_feishu_url(
        "https://myorg.larksuite.com/wiki/WikiTok999?table=tblABC&view=vewXYZ"
    )
    assert wiki is not None
    assert wiki.kind == "wiki"
    assert wiki.token == "WikiTok999"
    assert wiki.table_id == "tblABC"
    assert wiki.view_id == "vewXYZ"

    bitable = parse_feishu_url(
        "https://team.larkoffice.com/base/AppBase777?table=tbl111&view=vew222"
    )
    assert bitable is not None
    assert bitable.kind == "bitable"
    assert bitable.token == "AppBase777"
    assert bitable.table_id == "tbl111"
    assert bitable.view_id == "vew222"

    # Reject non-http(s), non-feishu, and credential-bearing URLs
    assert parse_feishu_url("file:///etc/passwd") is None
    assert parse_feishu_url("https://example.com/docx/abc12345") is None
    assert parse_feishu_url("https://user:pass@myorg.feishu.cn/docx/abc12345") is None

    roadmap = MainlineRoadmap(
        sources=[
            FeishuSourceConfig(
                id="q2",
                title="Q2 Roadmap",
                url=docx.url,
                kind="docx",
                role="roadmap",
            )
        ],
        mainlines=[
            Mainline(
                id="real_hw",
                title="Real Hardware",
                priority="P0",
                owner="maria",
                deliverables=[
                    MainlineDeliverable(
                        id="arm_v2",
                        title="Arm driver v2",
                        critical_path=True,
                        linked_prs=[101],
                        pinned=True,
                    )
                ],
            )
        ],
    )
    loaded = parse_mainlines_yaml(dump_mainlines_yaml(roadmap))
    assert loaded is not None
    assert loaded.mainlines[0].deliverables[0].pinned is True
    assert loaded.sources[0].kind == "docx"


def test_resolve_person_name_with_chinese_aliases() -> None:
    aliases = [
        PersonAlias(login="zhangsan_gh", alias="张三", set_by="maria"),
        PersonAlias(login="lisi_gh", alias="李四", set_by="maria"),
    ]
    known = {"zhangsan_gh", "lisi_gh", "maria"}
    assert resolve_person_name("@maria", aliases, known) == "maria"
    assert resolve_person_name("MARIA", aliases, known) == "maria"
    assert resolve_person_name("张三（外部）", aliases, known) == "zhangsan_gh"
    assert resolve_person_name("李四 (Intern)", aliases, known) == "lisi_gh"
    assert resolve_person_name("王五", aliases, known) is None


@pytest.mark.asyncio
async def test_feishu_client_docx_wiki_bitable_and_cards() -> None:
    secrets = FakeSecrets()
    await secrets.set(FEISHU_APP_ID, "cli_test_app", "maria")
    await secrets.set(FEISHU_APP_SECRET, "sec_test_secret", "maria")
    await secrets.set(
        FEISHU_WEBHOOK_URL,
        "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook",
        "maria",
    )

    calls: list[tuple[str, str]] = []
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/auth/v3/tenant_access_token/internal"):
            token_calls += 1
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-cached-tok", "expire": 7200},
            )
        if path.endswith("/docx/v1/documents/DocTok12345"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "document": {
                            "title": "Q2 Planning",
                            "revision_id": 42,
                        }
                    },
                },
            )
        if path.endswith("/docx/v1/documents/DocTok12345/blocks"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "has_more": False,
                        "items": [
                            {
                                "block_type": 3,
                                "heading1": {
                                    "elements": [
                                        {"text_run": {"content": "Mainline A"}}
                                    ]
                                },
                            },
                            {
                                "block_type": 17,
                                "todo": {
                                    "style": {"done": False},
                                    "elements": [
                                        {"text_run": {"content": "Ship driver "}},
                                        {"mention_user": {"name": "Alice"}},
                                    ],
                                },
                            },
                            {
                                "block_type": 17,
                                "todo": {
                                    "style": {"done": True},
                                    "elements": [
                                        {"text_run": {"content": "Write RFC"}}
                                    ],
                                },
                            },
                            {
                                "block_type": 14,
                                "code": {
                                    "elements": [{"text_run": {"content": "pytest -q"}}]
                                },
                            },
                        ],
                    },
                },
            )
        if path.endswith("/wiki/v2/spaces/get_node"):
            tok = request.url.params.get("token")
            if tok == "WikiDoc111":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "node": {
                                "obj_type": "docx",
                                "obj_token": "DocTok12345",
                                "title": "Wiki Q2",
                            }
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "node": {
                            "obj_type": "bitable",
                            "obj_token": "AppBase777",
                            "title": "Wiki Tasks Table",
                        }
                    },
                },
            )
        if path.endswith("/bitable/v1/apps/AppBase777/tables"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"items": [{"table_id": "tbl111", "name": "Sprint Tasks"}]},
                },
            )
        if path.endswith("/bitable/v1/apps/AppBase777/tables/tbl111/records"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "has_more": False,
                        "items": [
                            {
                                "record_id": "rec1",
                                "fields": {
                                    "Task": [{"text": "Driver v2"}],
                                    "Owner": [{"name": "张三"}],
                                    "Status": "In Progress",
                                    "Due": 1767225600000,
                                },
                            }
                        ],
                    },
                },
            )
        if path.endswith("/bot/v2/hook/test-hook"):
            return httpx.Response(200, json={"code": 0, "StatusCode": 0})
        if path.endswith("/im/v1/messages"):
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})
        raise AssertionError(
            f"unexpected Feishu request: {request.method} {request.url}"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = FeishuClient(secrets, client=hc)
        chk = await client.check_connection()
        assert chk["ok"] is True

        # Fetch Docx
        docx_ref = parse_feishu_url("https://myorg.feishu.cn/docx/DocTok12345")
        assert docx_ref is not None
        doc = await client.fetch_doc(docx_ref)
        assert doc.title == "Q2 Planning"
        assert doc.revision == "42"
        assert "# Mainline A" in doc.markdown
        assert "- [ ] Ship driver @Alice" in doc.markdown
        assert "- [x] Write RFC" in doc.markdown
        assert "```" in doc.markdown and "pytest -q" in doc.markdown

        # Fetch Wiki -> Docx
        wiki_doc_ref = parse_feishu_url("https://myorg.feishu.cn/wiki/WikiDoc111")
        assert wiki_doc_ref is not None
        wdoc = await client.fetch_doc(wiki_doc_ref)
        assert wdoc.title == "Q2 Planning"
        assert "# Mainline A" in wdoc.markdown

        # Fetch Wiki -> Bitable
        wiki_bt_ref = parse_feishu_url("https://myorg.feishu.cn/wiki/WikiBt222")
        assert wiki_bt_ref is not None
        bdoc = await client.fetch_doc(wiki_bt_ref)
        assert bdoc.title == "Wiki Tasks Table"
        assert len(bdoc.records) == 1
        assert bdoc.records[0]["Task"] == "Driver v2"
        assert bdoc.records[0]["Owner"] == "张三"
        assert "Sprint Tasks" in bdoc.markdown

        # Token was fetched ONCE and cached for all requests
        assert token_calls == 1

        # Send card via webhook and via IM chat_id
        card = {"header": {"title": {"tag": "plain_text", "content": "Hello"}}}
        assert await client.send_card(card) is True
        assert await client.send_card(card, chat_id="oc_123") is True
        assert any(p.endswith("/bot/v2/hook/test-hook") for _, p in calls)
        assert any(p.endswith("/im/v1/messages") for _, p in calls)


def test_reconcile_roadmap_and_stage_goals() -> None:
    roadmap = MainlineRoadmap(
        mainlines=[
            Mainline(
                id="hw",
                title="Real Hardware",
                priority="P0",
                color="blue",
                owner="maria",
                linked_categories=["hardware"],
                deliverables=[
                    MainlineDeliverable(
                        id="d_gap",
                        title="Unstarted sensor",
                        critical_path=True,
                        doc_status="in progress",
                    ),
                    MainlineDeliverable(
                        id="d_planned",
                        title="Planned spec",
                        linked_issues=[50],
                    ),
                    MainlineDeliverable(
                        id="d_review",
                        title="Arm driver",
                        critical_path=True,
                        linked_prs=[10],
                    ),
                    MainlineDeliverable(
                        id="d_blocked",
                        title="Gripper controller",
                        linked_prs=[11],
                    ),
                    MainlineDeliverable(
                        id="d_done",
                        title="Base calibration",
                        doc_status="in progress",
                        linked_prs=[12],
                    ),
                ],
            )
        ]
    )
    pr10 = _pr(10, "feat: arm driver")
    pr11 = _pr(11, "feat: gripper", failing=True)
    pr12 = _pr(12, "feat: calibration", state="MERGED")
    pr99 = _pr(99, "chore: typo fix")
    iss50 = _issue(50, "RFC: planned spec")

    rec = reconcile_roadmap(
        roadmap,
        open_prs=[pr10, pr11, pr99],
        all_prs=[pr10, pr11, pr12, pr99],
        open_issues=[iss50],
        alignments={
            10: PrMainlineMatch(
                repo=REPO,
                number=10,
                mainline_id="hw",
                deliverable_id="d_review",
                alignment="critical_path",
            ),
            11: PrMainlineMatch(
                repo=REPO,
                number=11,
                mainline_id="hw",
                deliverable_id="d_blocked",
                alignment="on_track",
            ),
        },
        needs_review_nums={10, 99},
        failing_ci_nums={11},
    )

    assert rec.deliverable_progress["d_gap"].stage == "gap"
    assert rec.deliverable_progress["d_gap"].drift is not None
    assert rec.deliverable_progress["d_planned"].stage == "planned"
    assert rec.deliverable_progress["d_review"].stage == "in_review"
    assert rec.deliverable_progress["d_blocked"].stage == "blocked"
    assert rec.deliverable_progress["d_done"].stage == "done"
    assert rec.deliverable_progress["d_done"].drift is not None

    assert rec.focus_ratio.critical_path == 1
    assert rec.focus_ratio.on_track == 1
    assert rec.focus_ratio.off_track == 1
    assert rec.focus_ratio.total_open == 3

    goals = mainlines_to_stage_goals(roadmap)
    assert len(goals) == 1
    assert goals[0].id == "mainline:hw"
    assert goals[0].boost == 4.0
    assert "Real Hardware" in goals[0].keywords


def test_reconcile_roadmap_prioritizes_review_before_ci_blocked() -> None:
    roadmap = MainlineRoadmap(
        mainlines=[
            Mainline(
                id="hw",
                title="Real Hardware",
                priority="P0",
                deliverables=[
                    MainlineDeliverable(
                        id="d_unreviewed_ci",
                        title="Unreviewed with failing lint",
                        linked_prs=[20],
                    ),
                    MainlineDeliverable(
                        id="d_unreviewed_conflict",
                        title="Unreviewed with merge conflict",
                        linked_prs=[21],
                    ),
                    MainlineDeliverable(
                        id="d_mixed_reviewed",
                        title="Multi-PR deliverable with one healthy PR",
                        linked_prs=[22, 23],
                    ),
                    MainlineDeliverable(
                        id="d_all_blocked",
                        title="All reviewed PRs blocked",
                        linked_prs=[24, 25],
                    ),
                ],
            )
        ]
    )
    pr20 = _pr(20, "feat: new arm", failing=True)
    pr21 = _pr(21, "feat: conflicting pr").model_copy(
        update={"mergeable": Mergeable.CONFLICTING}
    )
    pr22 = _pr(22, "feat: healthy reviewed pr")
    pr23 = _pr(23, "feat: failing reviewed pr", failing=True)
    pr24 = _pr(24, "feat: blocked ci pr", failing=True)
    pr25 = _pr(25, "feat: blocked conflict pr").model_copy(
        update={"mergeable": Mergeable.CONFLICTING}
    )

    rec = reconcile_roadmap(
        roadmap,
        open_prs=[pr20, pr21, pr22, pr23, pr24, pr25],
        all_prs=[pr20, pr21, pr22, pr23, pr24, pr25],
        needs_review_nums={20, 21},
        failing_ci_nums={20, 23, 24},
    )

    # Unreviewed PRs always stay in_review, never blocked
    assert rec.deliverable_progress["d_unreviewed_ci"].stage == "in_review"
    assert rec.deliverable_progress["d_unreviewed_ci"].failing_prs == [20]
    assert rec.deliverable_progress["d_unreviewed_conflict"].stage == "in_review"
    assert rec.deliverable_progress["d_unreviewed_conflict"].failing_prs == []

    # Reviewed multi-PR deliverable with at least one healthy PR stays in_progress
    assert rec.deliverable_progress["d_mixed_reviewed"].stage == "in_progress"
    assert rec.deliverable_progress["d_mixed_reviewed"].failing_prs == [23]

    # Only when reviewed and all non-draft open PRs are blocked does stage become blocked
    assert rec.deliverable_progress["d_all_blocked"].stage == "blocked"
    assert rec.deliverable_progress["d_all_blocked"].failing_prs == [24]


@pytest.mark.asyncio
async def test_mainline_playbook_scan_and_web_api(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)

        pr1 = _pr(101, "feat: arm driver v2", paths=["drivers/arm.py"])
        h.forge.prs[(REPO, 101)] = pr1
        await h.store.save_snapshot(pr1)

        tracking = _issue(
            500,
            "[Call for Contribution] Q2 Task List",
            body="## Real Hardware\n- [ ] Existing task\n",
            labels=["tracking"],
        )
        h.forge.issues[(REPO, 500)] = tracking
        await h.store.save_issue_snapshot(tracking)

        # 1. Without roadmap/mainlines.yaml, MainlineScan and PR_OPENED make ZERO agent runs
        await h.emit(
            Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "review_scan"})
        )
        await h.emit(
            Event(kind=EventKind.PR_OPENED, repo=REPO, number=101, sha=pr1.head_sha)
        )
        assert not any(t.kind == TaskKind.MAINLINE_PLAN for t in h.runner.tasks)

        # 2. Seed FakeFeishu doc and register deterministic agent responder
        doc_url = "https://myorg.feishu.cn/docx/DocTok12345"
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True
        h.feishu.docs["DocTok12345"] = FeishuFetchedDoc(
            source_id="q2_roadmap",
            title="Q2 Roadmap",
            kind="docx",
            revision="rev-1",
            markdown="# Real Hardware\n- Arm driver v2\n- Vision pipeline\n",
        )

        def responder(task):
            if task.kind != TaskKind.MAINLINE_PLAN:
                return AgentResult(runtime="fake", ok=True, structured={})
            if (
                "Align" in task.prompt
                or "align" in task.prompt.lower()
                and "roadmap" in task.prompt.lower()
                and "BatchAlign" in str(task.output_schema)
            ):
                return AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "items": [
                            {
                                "number": 101,
                                "mainline_id": "real_hardware",
                                "deliverable_id": "arm_driver_v2",
                                "alignment": "critical_path",
                                "rationale": "Implements arm driver v2",
                            }
                        ]
                    },
                )
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "change_summary": ["Mapped 2 deliverables"],
                    "notes": "Extracted Real Hardware mainline",
                    "mainlines": [
                        {
                            "id": "real_hardware",
                            "title": "Real Hardware",
                            "objective": "Ship real robot support",
                            "priority": "P0",
                            "status": "active",
                            "color": "blue",
                            "owner_name": "maria",
                            "milestone": "v0.2",
                            "deliverables": [
                                {
                                    "id": "arm_driver_v2",
                                    "title": "Arm driver v2",
                                    "critical_path": True,
                                    "linked_prs": [101],
                                },
                                {
                                    "id": "vision_pipeline",
                                    "title": "Vision pipeline",
                                    "description": "Add stereo camera calibration",
                                    "critical_path": True,
                                },
                            ],
                        }
                    ],
                },
            )

        h.runner.on(TaskKind.MAINLINE_PLAN, responder)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            # Add Feishu source & sync immediately
            add = await c.post(
                f"/api/repos/{REPO}/mainlines/sources",
                json={
                    "title": "Q2 Roadmap",
                    "url": doc_url,
                    "role": "roadmap",
                    "sync_now": True,
                },
            )
            assert add.status_code == 200, add.text
            assert add.json()["applied"] is True
            await h.settle()

            # Draft is ready -> apply it via ConfigGate
            view = await c.get(f"/api/repos/{REPO}/mainlines")
            assert view.status_code == 200, view.text
            vdata = view.json()
            assert vdata["draft"] is not None
            assert vdata["draft"]["roadmap"]["mainlines"][0]["id"] == "real_hardware"

            applied = await c.post(f"/api/repos/{REPO}/mainlines/draft/apply")
            assert applied.status_code == 200, applied.text
            assert applied.json()["applied"] is True

            # Pin a manual deliverable and re-sync: pinned item must be preserved
            saved_rm = applied.json()["roadmap"]
            saved_rm["mainlines"][0]["deliverables"].append(
                {
                    "id": "manual_pinned",
                    "title": "Manual safety interlock",
                    "pinned": True,
                }
            )
            put_res = await c.put(
                f"/api/repos/{REPO}/mainlines",
                json={
                    "sources": saved_rm["sources"],
                    "mainlines": saved_rm["mainlines"],
                    "notes": "Keep pinned",
                },
            )
            assert put_res.status_code == 200, put_res.text

            resync = await c.post(
                f"/api/repos/{REPO}/mainlines/sync", json={"mode": "sync"}
            )
            assert resync.status_code == 200
            await h.settle()
            view2 = (await c.get(f"/api/repos/{REPO}/mainlines")).json()
            assert view2["draft"] is not None
            draft_deliv_ids = [
                d["id"]
                for d in view2["draft"]["roadmap"]["mainlines"][0]["deliverables"]
            ]
            assert "manual_pinned" in draft_deliv_ids

            # Manual PR override & verify in GET /api/prs, then reset
            ov = await c.put(
                f"/api/prs/{REPO}/101/mainline",
                json={
                    "mainline_id": "real_hardware",
                    "deliverable_id": "arm_driver_v2",
                    "alignment": "critical_path",
                },
            )
            assert ov.status_code == 200, ov.text
            assert ov.json()["mainline"]["alignment"] == "critical_path"
            assert ov.json()["mainline"]["overridden"] is True

            prs_res = await c.get(f"/api/prs?repo={REPO}")
            assert prs_res.status_code == 200
            row101 = next(r for r in prs_res.json() if r["number"] == 101)
            assert row101["mainline"]["mainline_id"] == "real_hardware"

            rst = await c.put(f"/api/prs/{REPO}/101/mainline", json={"reset": True})
            assert rst.status_code == 200
            assert rst.json()["mainline"]["overridden"] is False

            # Stage Gap -> Tracking Issue proposal
            gap_res = await c.post(
                f"/api/repos/{REPO}/mainlines/gaps/vision_pipeline/to-tracking",
                json={"issue_number": 500},
            )
            assert gap_res.status_code == 200, gap_res.text
            assert gap_res.json()["issue_number"] == 500
            assert gap_res.json()["action_id"]
    finally:
        await h.close()


def test_classify_feishu_error_hints() -> None:
    assert (
        classify_feishu_error("Feishu auth failed (code 10014): invalid secret")
        == "auth"
    )
    assert (
        classify_feishu_error("Feishu API failed (code 99991672): missing scope")
        == "app_scope"
    )
    assert (
        classify_feishu_error(
            "Feishu API /docx/v1/documents/x failed (code 1770032): forbidden"
        )
        == "doc_collaborator"
    )
    assert classify_feishu_error("403 permission denied") == "doc_collaborator"
    assert (
        classify_feishu_error("Feishu API failed (code 1770002): not found")
        == "not_found"
    )
    assert classify_feishu_error("connection reset by peer") == "other"


@pytest.mark.asyncio
async def test_feishu_source_probe_and_roles(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True
        doc_url = "https://org.feishu.cn/docx/ProbeDoc12345"
        h.feishu.docs["ProbeDoc12345"] = FeishuFetchedDoc(
            source_id="probe",
            title="Q3 Hardware Plan",
            kind="docx",
            revision="1",
            markdown="# Q3 Hardware Plan\n- Ship driver v3",
            fetched_at=datetime.now(UTC),
        )

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            # Valid readable document probe
            ok = await c.post(
                f"/api/repos/{REPO}/mainlines/sources/probe",
                json={"url": doc_url},
            )
            assert ok.status_code == 200, ok.text
            body = ok.json()
            assert body["ok"] is True
            assert body["title"] == "Q3 Hardware Plan"
            assert body["kind"] == "docx"
            assert body["chars"] > 10

            # Invalid URL probe returns structured hint_code
            bad_url = await c.post(
                f"/api/repos/{REPO}/mainlines/sources/probe",
                json={"url": "https://example.com/not-feishu"},
            )
            assert bad_url.status_code == 200
            assert bad_url.json()["ok"] is False
            assert bad_url.json()["hint_code"] == "invalid_url"

            # Unconfigured app returns auth hint_code
            h.feishu.app_configured = False
            no_auth = await c.post(
                f"/api/repos/{REPO}/mainlines/sources/probe",
                json={"url": doc_url},
            )
            assert no_auth.status_code == 200
            assert no_auth.json()["ok"] is False
            assert no_auth.json()["hint_code"] == "auth"
            h.feishu.app_configured = True

            # 403 / 1770032 permission error classifies as doc_collaborator
            orig_fetch = h.feishu.fetch_doc

            async def _deny(ref: Any, *, source_id: str = "") -> FeishuFetchedDoc:
                raise RuntimeError("Feishu API failed (code 1770032): forbidden")

            h.feishu.fetch_doc = _deny  # type: ignore[method-assign]
            denied = await c.post(
                f"/api/repos/{REPO}/mainlines/sources/probe",
                json={"url": doc_url},
            )
            h.feishu.fetch_doc = orig_fetch  # type: ignore[method-assign]
            assert denied.status_code == 200
            assert denied.json()["ok"] is False
            assert denied.json()["hint_code"] == "doc_collaborator"

            # UI dropdown roles ("bitable" and "spec") are accepted
            for role, url in (
                ("bitable", "https://org.feishu.cn/base/BaseApp123456"),
                ("spec", "https://org.feishu.cn/wiki/WikiSpec12345"),
            ):
                add = await c.post(
                    f"/api/repos/{REPO}/mainlines/sources",
                    json={
                        "title": f"Test {role}",
                        "url": url,
                        "role": role,
                        "sync_now": False,
                    },
                )
                assert add.status_code == 200, add.text
                assert add.json()["source"]["role"] == role
    finally:
        await h.close()


def test_feishu_sheets_url_signals_and_am_sync_skip() -> None:
    ref = parse_feishu_url("https://team.feishu.cn/sheets/ShtTok123456?sheet=abc123")
    assert ref is not None
    assert ref.kind == "sheet"
    assert ref.token == "ShtTok123456"
    assert ref.table_id == "abc123"

    assert infer_feishu_signals("v0.3 Version Plan", "plan") == ["plan"]
    assert infer_feishu_signals("当前任务 Scrum 进展", "scrum") == ["scrum"]
    assert infer_feishu_signals("PR 分配表", "assignment") == ["assignment"]
    assert infer_feishu_signals("v0.3 Plan + Scrum 进展 + PR 分配", "roadmap") == [
        "plan",
        "scrum",
        "assignment",
    ]

    # Reading Docx must stop before our managed [AM-SYNC] feedback block
    md = docx_blocks_to_markdown(
        [
            {
                "block_type": 3,
                "heading1": {"elements": [{"text_run": {"content": "Human Plan"}}]},
            },
            {
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": "Keep this"}}]},
            },
            {
                "block_type": 4,
                "heading2": {
                    "elements": [
                        {
                            "text_run": {
                                "content": "🤖 Auto-Maintainer 实时进展同步 [AM-SYNC]"
                            }
                        }
                    ]
                },
            },
            {
                "block_type": 15,
                "quote": {"elements": [{"text_run": {"content": "Generated tail"}}]},
            },
        ]
    )
    assert "Human Plan" in md and "Keep this" in md
    assert "Generated tail" not in md


@pytest.mark.asyncio
async def test_feishu_client_sheets_writeback_and_user_dm() -> None:
    secrets = FakeSecrets({FEISHU_APP_ID: "cli_test", FEISHU_APP_SECRET: "sec_test"})
    requests: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((request.method, path, dict(request.url.params)))
        if path.endswith("/auth/v3/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tok_1", "expire": 7200}
            )
        if path.endswith("/sheets/v3/spreadsheets/ShtTok123456"):
            return httpx.Response(
                200, json={"code": 0, "data": {"spreadsheet": {"title": "PR 分配表"}}}
            )
        if path.endswith("/sheets/v3/spreadsheets/ShtTok123456/sheets/query"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "sheets": [
                            {"sheet_id": "s1", "title": "主表"},
                            {"sheet_id": "s_sync", "title": "AM实时同步"},
                        ]
                    },
                },
            )
        if path.endswith("/sheets/v2/spreadsheets/ShtTok123456/values/s1"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "valueRange": {
                            "values": [
                                ["PR", "Reviewer"],
                                ["#101", "maria"],
                            ]
                        }
                    },
                },
            )
        if path.endswith("/sheets/v2/spreadsheets/ShtTok123456/values"):
            return httpx.Response(200, json={"code": 0, "data": {"updatedRows": 2}})
        if path.endswith("/docx/v1/documents/DocWb123456/blocks/DocWb123456/children"):
            if request.method == "GET":
                return httpx.Response(200, json={"code": 0, "data": {"items": []}})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "children": [
                            {"block_id": "blk_h2"},
                            {"block_id": "blk_body"},
                        ]
                    },
                },
            )
        if path.endswith("/docx/v1/documents/DocWb123456/blocks/blk_body"):
            return httpx.Response(
                200, json={"code": 0, "data": {"block": {"block_id": "blk_body"}}}
            )
        if path.endswith("/im/v1/messages"):
            return httpx.Response(
                200, json={"code": 0, "data": {"message_id": "om_dm"}}
            )
        raise AssertionError(
            f"unexpected Feishu request: {request.method} {request.url}"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = FeishuClient(secrets, client=hc)

        # Read Feishu Sheet (skips AM实时同步 tab)
        sref = parse_feishu_url("https://team.feishu.cn/sheets/ShtTok123456")
        assert sref is not None
        sdoc = await client.fetch_doc(sref)
        assert sdoc.title == "PR 分配表"
        assert len(sdoc.records) == 1
        assert sdoc.records[0]["Reviewer"] == "maria"

        # Write back to Sheet tab AM实时同步
        wb_sheet = await client.write_doc_feedback(
            sref,
            title="PR 分配",
            markdown="summary",
            rows=[
                {
                    "模块": "真机",
                    "任务/PR": "#101",
                    "负责人/审阅人": "@maria",
                    "文档状态": "-",
                    "GitHub实况": "评审中",
                    "联动建议": "",
                    "更新时间": "2026-12-09",
                }
            ],
        )
        assert wb_sheet["ok"] is True
        assert wb_sheet["sync_block_id"] == "s_sync"

        # Write back to Docx: 1st call creates [AM-SYNC] + body block, 2nd call PATCHes in place
        dref = parse_feishu_url("https://team.feishu.cn/docx/DocWb123456")
        assert dref is not None
        wb1 = await client.write_doc_feedback(
            dref, title="Scrum", markdown="v1 progress", rows=[]
        )
        assert wb1["sync_block_id"] == "blk_body"
        wb2 = await client.write_doc_feedback(
            dref,
            title="Scrum",
            markdown="v2 progress",
            rows=[],
            sync_block_id=wb1["sync_block_id"],
        )
        assert wb2["ok"] is True
        assert any(
            m == "PATCH" and p.endswith("/blocks/blk_body") for m, p, _ in requests
        )

        # Direct user DM by email & open_id
        assert await client.send_user_card("maria@example.com", {"header": {}}) is True
        assert await client.send_user_card("ou_12345", {"header": {}}) is True
        dm_types = [
            params.get("receive_id_type")
            for _, p, params in requests
            if p.endswith("/im/v1/messages")
        ]
        assert dm_types == ["email", "open_id"]


@pytest.mark.asyncio
async def test_feishu_two_way_feedback_api_and_assign_dm(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True
        pr1 = _pr(201, "feat: force control driver", paths=["drivers/force.py"])
        h.forge.prs[(REPO, 201)] = pr1
        await h.store.save_snapshot(pr1)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            # Configure member Feishu email contact
            prof = await c.put(
                f"/api/repos/{REPO}/dispatch/members/maria",
                json={
                    "weekly_review_cap": 6,
                    "weekly_owner_cap": 4,
                    "focus_areas": ["drivers"],
                    "feishu_open_id": "maria@example.com",
                },
            )
            assert prof.status_code == 200, prof.text

            # Add Feishu PR Assignment sheet with write_back=True
            add = await c.post(
                f"/api/repos/{REPO}/mainlines/sources",
                json={
                    "title": "PR 分配表",
                    "url": "https://org.feishu.cn/sheets/AssignSht123",
                    "role": "assignment",
                    "signals": ["assignment"],
                    "write_back": True,
                    "sync_now": False,
                },
            )
            assert add.status_code == 200, add.text
            src_id = add.json()["source"]["id"]

            # PATCH signals & write_back
            patch = await c.patch(
                f"/api/repos/{REPO}/mainlines/sources/{src_id}",
                json={"signals": ["scrum", "assignment"], "write_back": True},
            )
            assert patch.status_code == 200, patch.text

            # Assign PR #201 to maria with notify_feishu=True -> sends direct DM + refreshes assignment doc
            asgn = await c.post(
                f"/api/repos/{REPO}/dispatch/assign",
                json={
                    "items": [
                        {
                            "kind": "pr",
                            "number": 201,
                            "login": "maria",
                            "role": "reviewer",
                        }
                    ],
                    "notify_feishu": True,
                },
            )
            assert asgn.status_code == 200, asgn.text
            assert asgn.json()["feishu_sent"] == 1
            assert asgn.json()["docs_refreshed"] == 1
            assert any(
                dest == "maria@example.com" for dest, _ in h.feishu.sent_user_cards
            )
            assert "AssignSht123" in h.feishu.doc_writebacks

            # Trigger explicit Feishu feedback endpoint (doc write-back + personal progress DM)
            fb = await c.post(
                f"/api/repos/{REPO}/mainlines/feishu-feedback",
                json={"write_docs": True, "notify_users": True, "notify_group": False},
            )
            assert fb.status_code == 200, fb.text
            fdata = fb.json()
            assert len(fdata["docs_updated"]) == 1
            assert "maria" in fdata["users_notified"]
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_set_multiple_secrets_and_feishu_settings_filter(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = REPO
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            for name, val in (
                ("OPENAI_API_KEY", "sk-dummy-12345"),
                (FEISHU_APP_ID, "cli_dummy_app"),
                (FEISHU_APP_SECRET, "sec_dummy_secret"),
                (
                    FEISHU_WEBHOOK_URL,
                    "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                ),
                (FEISHU_VERIFICATION_TOKEN, "tok_dummy_verify"),
            ):
                r = await c.put(f"/api/settings/secrets/{name}", json={"value": val})
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["name"] == name
                assert body["configured"] is True

            # GET /api/settings/feishu must return only the Feishu secrets in order
            fs = await c.get("/api/settings/feishu")
            assert fs.status_code == 200, fs.text
            names = [s["name"] for s in fs.json()["secrets"]]
            assert names == list(FEISHU_SECRETS)
            assert all(s["configured"] is True for s in fs.json()["secrets"])
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_client_download_message_resource_and_image_fallback() -> None:
    secrets = FakeSecrets()
    await secrets.set(FEISHU_APP_ID, "cli_test_app", "maria")
    await secrets.set(FEISHU_APP_SECRET, "sec_test_secret", "maria")

    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIFfake_jpeg"
    webp_bytes = b"RIFF\x10\x00\x00\x00WEBPfake_webp"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/auth/v3/tenant_access_token/internal"):
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-media-tok", "expire": 7200},
            )
        if path.endswith("/im/v1/messages/om_fwd/resources/img_jpeg"):
            return httpx.Response(
                200,
                content=jpeg_bytes,
                headers={"content-type": "application/octet-stream"},
            )
        if path.endswith("/im/v1/messages/om_child/resources/img_json_200"):
            return httpx.Response(
                200,
                json={"code": 234003, "msg": "File not in msg"},
            )
        if path.endswith("/im/v1/messages/om_child/resources/img_blocked"):
            return httpx.Response(
                400,
                json={"code": 234043, "msg": "sub-message resource unsupported"},
            )
        if path.endswith("/im/v1/images/img_app_webp"):
            return httpx.Response(
                200,
                content=webp_bytes,
                headers={"content-type": "application/octet-stream"},
            )
        return httpx.Response(404, json={"code": 404, "msg": "not found"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = FeishuClient(secrets, client=http)
    try:
        # Sniffs JPEG MIME even when Feishu serves application/octet-stream
        got = await client.download_message_resource(
            "om_fwd", "img_jpeg", resource_type="image"
        )
        assert got == (jpeg_bytes, "image/jpeg")

        # Enforces max_bytes cap
        assert (
            await client.download_message_resource(
                "om_fwd", "img_jpeg", resource_type="image", max_bytes=4
            )
            is None
        )

        # Rejects HTTP 200 JSON error body instead of saving it as an image
        assert (
            await client.download_message_resource(
                "om_child", "img_json_200", resource_type="image"
            )
            is None
        )

        # Rejects HTTP 400 error body cleanly
        assert (
            await client.download_message_resource(
                "om_child", "img_blocked", resource_type="image"
            )
            is None
        )

        # App image endpoint fallback downloads and sniffs WebP
        got_img = await client.download_image("img_app_webp")
        assert got_img == (webp_bytes, "image/webp")
        assert await client.download_image("img_missing") is None
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_mainline_auto_scan_skips_unchanged_docs_and_identical_roadmap(
    tmp_path: Path,
) -> None:
    """Hourly auto-scan must NOT keep recreating pending mainline drafts when Feishu
    docs have not changed, or when minor doc edits produce no structural roadmap diff."""
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True
        doc_url = "https://org.feishu.cn/docx/DocDedup123"
        h.feishu.docs["DocDedup123"] = FeishuFetchedDoc(
            source_id="src_q2",
            title="Q2 Plan",
            kind="docx",
            revision="1",
            markdown="# Real Hardware\n- Arm driver v2",
        )

        llm_calls = 0
        extra_deliverable = False

        def responder(task: Any) -> AgentResult:
            nonlocal llm_calls
            if "BatchAlign" in str(task.output_schema):
                return AgentResult(runtime="fake", ok=True, structured={"items": []})
            llm_calls += 1
            deliverables = [
                {
                    "id": "arm_driver_v2",
                    "title": "Arm driver v2",
                    "critical_path": True,
                }
            ]
            if extra_deliverable:
                deliverables.append(
                    {
                        "id": "hand_driver_v3",
                        "title": "Hand driver v3",
                        "critical_path": False,
                    }
                )
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "change_summary": ["Synced plan"],
                    "mainlines": [
                        {
                            "id": "real_hardware",
                            "title": "Real Hardware",
                            "objective": "Ship real robot support",
                            "priority": "P0",
                            "status": "active",
                            "color": "blue",
                            "deliverables": deliverables,
                        }
                    ],
                },
            )

        h.runner.on(TaskKind.MAINLINE_PLAN, responder)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            add = await c.post(
                f"/api/repos/{REPO}/mainlines/sources",
                json={
                    "title": "Q2 Plan",
                    "url": doc_url,
                    "role": "roadmap",
                    "sync_now": True,
                },
            )
            assert add.status_code == 200
            await h.settle()
            assert llm_calls == 1

            # Confirm and apply the initial draft
            apply_res = await c.post(f"/api/repos/{REPO}/mainlines/draft/apply")
            assert apply_res.status_code == 200
            assert apply_res.json()["applied"] is True
            assert (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"] is None

            # 1. Auto-scan runs again with UNCHANGED Feishu doc -> 0 LLM calls, NO draft!
            await h.emit(
                Event(
                    kind=EventKind.MAINLINE_SYNC,
                    repo=REPO,
                    payload={"mode": "sync"},
                    source="scan",
                )
            )
            assert llm_calls == 1
            assert (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"] is None

            # 2. Minor doc edit (e.g. comment/typo) with identical roadmap -> NO draft!
            h.feishu.docs["DocDedup123"] = FeishuFetchedDoc(
                source_id="src_q2",
                title="Q2 Plan",
                kind="docx",
                revision="2",
                markdown="# Real Hardware\n- Arm driver v2\n\n(minor note)",
            )
            await h.emit(
                Event(
                    kind=EventKind.MAINLINE_SYNC,
                    repo=REPO,
                    payload={"mode": "sync"},
                    source="scan",
                )
            )
            assert llm_calls == 2
            assert (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"] is None

            # 3. Substantive doc edit adding a new deliverable -> DOES create a draft!
            extra_deliverable = True
            h.feishu.docs["DocDedup123"] = FeishuFetchedDoc(
                source_id="src_q2",
                title="Q2 Plan",
                kind="docx",
                revision="3",
                markdown="# Real Hardware\n- Arm driver v2\n- Hand driver v3",
            )
            await h.emit(
                Event(
                    kind=EventKind.MAINLINE_SYNC,
                    repo=REPO,
                    payload={"mode": "sync"},
                    source="scan",
                )
            )
            assert llm_calls == 3
            draft = (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"]
            assert draft is not None
            assert len(draft["roadmap"]["mainlines"][0]["deliverables"]) == 2

            # 4. Discarding the draft locks in its digest; a subsequent scan with
            #    unchanged content (or only [AM-SYNC] write-back timestamp churn)
            #    spawns ZERO mainline_sync jobs and creates NO new draft!
            disc = await c.delete(f"/api/repos/{REPO}/mainlines/draft")
            assert disc.status_code == 200
            assert (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"] is None

            h.feishu.docs["DocDedup123"] = FeishuFetchedDoc(
                source_id="src_q2",
                title="Q2 Plan",
                kind="docx",
                revision="4",
                markdown=(
                    "# Real Hardware\n- Arm driver v2\n- Hand driver v3\n\n"
                    "## [AM-SYNC] 实时进展\n更新时间: 2026-12-10 08:00:00 UTC"
                ),
            )
            from auto_maintainer.playbooks.mainline_sync import (
                LAST_SYNC_STATE,
                SYNC_INTERVAL,
            )

            # Pretend SYNC_INTERVAL elapsed so MainlineScan checks Feishu docs
            old_ts = (h.clock.now() - SYNC_INTERVAL - timedelta(minutes=5)).isoformat()
            await h.store.set_state(LAST_SYNC_STATE.format(repo=REPO), old_ts)
            sync_jobs_before = len(
                await h.store.list_jobs(repo=REPO, playbooks=["mainline_sync"])
            )
            await h.emit(
                Event(
                    kind=EventKind.SCHEDULE_TICK,
                    repo=REPO,
                    payload={"name": "review_scan"},
                    source="schedule",
                )
            )
            sync_jobs_after = len(
                await h.store.list_jobs(repo=REPO, playbooks=["mainline_sync"])
            )
            assert sync_jobs_after == sync_jobs_before
            assert llm_calls == 3
            assert (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"] is None

            # 5. Adding a Scrum-only source and editing ONLY the Scrum doc must NOT
            #    create a mainline planning draft when the Plan doc is unchanged!
            scrum_url = "https://org.feishu.cn/docx/DocScrum456"
            h.feishu.docs["DocScrum456"] = FeishuFetchedDoc(
                source_id="src_scrum",
                title="Daily Scrum",
                kind="docx",
                revision="1",
                markdown="## Daily standup\n- Alice working on PR #10",
            )
            add_scrum = await c.post(
                f"/api/repos/{REPO}/mainlines/sources",
                json={
                    "title": "Daily Scrum",
                    "url": scrum_url,
                    "role": "scrum",
                    "signals": ["scrum"],
                    "sync_now": False,
                },
            )
            assert add_scrum.status_code == 200
            await h.emit(
                Event(
                    kind=EventKind.MAINLINE_SYNC,
                    repo=REPO,
                    payload={"mode": "sync"},
                    source="scan",
                )
            )
            assert (await c.get(f"/api/repos/{REPO}/mainlines")).json()["draft"] is None
    finally:
        await h.close()
