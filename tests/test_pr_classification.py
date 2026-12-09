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

"""PR classification: taxonomy discovery, batch & incremental classification, task topics,
overlap detection, human overrides, stage-goal integration, and web API."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.memory import repo_dir
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.pr_taxonomy import (
    PrCategoryDef,
    PrClassification,
    PrTaxonomy,
    detect_path_overlap,
    dump_taxonomy_yaml,
    extract_deterministic_signals,
    heuristic_classify,
    needs_reclassification,
    parse_taxonomy_yaml,
    summarize_paths,
)
from auto_maintainer.domain.scoring import Evaluation, StageGoal
from auto_maintainer.domain.snapshot import IssueSnapshot, LinkedPr, PrFile, PrSnapshot
from auto_maintainer.playbooks.classify import load_corrections, resolve_taxonomy
from auto_maintainer.profiles.knowledge import dump_stage_goals
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


def _pr(
    number: int,
    title: str,
    *,
    body: str = "",
    author: str = "alice",
    base_ref: str = "main",
    head_ref: str | None = None,
    labels: list[str] | None = None,
    paths: list[str] | None = None,
    sha: str | None = None,
) -> PrSnapshot:
    return PrSnapshot(
        repo=REPO,
        number=number,
        title=title,
        body=body,
        author=author,
        base_ref=base_ref,
        head_ref=head_ref or f"feat/pr-{number}",
        head_sha=sha or f"{number:040x}",
        url=f"https://github.com/{REPO}/pull/{number}",
        labels=labels or [],
        files=[PrFile(path=p, additions=40, deletions=5) for p in (paths or [])],
        additions=40 * len(paths or []),
        deletions=5 * len(paths or []),
        created_at=datetime(2026, 12, 1, 10, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 10, tzinfo=UTC),
    )


def _sample_taxonomy() -> PrTaxonomy:
    return PrTaxonomy(
        categories=[
            PrCategoryDef(
                id="hardware",
                label="New Hardware",
                description="Adding a new physical hardware target or driver.",
                paths=["drivers/hw/**"],
                keywords=["robot", "arm", "hardware"],
                color="blue",
                default_reviewers=["hw_lead"],
                github_label="area/hardware",
            ),
            PrCategoryDef(
                id="simulator",
                label="New Simulator",
                description="Integrating a new simulation environment or benchmark.",
                paths=["envs/sim/**"],
                keywords=["simulator", "libero", "benchmark"],
                color="green",
                default_reviewers=["sim_lead"],
            ),
            PrCategoryDef(
                id="bugfix",
                label="Bug Fix",
                description="Fixing crashes or incorrect behavior in existing modules.",
                keywords=["fix", "crash", "bug"],
                color="rose",
            ),
        ],
        fallback_id="other",
        fallback_label="Other",
        grouping_notes="Prefer primary intent: new integrations go to their subsystem.",
    )


@contextlib.asynccontextmanager
async def _client(app, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


def test_taxonomy_yaml_roundtrip_and_heuristic() -> None:
    tax = _sample_taxonomy()
    raw = dump_taxonomy_yaml(tax)
    loaded = parse_taxonomy_yaml(raw)
    assert loaded is not None
    assert [c.id for c in loaded.categories] == ["hardware", "simulator", "bugfix"]
    assert loaded.label_for("hardware") == "New Hardware"
    assert loaded.label_for("other") == "Other"

    pr = _pr(
        10,
        "feat: add new libero simulator wrapper",
        paths=["envs/sim/libero/env.py", "envs/sim/libero/cfg.yaml"],
    )
    cls = heuristic_classify(pr, loaded)
    assert cls is not None
    assert cls.effective_category == "simulator"
    assert cls.confidence == "high"
    assert summarize_paths(pr) == ["envs/sim/libero/ (2f, +80/-10)"]


def test_deterministic_signals_stack_refs_tracking_and_overlap() -> None:
    pr1 = _pr(
        1,
        "feat: libero base wrapper",
        head_ref="libero-base",
        body="Part of #50",
        paths=["envs/sim/libero/wrapper.py", "envs/sim/libero/obs.py", "README.md"],
    )
    pr2 = _pr(
        2,
        "feat: libero task configs",
        base_ref="libero-base",
        head_ref="libero-configs",
        body="Depends on #1",
        paths=["envs/sim/libero/wrapper.py", "envs/sim/libero/obs.py", "README.md"],
    )
    pr3 = _pr(
        3,
        "docs: unrelated readme typo",
        paths=["README.md"],
    )
    tracking = IssueSnapshot(
        repo=REPO,
        number=50,
        title="Contribution tracker",
        body="## Simulators\n- [ ] LIBERO support #1\n",
        author="maint",
        linked_prs=[LinkedPr(repo=REPO, number=1, title=pr1.title)],
    )
    signals = extract_deterministic_signals([pr1, pr2, pr3], [tracking])
    assert (2, 1) in signals.stacked_pairs
    assert signals.pr_references[2] == [1]
    assert signals.issue_links[50] == [1]
    assert signals.pr_tracking_section[1] == "Simulators"
    # Overlap ignores boilerplate README.md so PR #3 has no overlap with #1/#2
    overlaps = detect_path_overlap([pr1, pr2, pr3])
    assert 3 not in overlaps
    assert overlaps[1][0][0] == 2
    assert overlaps[1][0][1] == 1.0


def test_needs_reclassification_respects_overrides() -> None:
    tax = _sample_taxonomy()
    pr = _pr(7, "feat: add arm driver", paths=["drivers/hw/arm.py"])
    pinned = PrClassification(
        repo=REPO,
        number=7,
        category_id="bugfix",
        category_override="hardware",
        classified_by="agent",
        classified_title="old title",
    )
    assert not needs_reclassification(pr, pinned, tax)

    agent_cls = PrClassification(
        repo=REPO,
        number=7,
        category_id="hardware",
        classified_by="agent",
        classified_title="feat: add arm driver",
        classified_dirs=["drivers/hw"],
    )
    assert not needs_reclassification(pr, agent_cls, tax)
    renamed = _pr(7, "fix: crash in arm driver", paths=["drivers/hw/arm.py"])
    assert needs_reclassification(renamed, agent_cls, tax)


@pytest.mark.asyncio
async def test_discover_batch_and_auto_trigger_preserve_overrides(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        pr1 = _pr(
            101,
            "feat: integrate libero simulator",
            body="Part of #50",
            paths=["envs/sim/libero/env.py", "envs/sim/libero/config.py"],
        )
        pr2 = _pr(
            102,
            "feat: libero reward shaping",
            base_ref=pr1.head_ref,
            body="Depends on #101",
            paths=["envs/sim/libero/env.py", "envs/sim/libero/config.py"],
        )
        pr3 = _pr(
            103,
            "feat: add new robot arm driver",
            paths=["drivers/hw/arm.py"],
        )
        for p in (pr1, pr2, pr3):
            h.forge.prs[(REPO, p.number)] = p
            await h.store.save_snapshot(p)

        # Fake agent handles discover, batch, and single structured responses
        def responder(task):
            props = (task.output_schema or {}).get("properties", {})
            if "categories" in props:
                return AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "categories": [
                            {
                                "id": "hardware",
                                "label": "New Hardware",
                                "description": "Hardware targets and drivers",
                                "paths": ["drivers/hw/**"],
                                "keywords": ["robot", "arm"],
                                "color": "blue",
                            },
                            {
                                "id": "simulator",
                                "label": "New Simulator",
                                "description": "Simulation environments",
                                "paths": ["envs/sim/**"],
                                "keywords": ["libero", "simulator"],
                                "color": "green",
                            },
                        ],
                        "fallback_label": "Other",
                        "grouping_notes": "Group by integration subsystem.",
                    },
                )
            if "items" in props:
                return AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "items": [
                            {
                                "number": 101,
                                "category_id": "simulator",
                                "secondary_categories": [],
                                "topic_id": "libero_integration",
                                "confidence": "high",
                                "rationale": "Adds LIBERO simulator wrapper",
                            },
                            {
                                "number": 102,
                                "category_id": "simulator",
                                "secondary_categories": [],
                                "topic_id": "libero_integration",
                                "confidence": "high",
                                "rationale": "Stacked reward shaping for LIBERO",
                            },
                            {
                                "number": 103,
                                "category_id": "hardware",
                                "secondary_categories": [],
                                "topic_id": None,
                                "confidence": "high",
                                "rationale": "New robot arm driver",
                            },
                        ],
                        "topics": [
                            {
                                "id": "libero_integration",
                                "title": "LIBERO Simulator Integration",
                                "summary": "Adding LIBERO simulator support and rewards.",
                                "category_id": "simulator",
                                "issue_number": 50,
                                "overlap_warning": "Both PRs modify envs/sim/libero/env.py",
                            }
                        ],
                        "merge_topics": {},
                        "suggested_category": None,
                    },
                )
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "category_id": "simulator",
                    "secondary_categories": [],
                    "topic_id": "libero_integration",
                    "new_topic": None,
                    "confidence": "high",
                    "rationale": "Follow-up LIBERO fix",
                },
            )

        h.runner.on(TaskKind.CLASSIFY, responder)

        # 1. ClassifyScan discovers taxonomy and classifies all 3 open PRs automatically
        await h.emit(
            Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "review_scan"})
        )

        tax, source = await resolve_taxonomy(h.service.knowledge, h.store, REPO)
        assert source == "auto"
        assert tax is not None
        assert {c.id for c in tax.categories} == {"hardware", "simulator"}

        c101 = await h.store.get_pr_classification(REPO, 101)
        c102 = await h.store.get_pr_classification(REPO, 102)
        c103 = await h.store.get_pr_classification(REPO, 103)
        assert c101 is not None and c101.effective_category == "simulator"
        assert c101.effective_topic == "libero_integration"
        assert c102 is not None and c102.effective_topic == "libero_integration"
        assert c103 is not None and c103.effective_category == "hardware"

        tp = await h.store.get_pr_topic(REPO, "libero_integration")
        assert tp is not None
        assert tp.overlap_warning and "env.py" in tp.overlap_warning

        # 2. Pin PR #101 manually to hardware, then reconcile — override must survive
        await h.store.save_pr_classification(
            c101.model_copy(
                update={"category_override": "hardware", "override_by": "maria"}
            )
        )
        await h.emit(
            Event(
                kind=EventKind.PR_CLASSIFY,
                repo=REPO,
                payload={"mode": "reconcile"},
            )
        )
        c101_after = await h.store.get_pr_classification(REPO, 101)
        assert c101_after is not None
        assert c101_after.category_id == "simulator"
        assert c101_after.effective_category == "hardware"
        assert c101_after.overridden is True

        # 3. New PR opened auto-triggers single-PR classification
        pr4 = _pr(104, "fix: libero obs shape", paths=["envs/sim/libero/obs.py"])
        h.forge.prs[(REPO, 104)] = pr4
        await h.store.save_snapshot(pr4)
        await h.emit(
            Event(kind=EventKind.PR_OPENED, repo=REPO, number=104, sha=pr4.head_sha)
        )
        c104 = await h.store.get_pr_classification(REPO, 104)
        assert c104 is not None
        assert c104.effective_category == "simulator"
        assert c104.effective_topic == "libero_integration"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_taxonomy_and_classification_web_api_and_stage_goal_boost(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "viewer", Permission.READ)
        h.forge.set_permission(REPO, "hw_lead", Permission.WRITE)

        pr1 = _pr(
            201,
            "feat: arm driver v2",
            paths=["drivers/hw/arm.py", "drivers/hw/bus.py"],
        )
        pr2 = _pr(
            202,
            "feat: arm calibration",
            paths=["drivers/hw/arm.py", "drivers/hw/bus.py"],
        )
        for p in (pr1, pr2):
            h.forge.prs[(REPO, p.number)] = p
            await h.store.save_snapshot(p)

        # Save an existing evaluation + a live stage goal targeting "New Hardware"
        await h.store.save_evaluation(
            Evaluation(
                repo=REPO,
                number=201,
                title=pr1.title,
                scores={
                    "impact": 7.0,
                    "urgency": 6.0,
                    "strategic": 7.0,
                    "readiness": 7.0,
                },
                base=67.5,
                total=67.5,
                tier="P1",
            )
        )
        h.memory.files[f"{repo_dir(REPO)}/rubric/stage_goals.yaml"] = dump_stage_goals(
            [
                StageGoal(
                    id="hw-sprint",
                    title="Hardware sprint",
                    keywords=["New Hardware"],
                    boost=4.0,
                )
            ]
        )

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            # 1. Maintainer saves taxonomy directly into knowledge/pr_taxonomy.yaml
            tax = _sample_taxonomy()
            save = await c.put(
                f"/api/repos/{REPO}/taxonomy",
                json={
                    "categories": [
                        cat.model_dump(mode="json") for cat in tax.categories
                    ],
                    "fallback_id": "other",
                    "fallback_label": "Other",
                    "grouping_notes": tax.grouping_notes,
                },
            )
            assert save.status_code == 200, save.text
            assert save.json()["applied"] is True

            # Seed an agent classification on PR #201 as bugfix, then override to hardware
            await h.store.save_pr_classification(
                PrClassification(
                    repo=REPO,
                    number=201,
                    category_id="bugfix",
                    classified_by="agent",
                    rationale="initial",
                )
            )
            ov = await c.put(
                f"/api/prs/{REPO}/201/classification",
                json={
                    "category_id": "hardware",
                    "new_topic_title": "Arm Bringup",
                    "learn": True,
                },
            )
            assert ov.status_code == 200, ov.text
            cls_json = ov.json()["classification"]
            assert cls_json["category_id"] == "hardware"
            assert cls_json["topic_title"] == "Arm Bringup"
            assert cls_json["overridden"] is True

            # Learned correction recorded
            corrections = await load_corrections(h.store, REPO)
            assert len(corrections) == 1
            assert corrections[0].from_category == "bugfix"
            assert corrections[0].to_category == "hardware"

            # Stage goal matched "New Hardware" and boosted PR #201 evaluation!
            ev201 = await h.store.get_evaluation(REPO, 201)
            assert ev201 is not None
            assert "hw-sprint" in ev201.matched_goals
            assert ev201.boost == 4.0

            # Taxonomy endpoint returns live stats & active topic
            tview = await c.get(f"/api/repos/{REPO}/taxonomy")
            assert tview.status_code == 200
            tdata = tview.json()
            assert tdata["source"] == "approved"
            hw_stat = next(s for s in tdata["stats"] if s["id"] == "hardware")
            assert hw_stat["total"] == 1
            assert len(tdata["topics"]) == 1
            assert tdata["topics"][0]["title"] == "Arm Bringup"

            # PR list & detail include classification and file-overlap related_prs
            prs_res = await c.get(f"/api/prs?repo={REPO}")
            assert prs_res.status_code == 200
            row201 = next(r for r in prs_res.json() if r["number"] == 201)
            assert row201["classification"]["category_id"] == "hardware"

            detail = await c.get(f"/api/prs/{REPO}/201")
            assert detail.status_code == 200
            ddata = detail.json()
            assert ddata["classification"]["category_id"] == "hardware"
            assert any(
                r["number"] == 202 and r["relation"] == "file_overlap"
                for r in ddata["related_prs"]
            )

            # Batch assign domain reviewers
            assign = await c.post(
                f"/api/repos/{REPO}/classify/assign-reviewers",
                json={"numbers": [201, 202], "logins": ["hw_lead"], "role": "reviewer"},
            )
            assert assign.status_code == 200, assign.text
            assert assign.json()["assigned"] == 2

            # Propose mapped GitHub label via policy pipeline
            lbl = await c.post(f"/api/prs/{REPO}/201/classification/propose-label")
            assert lbl.status_code == 200, lbl.text
            assert lbl.json()["label"] == "area/hardware"

            # Reset override
            reset = await c.put(
                f"/api/prs/{REPO}/201/classification", json={"reset": True}
            )
            assert reset.status_code == 200
            assert reset.json()["classification"]["overridden"] is False
            assert reset.json()["classification"]["category_id"] == "bugfix"
    finally:
        await h.close()
