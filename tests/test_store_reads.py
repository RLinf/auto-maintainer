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

"""What the store saves the dashboard from parsing (``store/sqlite.py``): a
snapshot is parsed again only when it changed, and a list that reads a few fields of
many actions gets only those fields."""

from __future__ import annotations

from pathlib import Path

from auto_maintainer.domain.actions import ActionKind, ReviewPostPayload, make_action
from auto_maintainer.domain.records import ActionRecord, ActionStatus
from auto_maintainer.store.sqlite import SqliteStore
from auto_maintainer.testing.fakes import make_pr


async def test_a_snapshot_is_parsed_again_only_when_it_changed(tmp_path: Path) -> None:
    store = await SqliteStore.open(tmp_path / "am.db")
    pr = make_pr(number=7, sha="a" * 40, title="first")
    await store.save_snapshot(pr)
    [listed] = await store.list_snapshots(pr.repo)
    assert listed is await store.get_snapshot(pr.repo, 7), "one parse for every reader"
    await store.save_snapshot(pr.model_copy(update={"title": "second"}))
    [again] = await store.list_snapshots(pr.repo)
    assert again.title == "second" and again is not listed
    fresh = await SqliteStore.open(tmp_path / "am.db")
    assert (await fresh.get_snapshot(pr.repo, 7)).title == "second"  # type: ignore[union-attr]


async def test_a_list_gets_only_the_payload_fields_it_reads(tmp_path: Path) -> None:
    store = await SqliteStore.open(tmp_path / "am.db")
    action = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(
            body="x" * 10_000,
            event="COMMENT",
            kind="followup",
            result={"quality": {"score": 80, "reason": "fine"}, "findings": [1]},
        ),
        number=7,
        head_sha="a" * 40,
        discriminator="r",
    )
    await store.add_action(ActionRecord(action=action, status=ActionStatus.EXECUTED))
    [slim] = await store.list_actions(
        repo="acme/widget", payload=["kind", "result.quality"]
    )
    assert slim.action.payload == {
        "kind": "followup",
        "result": {"quality": {"score": 80, "reason": "fine"}},
    }
    assert slim.status == ActionStatus.EXECUTED and slim.action.id == action.id
    [bare] = await store.list_actions(repo="acme/widget", payload=[])
    assert bare.action.payload == {}
    [full] = await store.list_actions(repo="acme/widget")
    assert full.action.payload["body"] == "x" * 10_000, "untouched without payload"


async def test_the_actions_of_some_jobs_are_read_without_the_rest(
    tmp_path: Path,
) -> None:
    from auto_maintainer.domain.actions import LabelPayload, Provenance

    store = await SqliteStore.open(tmp_path / "am.db")
    made = {}
    for job in ("job_a", "job_b", None):
        action = make_action(
            ActionKind.LABEL_APPLY,
            "acme/widget",
            LabelPayload(labels=["bug"]),
            number=7,
            head_sha="a" * 40,
            discriminator=str(job),
            provenance=Provenance(job_id=job),
        )
        await store.add_action(ActionRecord(action=action))
        made[job] = action.id
    [found] = await store.list_actions(job_ids=["job_a"], payload=[])
    assert found.action.id == made["job_a"]
    assert {
        r.action.id for r in await store.list_actions(job_ids=["job_a", "job_b"])
    } == {
        made["job_a"],
        made["job_b"],
    }
    assert await store.list_actions(job_ids=[]) == []


async def test_fresh_stores_reuse_cached_migrated_template_and_existing_dbs_still_migrate(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    from alembic import command
    from alembic.config import Config

    from auto_maintainer.store import sqlite as sqlite_mod

    monkeypatch.setattr(sqlite_mod, "_TEMPLATE_DB", None)
    calls: list[Path] = []
    real_migrate = sqlite_mod.run_migrations

    def tracked(db_path: Path) -> None:
        calls.append(db_path)
        real_migrate(db_path)

    monkeypatch.setattr(sqlite_mod, "run_migrations", tracked)

    first = await SqliteStore.open(tmp_path / "first.db")
    second = await SqliteStore.open(tmp_path / "second.db")
    assert calls == [tmp_path / "first.db"], (
        "second fresh database reuses the cached migrated template"
    )
    await first.save_snapshot(make_pr(number=1, sha="a" * 40, title="only-in-first"))
    assert await second.get_snapshot("acme/widget", 1) is None
    await first.close()
    await second.close()

    # An existing database at an older Alembic revision still runs migrations to head.
    older = tmp_path / "older.db"
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(sqlite_mod.__file__).parent / "migrations")
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{older}")
    command.upgrade(cfg, "0001")
    with sqlite3.connect(older) as conn:
        conn.execute(
            "INSERT INTO claims (repo, number, login) VALUES ('acme/widget', 9, 'maria')"
        )
        conn.commit()

    upgraded = await SqliteStore.open(older)
    assert calls[-1] == older
    assignees = await upgraded.list_assignees("acme/widget", 9)
    assert [a.login for a in assignees] == ["maria"]
    await upgraded.close()


