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

"""Feishu group membership access gate.

When Feishu App integration is configured on a deployment, Feishu-derived and
internal planning surfaces (Feishu documents & settings, Roadmap, Task
Mainlines, Daily Scrum board, PR mainline alignments, Feishu-mirrored group
chats, and ``roadmap/`` memory files) are restricted to:

1. The service owner and service admins, and
2. Users whose bound Feishu ``open_id`` (``ou_...``) is a live member of a
   known/configured Feishu group chat where the bot is present.

The gate is strictly fail-closed: users outside the Feishu group cannot view
Feishu/Roadmap/Mainline content even if they hold GitHub repository permissions,
and non-managers cannot self-assign an arbitrary ``ou_...`` ``feishu_open_id``
via web APIs to bypass the check.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from ..playbooks.dispatch_plan import load_digest_config
from ..service import Service
from .auth import User

log = logging.getLogger(__name__)

_KNOWN_CHATS_STATE = "feishu_known_chats"
_GROUP_MEMBERS_CACHE_STATE = "feishu_group_members_cache"
_CACHE_TTL_SECONDS = 300.0
_STALE_TTL_SECONDS = 6 * 3600.0

# Weakly keyed by service.store so test stores are evicted automatically.
_STORE_CACHE: weakref.WeakKeyDictionary[
    Any, dict[tuple[str, ...], tuple[float, frozenset[str]]]
] = weakref.WeakKeyDictionary()
_INFLIGHT: weakref.WeakKeyDictionary[
    Any, dict[tuple[str, ...], asyncio.Task[frozenset[str]]]
] = weakref.WeakKeyDictionary()


def invalidate_feishu_group_cache(store: Any | None = None) -> None:
    """Clear the in-memory Feishu group member cache (all stores or one)."""
    if store is None:
        _STORE_CACHE.clear()
        _INFLIGHT.clear()
        return
    try:
        _STORE_CACHE.pop(store, None)
        _INFLIGHT.pop(store, None)
    except TypeError:
        _STORE_CACHE.clear()
        _INFLIGHT.clear()


def is_feishu_memory_path(path: str) -> bool:
    """Whether ``path`` in the memory repository holds Feishu/Roadmap/Mainline data."""
    parts = [p.lower() for p in (path or "").strip().split("/") if p]
    return "roadmap" in parts or "feishu" in parts


async def is_service_manager(service: Service, login: str) -> bool:
    """Whether ``login`` is the service owner or a configured service admin."""
    if not login:
        return False
    if service.access.is_admin(login):
        return True
    from .api import shows_owner

    return (await shows_owner(service, login)).allowed


async def _collect_known_group_chat_ids(service: Service) -> list[str]:
    """Return every known Feishu group ``chat_id`` (``oc_...``) for this host."""
    seen: set[str] = set()
    raw = await service.store.get_state(_KNOWN_CHATS_STATE)
    if isinstance(raw, list):
        for item in raw:
            cid = (
                str(item.get("chat_id") or "").strip()
                if isinstance(item, dict)
                else str(item or "").strip()
            )
            if cid.startswith("oc_"):
                seen.add(cid)

    try:
        repos = await service.store.list_repos()
    except Exception:
        repos = []
    for rec in repos:
        try:
            dcfg = await load_digest_config(service.store, rec.repo)
            cid = str(dcfg.get("chat_id") or "").strip()
            if cid.startswith("oc_"):
                seen.add(cid)
        except Exception:
            continue

    try:
        for thread in await service.store.list_group_threads():
            cid = (thread.feishu_chat_id or "").strip()
            if cid.startswith("oc_"):
                seen.add(cid)
    except Exception:
        pass

    return sorted(seen)


async def _group_member_open_ids(
    service: Service, chat_ids: list[str]
) -> frozenset[str]:
    """Return lowercase ``ou_...`` open_ids of all members in ``chat_ids``.

    Uses a 5-minute fresh in-memory TTL with stale-while-revalidate up to
    ``_STALE_TTL_SECONDS`` and in-flight coalescing, and persists successful fetches
    to SQLite state so transient Feishu API hiccups fall back to the last verified
    list while still failing closed when no verified list exists.
    """
    feishu = service.a.feishu
    if not chat_ids or feishu is None:
        return frozenset()

    key = tuple(chat_ids)
    now_mono = time.monotonic()
    cached: tuple[float, frozenset[str]] | None = None
    try:
        store_bucket = _STORE_CACHE.get(service.store)
        if store_bucket is not None:
            cached = store_bucket.get(key)
            if cached is not None and (now_mono - cached[0]) < _CACHE_TTL_SECONDS:
                return cached[1]
    except TypeError:
        cached = None

    async def _fetch() -> frozenset[str]:
        persisted_raw = await service.store.get_state(_GROUP_MEMBERS_CACHE_STATE)
        persisted_chats: dict[str, Any] = (
            dict(persisted_raw.get("chats") or {})
            if isinstance(persisted_raw, dict)
            and isinstance(persisted_raw.get("chats"), dict)
            else {}
        )

        union: set[str] = set()
        dirty = False
        now_iso = datetime.now(UTC).isoformat()

        for cid in chat_ids:
            try:
                members = await feishu.list_chat_members(cid)
                oids = sorted(
                    {
                        str(m.get("open_id") or "").strip().lower()
                        for m in (members or [])
                        if isinstance(m, dict)
                        and str(m.get("open_id") or "")
                        .strip()
                        .lower()
                        .startswith("ou_")
                    }
                )
                union.update(oids)
                persisted_chats[cid] = {"open_ids": oids, "updated_at": now_iso}
                dirty = True
            except Exception:
                log.warning(
                    "feishu_access: list_chat_members failed for %s; falling back to persisted cache",
                    cid,
                    exc_info=True,
                )
                entry = persisted_chats.get(cid)
                if isinstance(entry, dict) and isinstance(entry.get("open_ids"), list):
                    for raw_oid in entry["open_ids"]:
                        oid = str(raw_oid or "").strip().lower()
                        if oid.startswith("ou_"):
                            union.add(oid)

        if dirty:
            try:
                await service.store.set_state(
                    _GROUP_MEMBERS_CACHE_STATE, {"chats": persisted_chats}
                )
            except Exception:
                log.debug(
                    "feishu_access: failed to persist member cache", exc_info=True
                )

        result = frozenset(union)
        try:
            bucket = _STORE_CACHE.setdefault(service.store, {})
            bucket[key] = (time.monotonic(), result)
        except TypeError:
            pass
        return result

    inflight_bucket: dict[tuple[str, ...], asyncio.Task[frozenset[str]]] | None = None
    task: asyncio.Task[frozenset[str]] | None = None
    try:
        inflight_bucket = _INFLIGHT.setdefault(service.store, {})
        task = inflight_bucket.get(key)
    except TypeError:
        inflight_bucket = None

    if task is None or task.done():
        task = asyncio.create_task(_fetch())
        if inflight_bucket is not None:
            inflight_bucket[key] = task

            def _cleanup(
                done: asyncio.Task[frozenset[str]],
                bucket: dict[
                    tuple[str, ...], asyncio.Task[frozenset[str]]
                ] = inflight_bucket,
            ) -> None:
                if bucket.get(key) is done:
                    bucket.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

    if cached is not None and (now_mono - cached[0]) < _STALE_TTL_SECONDS:
        return cached[1]
    return await asyncio.shield(task)


async def _user_bound_open_ids(
    service: Service, login: str, repo: str | None = None
) -> set[str]:
    """Return every lowercase ``ou_...`` bound to ``login`` across managed repos."""
    low = login.lower()
    repos = [r.repo for r in await service.store.list_repos()]
    if repo and repo not in repos:
        repos.append(repo)
    oids: set[str] = set()
    for r in repos:
        for prof in await service.store.list_member_dispatch(r):
            if prof.login.lower() != low:
                continue
            val = (prof.feishu_open_id or "").strip().lower()
            if val.startswith("ou_"):
                oids.add(val)
    return oids


async def can_see_feishu(
    service: Service,
    user: User | str,
    repo: str | None = None,
) -> bool:
    """Whether ``user`` may view Feishu, Roadmap, Mainline, and Scrum content."""
    login = user.login if isinstance(user, User) else str(user or "").strip()
    if not login:
        return False

    if await is_service_manager(service, login):
        return True

    feishu = service.a.feishu
    if feishu is None:
        return True
    try:
        st = await feishu.status()
    except Exception:
        return False
    if not st.get("app_configured"):
        return True

    user_oids = await _user_bound_open_ids(service, login, repo)
    if not user_oids:
        return False

    chat_ids = await _collect_known_group_chat_ids(service)
    if not chat_ids:
        return False

    group_oids = await _group_member_open_ids(service, chat_ids)
    return bool(user_oids & group_oids)


async def require_feishu_access(
    service: Service,
    user: User,
    repo: str | None = None,
) -> None:
    """Raise HTTP 403 unless ``user`` passes the Feishu group membership gate."""
    if not await can_see_feishu(service, user, repo):
        raise HTTPException(
            403,
            "Feishu group membership is required to access Feishu, Roadmap, and Mainline content.",
        )


def is_protected_feishu_open_id_change(
    new_value: str, existing_values: set[str]
) -> bool:
    """Return True when ``new_value`` attempts to set a new ``ou_...`` open_id
    that is not already bound to the user."""
    nv = (new_value or "").strip().lower()
    if not nv.startswith("ou_"):
        return False
    return nv not in {v.strip().lower() for v in existing_values if v}
