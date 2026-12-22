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

"""Zero-token incremental Feishu Scrum & embedded Bitable sync into ``scrum_board``.

Shared by background ``MainlineScan`` / ``MainlinePlaybook`` and the dashboard's
``web/scrum.py`` routes. Pure deterministic parsing + Feishu REST API calls only
(never invokes an LLM), while preserving unpushed local edits made on the web UI.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ..domain.clock import utc_now
from ..domain.mainlines import (
    FeishuFetchedDoc,
    FeishuSourceConfig,
    MainlineRoadmap,
    parse_feishu_url,
    resolve_person_name,
)
from ..domain.ports import FeishuPort, Store
from ..domain.records import PersonAlias, PrAssignee, PrRole
from ..domain.scrum import (
    MAX_SCRUM_DAY_ENTRIES,
    MAX_SCRUM_TRACKED_PRS,
    EmbeddedBitableRef,
    ReleaseInfo,
    ScrumBoardState,
    ScrumDay,
    ScrumEntry,
    ScrumTrackedPr,
    normalize_date_iso,
    parse_embedded_bitable_for_repo,
    parse_feishu_scrum_markdown,
    scrum_board_key,
)

log = logging.getLogger(__name__)

AUTO_SYNC_ACTORS = frozenset({"", "feishu-sync", "feishu-import"})
"""``ScrumDay.updated_by`` values indicating the day has not been locally edited on the dashboard."""

_SPLIT_PEOPLE_RE = re.compile(r"[,，、;/；\n]+")


def has_unpushed_local_day_edits(day: ScrumDay) -> bool:
    """Whether ``day`` has dashboard edits that have not yet been pushed to Feishu."""
    actor = (day.updated_by or "").strip()
    if actor in AUTO_SYNC_ACTORS:
        return False
    return not (
        day.feishu_synced_at is not None and day.updated_at <= day.feishu_synced_at
    )


def recover_scrum_board(raw: dict[str, Any], repo: str) -> ScrumBoardState:
    """Recover as much valid ``ScrumBoardState`` as possible from stored state."""
    board = ScrumBoardState(repo=repo)
    rel_raw = raw.get("release")
    if isinstance(rel_raw, dict):
        try:
            board.release = ReleaseInfo.model_validate(rel_raw)
        except Exception:
            pass
    bt_raw = raw.get("embedded_bitable")
    if isinstance(bt_raw, dict):
        try:
            board.embedded_bitable = EmbeddedBitableRef.model_validate(bt_raw)
        except Exception:
            pass
    prs_raw = raw.get("tracked_prs")
    if isinstance(prs_raw, list):
        recovered_prs: list[ScrumTrackedPr] = []
        for item in prs_raw[:MAX_SCRUM_TRACKED_PRS]:
            if not isinstance(item, dict):
                continue
            try:
                recovered_prs.append(ScrumTrackedPr.model_validate(item))
            except Exception:
                continue
        board.tracked_prs = recovered_prs
    days_raw = raw.get("days")
    if isinstance(days_raw, dict):
        recovered_days: dict[str, ScrumDay] = {}
        for d_key, d_val in days_raw.items():
            if not isinstance(d_key, str) or not isinstance(d_val, dict):
                continue
            try:
                recovered_days[d_key] = ScrumDay.model_validate(d_val)
            except Exception:
                entries_raw = d_val.get("entries")
                entries_ok: list[ScrumEntry] = []
                if isinstance(entries_raw, list):
                    for e in entries_raw[:MAX_SCRUM_DAY_ENTRIES]:
                        if not isinstance(e, dict):
                            continue
                        try:
                            entries_ok.append(ScrumEntry.model_validate(e))
                        except Exception:
                            continue
                try:
                    recovered_days[d_key] = ScrumDay.model_validate(
                        {
                            **d_val,
                            "date": d_val.get("date") or d_key,
                            "entries": entries_ok,
                        }
                    )
                except Exception:
                    continue
        board.days = recovered_days
    if isinstance(raw.get("auto_sync_feishu"), bool):
        board.auto_sync_feishu = raw["auto_sync_feishu"]
    for attr in ("scrum_source_id", "last_imported_revision", "last_synced_revision"):
        val = raw.get(attr)
        if isinstance(val, str) and val:
            setattr(board, attr, val)
    synced_raw = raw.get("last_synced_at")
    if isinstance(synced_raw, str) and synced_raw:
        try:
            board.last_synced_at = datetime.fromisoformat(synced_raw)
        except Exception:
            pass
    return board


async def load_scrum_board(store: Store, repo: str) -> ScrumBoardState:
    raw = await store.get_state(scrum_board_key(repo))
    if isinstance(raw, dict):
        try:
            return ScrumBoardState.model_validate({**raw, "repo": repo})
        except Exception as exc:
            log.warning(
                "scrum board validation failed for %s (%s); recovering valid fields",
                repo,
                exc,
            )
            return recover_scrum_board(raw, repo)
    return ScrumBoardState(repo=repo)


async def save_scrum_board(store: Store, board: ScrumBoardState) -> None:
    if len(board.days) > 45:
        keep = set(sorted(board.days.keys(), reverse=True)[:45])
        board.days = {k: v for k, v in board.days.items() if k in keep}
    await store.set_state(scrum_board_key(board.repo), board.model_dump(mode="json"))


def pick_scrum_source(
    roadmap: MainlineRoadmap | None, preferred_id: str | None = None
) -> FeishuSourceConfig | None:
    if roadmap is None:
        return None
    enabled = [s for s in roadmap.sources if s.enabled and s.kind in ("docx", "wiki")]
    if not enabled:
        return None
    if preferred_id:
        for s in enabled:
            if s.id == preferred_id:
                return s
    for s in enabled:
        if "scrum" in s.effective_signals() or s.role in ("scrum", "weekly"):
            return s
    return enabled[0]


async def member_maps(
    store: Store, repo: str
) -> tuple[dict[str, str], dict[str, str], set[str], list[dict[str, str]]]:
    """Return ``(open_id_to_login, login_to_open_id, known_logins, members_list)``."""
    open_to_login: dict[str, str] = {}
    login_to_open: dict[str, str] = {}
    known: set[str] = set()
    members_by_low: dict[str, dict[str, str]] = {}

    for prof in await store.list_member_dispatch(repo):
        lg = prof.login.strip()
        if not lg:
            continue
        known.add(lg)
        oid = (prof.feishu_open_id or "").strip()
        if oid.lower().startswith("ou_"):
            open_to_login[oid] = lg
            open_to_login[oid.lower()] = lg
            login_to_open[lg.lower()] = oid
        members_by_low[lg.lower()] = {
            "login": lg,
            "name": "",
            "feishu_open_id": oid,
        }

    for alias in await store.list_aliases():
        lg = alias.login.strip()
        if not lg:
            continue
        known.add(lg)
        row = members_by_low.setdefault(
            lg.lower(), {"login": lg, "name": "", "feishu_open_id": ""}
        )
        if not row["name"] and alias.alias.strip():
            row["name"] = alias.alias.strip()

    members = sorted(members_by_low.values(), key=lambda m: m["login"].lower())
    return open_to_login, login_to_open, known, members


def merge_scrum_markdown_into_board(
    board: ScrumBoardState,
    *,
    doc: FeishuFetchedDoc,
    src: FeishuSourceConfig,
    repo: str,
    roadmap: MainlineRoadmap | None,
    aliases: Sequence[PersonAlias],
    known_logins: set[str] | frozenset[str],
    open_id_to_login: Mapping[str, str],
    overwrite_date: str | None = None,
    force_all_days: bool = False,
) -> tuple[list[str], list[int]]:
    """Merge parsed Feishu Scrum markdown into ``board`` without overwriting
    unpushed local edits made on the web dashboard.

    Returns ``(imported_date_keys_desc, pr_nums_from_markdown)``.
    """
    rel, parsed_days, pr_nums = parse_feishu_scrum_markdown(
        doc.markdown,
        repo=repo,
        roadmap=roadmap,
        aliases=aliases,
        known_logins=known_logins,
        open_id_to_login=open_id_to_login,
    )
    if rel.theme:
        board.release.theme = rel.theme
    if rel.release_manager:
        board.release.release_manager = rel.release_manager
    if rel.code_freeze_date:
        board.release.code_freeze_date = rel.code_freeze_date
    if rel.release_date:
        board.release.release_date = rel.release_date
    if rel.milestones:
        board.release.milestones = rel.milestones

    overwrite_iso = normalize_date_iso(overwrite_date) if overwrite_date else None
    had_unpushed = False
    for d_iso, pday in parsed_days.items():
        imported_day = pday.model_copy(
            update={
                "updated_by": "feishu-sync",
                "feishu_revision": doc.revision or pday.feishu_revision,
            }
        )
        existing = board.days.get(d_iso)
        if (
            force_all_days
            or overwrite_iso == d_iso
            or existing is None
            or (not existing.entries and imported_day.entries)
            or not has_unpushed_local_day_edits(existing)
        ):
            board.days[d_iso] = imported_day
        else:
            had_unpushed = True

    board.scrum_source_id = src.id
    if doc.revision:
        board.last_imported_revision = doc.revision
        if not had_unpushed or not board.last_synced_revision:
            board.last_synced_revision = doc.revision
    return sorted(parsed_days.keys(), reverse=True), pr_nums


def _split_people(raw: str) -> list[str]:
    return [
        p.strip().lstrip("@") for p in _SPLIT_PEOPLE_RE.split(raw or "") if p.strip()
    ]


async def _sync_bitable_assignees(
    store: Store,
    repo: str,
    rows: Sequence[ScrumTrackedPr],
    *,
    aliases: Sequence[PersonAlias],
    known_logins: set[str] | frozenset[str],
    now: datetime,
) -> int:
    """Deterministically apply explicit owner/reviewer columns from the Feishu
    Scrum Bitable into ``pr_assignees`` for open PRs without spending LLM tokens."""
    if not rows:
        return 0
    open_prs = {p.number for p in await store.list_snapshots(repo, open_only=True)}
    if not open_prs:
        return 0
    existing = await store.list_assignees(repo)
    existing_keys = {(a.number, a.login.lower(), a.role) for a in existing}
    added = 0
    for row in rows:
        if row.number not in open_prs:
            continue
        roles: tuple[tuple[PrRole, str], ...] = (
            ("owner", row.owner_text),
            ("reviewer", row.reviewer_text),
        )
        for role, raw_text in roles:
            for name in _split_people(raw_text):
                login = resolve_person_name(name, aliases, known_logins)
                if not login:
                    continue
                key = (row.number, login.lower(), role)
                if key in existing_keys:
                    continue
                await store.add_assignee(
                    PrAssignee(
                        repo=repo,
                        number=row.number,
                        login=login,
                        role=role,
                        kind="assigned",
                        by="feishu-sync",
                        at=now,
                    )
                )
                existing_keys.add(key)
                added += 1
    return added


async def sync_embedded_bitable_into_board(
    store: Store,
    feishu: FeishuPort | None,
    repo: str,
    board: ScrumBoardState,
    src: FeishuSourceConfig,
    *,
    sync_assignees: bool = False,
    aliases: Sequence[PersonAlias] = (),
    known_logins: set[str] | frozenset[str] = frozenset(),
    now: datetime | None = None,
) -> tuple[EmbeddedBitableRef | None, int, int]:
    """Fetch embedded ``reference_base`` Bitables from ``src`` and merge clean
    rows into ``board.tracked_prs`` while keeping locally edited (``dirty``) rows."""
    if feishu is None:
        return board.embedded_bitable, 0, 0
    ref = parse_feishu_url(src.url)
    if ref is None:
        return board.embedded_bitable, 0, 0
    try:
        tables = await feishu.fetch_scrum_embedded_tables(ref)
    except Exception as exc:
        log.warning(
            "failed to fetch embedded Feishu Bitable for %s (%s): %s",
            repo,
            src.id,
            exc,
        )
        return board.embedded_bitable, 0, 0
    bt_ref, bt_rows = parse_embedded_bitable_for_repo(tables, repo=repo)
    if bt_ref is None:
        return board.embedded_bitable, 0, 0
    board.embedded_bitable = bt_ref
    dirty_by_num = {tp.number: tp for tp in board.tracked_prs if tp.dirty}
    merged: list[ScrumTrackedPr] = []
    seen: set[int] = set()
    for row in bt_rows:
        seen.add(row.number)
        if row.number in dirty_by_num:
            d = dirty_by_num[row.number]
            merged.append(
                d.model_copy(update={"record_id": row.record_id or d.record_id})
            )
        else:
            merged.append(row)
    for num, d in dirty_by_num.items():
        if num not in seen:
            merged.append(d)
    board.tracked_prs = merged[:MAX_SCRUM_TRACKED_PRS]
    synced_assignees = 0
    if sync_assignees and bt_rows:
        synced_assignees = await _sync_bitable_assignees(
            store,
            repo,
            bt_rows,
            aliases=aliases,
            known_logins=known_logins,
            now=now or utc_now(),
        )
    return bt_ref, len(bt_rows), synced_assignees


async def sync_scrum_board_from_feishu(
    store: Store,
    feishu: FeishuPort | None,
    repo: str,
    roadmap: MainlineRoadmap | None,
    *,
    fetched_docs: Sequence[FeishuFetchedDoc] = (),
    doc_cache_prefix: str = "feishu_doc:{repo}:{source_id}",
    now: datetime | None = None,
    sync_bitable: bool = True,
    sync_assignees: bool = True,
) -> dict[str, Any]:
    """Incrementally sync ``scrum_board:{repo}`` from the latest Feishu Scrum doc
    and embedded Bitable without spending any LLM tokens."""
    board = await load_scrum_board(store, repo)
    src = pick_scrum_source(roadmap, board.scrum_source_id)
    if src is None:
        return {"changed": False, "reason": "no scrum source"}

    doc = next((d for d in fetched_docs if d.source_id == src.id), None)
    if doc is None:
        raw_doc = await store.get_state(
            doc_cache_prefix.format(repo=repo, source_id=src.id)
        )
        if isinstance(raw_doc, dict):
            try:
                doc = FeishuFetchedDoc.model_validate(raw_doc)
            except Exception:
                doc = None

    before = board.model_dump(mode="json")
    open_to_login, _, known, _ = await member_maps(store, repo)
    aliases = await store.list_aliases()
    pr_nums: list[int] = []
    days_imported: list[str] = []

    if doc is not None and doc.markdown:
        needs_md = (
            not board.days
            or not board.last_imported_revision
            or not doc.revision
            or doc.revision != board.last_imported_revision
        )
        if needs_md:
            days_imported, pr_nums = merge_scrum_markdown_into_board(
                board,
                doc=doc,
                src=src,
                repo=repo,
                roadmap=roadmap,
                aliases=aliases,
                known_logins=known,
                open_id_to_login=open_to_login,
            )

    bt_ref: EmbeddedBitableRef | None = board.embedded_bitable
    bt_count = 0
    synced_assignees = 0
    if sync_bitable and feishu is not None:
        bt_ref, bt_count, synced_assignees = await sync_embedded_bitable_into_board(
            store,
            feishu,
            repo,
            board,
            src,
            sync_assignees=sync_assignees,
            aliases=aliases,
            known_logins=known,
            now=now,
        )
    if bt_ref is None and pr_nums:
        existing_nums = {tp.number for tp in board.tracked_prs}
        for n in pr_nums:
            if (
                n not in existing_nums
                and len(board.tracked_prs) < MAX_SCRUM_TRACKED_PRS
            ):
                board.tracked_prs.append(ScrumTrackedPr(number=n, pinned=True))
                existing_nums.add(n)

    after = board.model_dump(mode="json")
    changed = after != before
    if changed:
        await save_scrum_board(store, board)
    return {
        "changed": changed,
        "source_id": src.id,
        "revision": doc.revision if doc else None,
        "days_imported": len(days_imported),
        "bitable_prs": bt_count,
        "synced_assignees": synced_assignees,
    }