async def test_set_state_none_deletes_row_and_hygiene_reconciled_dedupes(
    tmp_path: Path,
) -> None:
    """``set_state(key, None)`` removes the row instead of leaving a JSON ``null``
    tombstone, and ``Hygiene.key`` keys ``PR_RECONCILED`` per head SHA rather than
    per event id."""
    import sqlite3

    from auto_maintainer.domain.events import Event, EventKind
    from auto_maintainer.playbooks.hygiene import Hygiene

    db = tmp_path / "state.db"
    store = await SqliteStore.open(db)
    try:
        await store.set_state("job-instructions:job_1", [{"id": "1", "text": "hi"}])
        assert await store.get_state("job-instructions:job_1") is not None
        await store.set_state("job-instructions:job_1", None)
        assert await store.get_state("job-instructions:job_1") is None
        assert await store.get_states(prefix="job-instructions:") == {}
        with sqlite3.connect(db) as conn:
            cnt = conn.execute(
                "SELECT count(*) FROM service_state WHERE key = 'job-instructions:job_1'"
            ).fetchone()[0]
            assert cnt == 0
    finally:
        await store.close()

    hygiene = Hygiene()
    e1 = Event(
        kind=EventKind.PR_RECONCILED, repo="acme/widget", number=42, sha="a" * 40
    )
    e2 = Event(
        kind=EventKind.PR_RECONCILED, repo="acme/widget", number=42, sha="a" * 40
    )
    e3 = Event(
        kind=EventKind.PR_RECONCILED, repo="acme/widget", number=42, sha="b" * 40
    )
    assert hygiene.key(e1) == hygiene.key(e2), "repeated reconciles on same SHA dedupe"
    assert hygiene.key(e1) != hygiene.key(e3), "new commit SHA re-checks hygiene"


async def test_batch_store_queries_and_indexed_action_job_id(tmp_path: Path) -> None:
    """Batch helpers (``get_actions_many``, ``get_users_many``,
    ``count_open_snapshots_by_repo``, ``count_pending_proposals_by_repo``) and
    indexed ``list_actions(job_ids=...)`` return exact results without N+1 reads."""
    import sqlite3

    from auto_maintainer.domain.actions import (
        Action,
        ActionKind,
        Proposal,
        ProposalState,
        Provenance,
    )
    from auto_maintainer.domain.ports import UserRecord
    from auto_maintainer.domain.records import ActionRecord, ActionStatus
    from auto_maintainer.domain.snapshot import PrSnapshot, PrState

    db = tmp_path / "batch.db"
    store = await SqliteStore.open(db)
    try:
        a1 = ActionRecord(
            action=Action(
                id="act_1",
                kind=ActionKind.REVIEW_POST,
                repo="acme/widget",
                number=1,
                head_sha="a" * 40,
                payload={"body": "huge markdown", "title": "t1"},
                idempotency_key="k1",
                provenance=Provenance(playbook="review", job_id="job_alpha"),
            ),
            status=ActionStatus.PROPOSED,
        )
        a2 = ActionRecord(
            action=Action(
                id="act_2",
                kind=ActionKind.LABEL_APPLY,
                repo="acme/widget",
                number=2,
                head_sha="b" * 40,
                payload={"labels": ["bug"]},
                idempotency_key="k2",
                provenance=Provenance(playbook="triage", job_id="job_beta"),
            ),
            status=ActionStatus.PROPOSED,
        )
        await store.add_action(a1)
        await store.add_action(a2)
        await store.add_proposal(
            Proposal(
                id="prop_1",
                action_id="act_1",
                repo="acme/widget",
                state=ProposalState.PENDING,
            )
        )
        await store.add_proposal(
            Proposal(
                id="prop_2",
                action_id="act_2",
                repo="acme/widget",
                state=ProposalState.APPROVED,
            )
        )
        await store.save_snapshot(
            PrSnapshot(
                repo="acme/widget",
                number=1,
                title="Open PR",
                author="alice",
                state=PrState.OPEN,
                base_ref="main",
                head_ref="feat",
                head_sha="a" * 40,
            )
        )
        await store.save_snapshot(
            PrSnapshot(
                repo="acme/widget",
                number=2,
                title="Closed PR",
                author="alice",
                state=PrState.CLOSED,
                base_ref="main",
                head_ref="old",
                head_sha="b" * 40,
            )
        )
        await store.save_user(UserRecord(login="alice"))
        await store.save_user(UserRecord(login="bob"))

        by_id = await store.get_actions_many(["act_1", "act_2", "missing"])
        assert set(by_id) == {"act_1", "act_2"}
        assert by_id["act_1"].action.payload["body"] == "huge markdown"

        trimmed = await store.get_actions_many(["act_1"], payload=[])
        assert trimmed["act_1"].action.payload == {}

        by_job = await store.list_actions(job_ids=["job_alpha"], payload=[])
        assert [r.action.id for r in by_job] == ["act_1"]

        users = await store.get_users_many(["alice", "bob", "ghost"])
        assert set(users) == {"alice", "bob"}

        assert await store.count_open_snapshots_by_repo() == {"acme/widget": 1}
        assert await store.count_pending_proposals_by_repo() == {"acme/widget": 1}

        with sqlite3.connect(db) as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT data FROM actions WHERE job_id IN ('job_alpha')"
            ).fetchall()
            assert any("ix_actions_job_id" in str(row) for row in plan), plan
    finally:
        await store.close()
